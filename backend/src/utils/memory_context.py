"""Mark session-manager-injected memory so it bypasses the input Guardrail.

The input Guardrail is attached with ``guardrail_latest_message=True``. Strands
wraps every ``text``/``image`` block of the last user text message in a
``guardContent`` block, and Bedrock Converse then evaluates only the guarded
blocks as input. The AgentCore session manager injects retrieved long-term
memory as an extra ``text`` block in that same message, which would otherwise be
evaluated as if the user had just typed it.

:class:`MemoryScopedSessionManager` tags the exact block it inserts with
:data:`MEMORY_CONTEXT_MARKER_KEY`, a private marker key that user input cannot
forge. :class:`~models.guardrail_scope.GuardrailScopedBedrockModel` sends the
marked block as plain ``text`` while still wrapping the user's own blocks. The
marker is a private dict key, and Strands strips it from the Converse request.
"""

# Standard library
import copy
import dataclasses
import threading
from typing import Any, Optional

# Third-party packages
from bedrock_agentcore.memory.integrations.strands.session_manager import AgentCoreMemorySessionManager
from strands.hooks import MessageAddedEvent
from strands.types.exceptions import SessionException

# Local modules
from models.guardrail_scope import MEMORY_CONTEXT_MARKER_KEY
from utils.withheld_turn import scrub_withheld_turn

__all__ = ["MEMORY_CONTEXT_MARKER_KEY", "MemoryScopedSessionManager"]

# Guards the check-and-set in ``begin_turn`` and the hand-off in ``commit_turn``.
_STAGING_LOCK = threading.Lock()

# Extra messages a bounded ``list_messages`` read fetches past the requested
# page, so a page edge has neighbours to repair against.
_REPAIR_CONTEXT_MESSAGES = 4


class MemoryScopedSessionManager(AgentCoreMemorySessionManager):
    """Session manager that marks the memory block it injects.

    Behaves exactly like :class:`AgentCoreMemorySessionManager` except that the
    single context block it adds to the latest user message is tagged with
    :data:`MEMORY_CONTEXT_MARKER_KEY`, so the Guardrail-scoped model can send it
    unwrapped. Marking fails closed: if the base class adds anything other than
    one recognizable context block, nothing is marked and the block stays
    input-checked.

    It can also stage one turn (#923). Between :meth:`begin_turn` and
    :meth:`commit_turn` no message is written to AgentCore Memory: each message
    the agent adds is held as a copy taken when it was added, which is what the
    base class would have stored. :meth:`commit_turn` then writes the held
    copies, after scrubbing them with
    :func:`~utils.withheld_turn.scrub_withheld_turn` when the orchestrator
    replaced the model's reply. A turn that is never committed is never stored,
    so a failed write can lose a turn but cannot store text the user was not
    shown, and no event is ever rewritten or deleted.

    Only one turn can be staged at a time. :meth:`begin_turn` returns a token
    and refuses to start while another turn is staged, and :meth:`commit_turn`
    and :meth:`discard_turn` act only for the token that started the turn. Once
    a manager has staged a turn, a message added outside a staged turn is
    refused rather than written unscrubbed, so an overlapping or late
    invocation fails instead of bypassing the scrub.

    On restore, :meth:`list_messages` repairs history that does not alternate
    roles, which a partly failed commit can leave behind (see
    :func:`_alternating_history`).
    """

    # Class defaults keep managers built without ``__init__`` (tests) unstaged.
    _staged_turn: Optional[list[tuple[dict[str, Any], dict[str, Any]]]] = None
    _turn_token: Optional[object] = None
    _staging_used: bool = False

    def begin_turn(self) -> object:
        """Hold every message added from now on until :meth:`commit_turn`.

        Returns the token that commits or discards this turn. Raises
        :class:`~strands.types.exceptions.SessionException` if a turn is
        already staged, so a second invocation cannot replace or clear the
        first one's buffer.
        """
        with _STAGING_LOCK:
            if self._staged_turn is not None:
                raise SessionException("A turn is already staged on this session manager.")
            token = object()
            self._staged_turn = []
            self._turn_token = token
            self._staging_used = True
            return token

    def _end_turn(self, token: object) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        with _STAGING_LOCK:
            staged = self._staged_turn
            if staged is None or token is not self._turn_token:
                raise SessionException("The token does not match the staged turn.")
            self._staged_turn, self._turn_token = None, None
            return staged

    def discard_turn(self, token: object) -> None:
        """Drop the held messages of the turn ``token`` started; nothing is stored.

        A token that does not match the staged turn changes nothing, so this
        never raises over the exception it is usually called next to.
        """
        with _STAGING_LOCK:
            if self._staged_turn is not None and token is self._turn_token:
                self._staged_turn, self._turn_token = None, None

    def append_message(self, message: Any, agent: Any, **kwargs: Any) -> None:
        """Store the message, or hold a copy of it while a turn is staged."""
        staged = self._staged_turn
        if staged is not None:
            staged.append((message, copy.deepcopy(message)))
            return
        if self._staging_used:
            raise SessionException("A message was added outside a staged turn; it was not stored.")
        super().append_message(message, agent, **kwargs)

    def redact_latest_message(self, redact_message: Any, agent: Any, **kwargs: Any) -> None:
        """Apply a Guardrail redaction to the held copy while a turn is staged."""
        staged = self._staged_turn
        if staged is None:
            super().redact_latest_message(redact_message, agent, **kwargs)
            return
        # Same contract as ``RepositorySessionManager``: rewrite every held copy
        # of the message (a retried prompt can hold the same dict more than
        # once); when none matches, fall back to the newest held message only,
        # and only if its role matches. Otherwise nothing is rewritten.
        tracking_id = redact_message.get("tracking_id")
        matches = [
            index
            for index, (original, _) in enumerate(staged)
            if original is redact_message or (tracking_id is not None and original.get("tracking_id") == tracking_id)
        ]
        if not matches and staged and staged[-1][1].get("role") == redact_message.get("role"):
            matches = [len(staged) - 1]
        for index in matches:
            staged[index] = (staged[index][0], copy.deepcopy(redact_message))

    def commit_turn(self, agent: Any, replacement_text: Optional[str] = None, *, token: object) -> None:
        """Write the held messages of the turn ``token`` started, scrubbed first when the reply was replaced.

        The staged turn ends before any write, so a failure cannot leave it
        staged. A write that raises stops the commit and propagates; the
        messages already written are scrubbed copies, and the next restore
        repairs any role run they leave. A write is not retried, because a
        write that failed on the client may still have been stored and a retry
        would duplicate it.
        """
        messages = [held for _, held in self._end_turn(token)]
        if replacement_text is not None:
            scrub_withheld_turn(messages, replacement_text)
        for message in messages:
            super().append_message(message, agent)
        if self.config.batch_size > 1:
            self._flush_messages()

    def list_messages(
        self, session_id: str, agent_id: str, limit: Optional[int] = None, offset: int = 0, **kwargs: Any
    ):
        """Restore stored messages, repaired so user and assistant alternate.

        The fetched history is repaired first, and ``offset`` and ``limit``
        then select from the repaired sequence. Repairing a page instead would
        treat the page edges as the start and end of the session and drop a
        reply or question whose partner sits on the next page. Offsets count
        repaired messages, which are the messages the agent holds after a
        restore.

        The fetch stays bounded the way the base class bounds it. Without a
        limit (how Strands restores an agent) it reads up to the base class's
        fetch-all cap. With a limit it reads ``offset + limit`` messages plus
        :data:`_REPAIR_CONTEXT_MESSAGES` of context, and a final question is
        kept rather than dropped, because the read may have stopped before its
        reply. A selected page never starts
        with an assistant message: leading assistant messages are dropped so
        the history starts with a user turn, as Bedrock Converse requires.

        Raises:
            ValueError: If ``offset`` or ``limit`` is negative or not an integer.
        """
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit < 0):
            raise ValueError("limit must be a non-negative integer or None")
        if limit == 0:
            return []

        if limit is None:
            repaired = _alternating_history(super().list_messages(session_id, agent_id, **kwargs))
            page = repaired[offset:]
        else:
            bound = offset + limit + _REPAIR_CONTEXT_MESSAGES
            fetched = super().list_messages(session_id, agent_id, limit=bound, offset=0, **kwargs)
            # Restored tool context is filtered after the fetch, so a short
            # result does not prove the session ended here: never treat the
            # bounded read's last message as the session's last.
            repaired = _alternating_history(fetched, complete=False)
            page = repaired[offset : offset + limit]

        while page and page[0].to_message().get("role") != "user":
            page = page[1:]
        return page

    def retrieve_customer_context(self, event: MessageAddedEvent) -> None:
        """Inject retrieved memory, de-duplicate its lines, then mark it.

        The block is identified by object identity (a block present after
        ``super()`` that was not present before) and verified by shape: exactly
        one block was added, it is a dict whose ``text`` is a ``str``, and that
        text is wrapped in the configured context tag. A block that passes those
        checks has its lines de-duplicated (normalized comparison, first
        occurrence kept, order preserved) and is then marked. Any other outcome
        marks nothing and leaves the content wrapped by the Guardrail.
        """
        messages = getattr(event.agent, "messages", None)
        content = messages[-1].get("content") if messages else None
        before_ids = {id(block) for block in content} if content else set()

        super().retrieve_customer_context(event)

        if not content:
            return
        added = [block for block in content if id(block) not in before_ids]
        if len(added) != 1:
            return
        block = added[0]
        if not isinstance(block, dict):
            return
        text = block.get("text")
        tag = self.config.context_tag
        if isinstance(text, str) and text.startswith(f"<{tag}>") and text.endswith(f"</{tag}>"):
            block["text"] = _dedupe_context_block(text, tag)
            block[MEMORY_CONTEXT_MARKER_KEY] = True


def _dedupe_context_block(text: str, tag: str) -> str:
    """Collapse normalized-equal lines inside a ``<tag>…</tag>`` block.

    Keeps the first occurrence of each line and preserves order. Comparison is
    case-insensitive and whitespace-collapsed; the original (non-normalized)
    first occurrence is the one retained. This assumes single-line records: the
    base class joins records with ``\\n``, and the only long-term writer stores
    single-line pattern facts, so a line maps to one record.
    """
    inner = text[len(f"<{tag}>") : -len(f"</{tag}>")]
    seen: set = set()
    kept = []
    for line in inner.split("\n"):
        key = " ".join(line.split()).lower()
        if key in seen:
            continue
        seen.add(key)
        kept.append(line)
    return f"<{tag}>" + "\n".join(kept) + f"</{tag}>"


def _alternating_history(messages: list[Any], *, complete: bool = True) -> list[Any]:
    """Return restored messages repaired so roles alternate, starting and ending as Converse expects.

    Bedrock Converse rejects history whose roles do not alternate. Two cases
    produce a same-role run on restore:

    * Restored tool context is stripped (``filter_restored_tool_context``), so
      an assistant message with text and a tool call, its tool result, and the
      final assistant reply restore as two adjacent assistant messages.
    * A commit that wrote the question but failed on the reply leaves an
      unanswered user message before the next stored question.

    No message is dropped for being next to another of the same role:
    adjacent same-role messages are merged into one, keeping every content
    block in order. Only two positions are removed: assistant messages before
    the first user message (history must start with a user turn), and a final
    user message with no reply, because the new question is about to follow
    it. That final question is dropped only when ``complete`` says
    ``messages`` run to the end of the session; a bounded read keeps it.
    Messages are kept unchanged otherwise.
    """
    repaired: list[Any] = []
    for message in messages:
        role = message.to_message().get("role")
        if not repaired and role != "user":
            continue
        if repaired and repaired[-1].to_message().get("role") == role:
            repaired[-1] = _merged(repaired[-1], message)
        else:
            repaired.append(message)
    if complete and repaired and repaired[-1].to_message().get("role") == "user":
        repaired.pop()
    return repaired


def _merged(first: Any, second: Any) -> Any:
    """One restored message holding both messages' content, in order.

    Each side contributes the content it would restore with (its redacted form
    when it has one), so a merge cannot bring back redacted text.
    """
    first_message = first.to_message()
    content = list(first_message.get("content") or []) + list(second.to_message().get("content") or [])
    return dataclasses.replace(first, message={**first_message, "content": content}, redact_message=None)
