"""The history leak in #923: a withheld or replaced reply never reaches a later turn.

This covers only session history. Whether a first-turn reply is withheld is
the financial guard's decision and is not changed here.

These tests run the real ``run_orchestrator`` with a real Strands ``Agent``
(driven by a scripted model), the real ``MemoryScopedSessionManager``, and the
real AgentCore converter. Only the AgentCore memory client is faked, by an
in-process event store that records every ``CreateEvent`` payload and replays
the stored events on the next turn, the way the service does. A second turn
therefore sees exactly what the first turn stored.
"""

# Standard library
import json
from contextlib import ExitStack
from typing import Any, Callable, Optional
from unittest.mock import MagicMock, patch

# Third-party packages
import bedrock_agentcore.memory.integrations.strands.session_manager as sdk_session_manager
import pytest
from strands import Agent as StrandsAgent
from strands import tool
from strands.models.model import Model
from strands.types.exceptions import SessionException
from strands.types.session import SessionMessage

# Local modules
import agents.orchestrator as orch
from agents.financial_guard import withheld_financial_reply_notice
from utils.memory_context import _REPAIR_CONTEXT_MESSAGES, MemoryScopedSessionManager, _alternating_history
from utils.withheld_turn import WITHHELD_TOOL_OUTPUT, scrub_withheld_turn

# conftest's autouse fixture replaces `agents.orchestrator.run_orchestrator` in
# unit tests; keep the real one.
_real_run_orchestrator = orch.run_orchestrator

pytestmark = pytest.mark.unit

_SIZING_QUERY = (
    "How should I size GameLift capacity for a new 10-player match game expecting 100,000 peak concurrent players?"
)
_FOLLOWUP_QUERY = "What about a launch-day peak that lasts only two hours?"
_COST_QUERY = "How much will GameLift capacity for 100,000 peak players cost per month?"
_CONTEXT = {"user_id": "actor-synthetic-923", "session_id": "session-synthetic-923"}

_RETURNED_REPLY = (
    "## GameLift Capacity Sizing\n\n"
    "- Peak concurrent players: 100,000\n"
    "- Players per match: 10\n\n"
    "With 6 game sessions per instance, plan for about 1,667 instances."
)
_WITHHELD_FIGURE = "1,667"
_WITHHELD_REPLY = "Plan for 1,667 instances; that costs about $4,200 per month."
_REPEATED_REPLY = "Under the earlier assumptions you need about 1,667 instances."
_FRESH_REPLY = "Share your expected peak and match size, and I will size the launch-day capacity."


class _FakeMemoryStore:
    """In-process stand-in for the AgentCore memory client and data-plane client."""

    def __init__(self) -> None:
        self.message_events: list[dict[str, Any]] = []
        self.state_events: list[dict[str, Any]] = []
        self.create_event_payloads: list[list[tuple[str, str]]] = []
        self.actor_id: Optional[str] = None
        self.list_max_results: list[Optional[int]] = []
        self.fail_create_event: Optional[Callable[[list[tuple[str, str]]], bool]] = None
        self.gmdp_client = MagicMock()
        self.gmdp_client.create_event.side_effect = self._create_state_event
        self.gmdp_client.delete_event.side_effect = RuntimeError("DeleteEvent failed")

    def _create_state_event(self, **kwargs: Any) -> dict[str, Any]:
        self.actor_id = self.actor_id or kwargs["actorId"]
        event = {
            "eventId": f"state-{len(self.state_events)}",
            "payload": kwargs["payload"],
            "metadata": kwargs.get("metadata") or {},
        }
        self.state_events.append(event)
        return {"event": event}

    def create_event(self, *, memory_id: str, actor_id: str, session_id: str, messages, **kwargs: Any):
        self.create_event_payloads.append(list(messages))
        if self.fail_create_event is not None and self.fail_create_event(list(messages)):
            raise RuntimeError("CreateEvent failed")
        self.actor_id = self.actor_id or actor_id
        event = {
            "eventId": f"message-{len(self.message_events)}",
            "payload": [
                {"conversational": {"content": {"text": text}, "role": role.upper()}} for text, role in messages
            ],
        }
        self.message_events.append(event)
        return event

    def list_events(self, *, memory_id: str, actor_id: str, session_id: str, max_results=None, **kwargs: Any):
        if actor_id != self.actor_id:
            return []
        event_metadata = kwargs.get("event_metadata")
        if event_metadata is None:
            self.list_max_results.append(max_results)
            events = list(reversed(self.message_events))
        else:
            wanted = json.dumps(event_metadata)
            events = [
                event
                for event in reversed(self.state_events)
                if event["metadata"] and all(value["stringValue"] in wanted for value in event["metadata"].values())
            ]
        return events[:max_results] if max_results else events

    def retrieve_memories(self, **kwargs: Any) -> list:
        return []

    def stored_text(self) -> str:
        return " ".join(text for payload in self.create_event_payloads for text, _ in payload)

    def persisted_text(self) -> str:
        return json.dumps(self.message_events)


def _text_events(text: str) -> list[dict[str, Any]]:
    return [
        {"messageStart": {"role": "assistant"}},
        {"contentBlockStart": {"start": {}}},
        {"contentBlockDelta": {"delta": {"text": text}}},
        {"contentBlockStop": {}},
        {"messageStop": {"stopReason": "end_turn"}},
    ]


def _text_and_tool_events(text: str, tool_name: str, tool_input: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"messageStart": {"role": "assistant"}},
        {"contentBlockStart": {"start": {}}},
        {"contentBlockDelta": {"delta": {"text": text}}},
        {"contentBlockStop": {}},
        {"contentBlockStart": {"start": {"toolUse": {"toolUseId": "tu-923", "name": tool_name}}}},
        {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(tool_input)}}}},
        {"contentBlockStop": {}},
        {"messageStop": {"stopReason": "tool_use"}},
    ]


class _ScriptedModel(Model):
    """A Strands model whose reply is chosen by ``script(call_index, messages)``.

    ``script`` returns a list of stream events, or raises to fail the model call.
    """

    def __init__(self, script: Callable[[int, list], list[dict[str, Any]]]) -> None:
        self._script = script
        self._calls = 0

    def get_config(self) -> dict:  # pragma: no cover - trivial
        return {}

    def update_config(self, **kwargs: Any) -> None:  # pragma: no cover - trivial
        pass

    async def structured_output(self, output_model, prompt, system_prompt=None, **kwargs):  # pragma: no cover
        yield {"output": None}

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
        self._calls += 1
        for event in self._script(self._calls, messages):
            yield event


@tool
def fleet_count(region: str) -> str:
    """Count fleets in a Region."""
    return "2 fleets"


@tool
def capacity_lookup(region: str, note: str = "") -> str:
    """Look up capacity for a Region; always fails in these tests."""
    raise RuntimeError("lookup failed after sizing 1,667 instances at $4,200")


def _run_turns(
    store: _FakeMemoryStore,
    turns: list[tuple[str, Callable]],
    session_manager_class: Any = MemoryScopedSessionManager,
) -> list[str]:
    """Run each (query, script) turn through the real orchestrator and memory stack."""
    responses = []
    for query, script in turns:
        model = _ScriptedModel(script)

        def build_agent(*args: Any, **kwargs: Any) -> StrandsAgent:
            kwargs["model"] = model
            kwargs["tools"] = [capacity_lookup, fleet_count]
            return StrandsAgent(**kwargs)

        with ExitStack() as stack:
            stack.enter_context(patch.object(orch, "USE_BEDROCK_SESSIONS", True))
            stack.enter_context(patch.object(orch, "BEDROCK_AGENTCORE_MEMORY_ID", "mem-synthetic-923"))
            stack.enter_context(patch.object(orch, "SEMANTIC_MEMORY_AVAILABLE", False))
            stack.enter_context(patch.object(orch, "AgentCoreMemorySessionManager", session_manager_class))
            stack.enter_context(patch.object(orch, "create_bedrock_model_with_overrides", MagicMock()))
            stack.enter_context(patch.object(orch, "create_cached_bedrock_model", MagicMock()))
            stack.enter_context(patch.object(orch, "Agent", build_agent))
            stack.enter_context(patch.object(sdk_session_manager, "MemoryClient", return_value=store))
            boto_session = stack.enter_context(patch.object(sdk_session_manager.boto3, "Session"))
            boto_session.return_value.client.return_value = store.gmdp_client
            responses.append(str(_real_run_orchestrator(query, context=_CONTEXT)).strip())
    return responses


def _assert_roles_alternate(messages: list) -> None:
    roles = [message["role"] for message in messages]
    assert all(first != second for first, second in zip(roles, roles[1:])), roles


def _followup_script(call: int, messages: list) -> list[dict[str, Any]]:
    """The model repeats the withheld figure if it can read it in history.

    It also checks that the restored history alternates user and assistant, as
    Bedrock Converse requires.
    """
    _assert_roles_alternate(messages)
    return _text_events(_REPEATED_REPLY if _WITHHELD_FIGURE in json.dumps(messages) else _FRESH_REPLY)


def _stored_messages(store: _FakeMemoryStore) -> list[dict[str, Any]]:
    """Every message a CreateEvent call carried, including calls that failed."""
    return [json.loads(text)["message"] for payload in store.create_event_payloads for text, _ in payload]


def _stored_messages_written(store: _FakeMemoryStore) -> list[dict[str, Any]]:
    """Only the messages the store actually kept."""
    return [
        json.loads(item["conversational"]["content"]["text"])["message"]
        for event in store.message_events
        for item in event["payload"]
    ]


def _build_manager(store: _FakeMemoryStore, *, attach_agent: bool = True) -> MemoryScopedSessionManager:
    """A real scoped session manager over the fake store, with no network call.

    ``attach_agent`` registers agent ``default`` for direct ``append_message``
    calls; leave it off when a real Strands agent will initialize the manager.
    """
    config = sdk_session_manager.AgentCoreMemoryConfig(
        memory_id="mem-synthetic-923", session_id="s-923", actor_id="actor-923"
    )
    with (
        patch.object(sdk_session_manager, "MemoryClient", return_value=store),
        patch.object(sdk_session_manager.boto3, "Session") as boto_session,
    ):
        boto_session.return_value.client.return_value = store.gmdp_client
        manager = MemoryScopedSessionManager(agentcore_memory_config=config, region_name="us-west-2")
    if attach_agent:
        manager._latest_agent_message["default"] = None
    return manager


class TestHistoryLeakTwoTurns:
    def test_returned_reply_is_kept_as_history(self) -> None:
        store = _FakeMemoryStore()
        responses = _run_turns(
            store,
            [
                (_SIZING_QUERY, lambda call, messages: _text_events(_RETURNED_REPLY)),
                (_FOLLOWUP_QUERY, _followup_script),
            ],
        )

        assert responses[0] == _RETURNED_REPLY
        # A reply the user saw is ordinary history, so the follow-up may use it.
        assert responses[1] == _REPEATED_REPLY
        assert _stored_messages(store)[1]["content"] == [{"text": _RETURNED_REPLY}]
        store.gmdp_client.delete_event.assert_not_called()

    def test_withheld_reply_does_not_reach_memory_or_the_next_turn(self) -> None:
        store = _FakeMemoryStore()
        responses = _run_turns(
            store,
            [
                (_SIZING_QUERY, lambda call, messages: _text_events(_WITHHELD_REPLY)),
                (_FOLLOWUP_QUERY, _followup_script),
            ],
        )

        assert responses == [withheld_financial_reply_notice(), _FRESH_REPLY]
        assert _WITHHELD_FIGURE not in store.stored_text()
        assert "$4,200" not in store.stored_text()
        # The exact create_event payload for the turn-1 reply is the shown notice.
        reply = json.loads(store.create_event_payloads[1][0][0])
        assert store.create_event_payloads[1][0][1] == "assistant"
        assert reply["message"]["content"] == [{"text": withheld_financial_reply_notice()}]
        assert reply.get("redact_message") is None
        store.gmdp_client.delete_event.assert_not_called()

    def test_text_and_tool_turn_that_fails_is_scrubbed(self) -> None:
        """A text-plus-tool message with a figure in the tool input, a failing tool, then a failing model call."""

        def failing_script(call: int, messages: list) -> list[dict[str, Any]]:
            if call == 1:
                return _text_and_tool_events(
                    _WITHHELD_REPLY,
                    "capacity_lookup",
                    {"region": "us-west-2", "note": "budget $4,200 for 1,667 instances"},
                )
            raise RuntimeError("model call failed")

        store = _FakeMemoryStore()
        [shown] = _run_turns(store, [(_COST_QUERY, failing_script)])

        # The handled-exception path returns deterministic guidance, not the model text.
        assert _WITHHELD_FIGURE not in shown
        assert _WITHHELD_FIGURE not in store.stored_text()
        assert "$4,200" not in store.stored_text()
        stored = _stored_messages(store)
        assert [m["role"] for m in stored] == ["user", "assistant", "user", "assistant"]
        tool_uses = [block["toolUse"] for m in stored for block in m["content"] if "toolUse" in block]
        assert tool_uses and all(tool_use["input"] == {} for tool_use in tool_uses)
        tool_results = [block["toolResult"] for m in stored for block in m["content"] if "toolResult" in block]
        assert tool_results and all(result["content"] == [{"text": WITHHELD_TOOL_OUTPUT}] for result in tool_results)
        # The shown text is the final stored reply, after the tool result.
        assert [block.get("text", "").strip() for block in stored[-1]["content"]] == [shown]

        assert _run_turns(store, [(_FOLLOWUP_QUERY, _followup_script)]) == [_FRESH_REPLY]

    def test_text_before_a_tool_call_reaches_the_next_turn(self) -> None:
        """A returned turn with text, a tool call and a final reply restores both texts."""
        explanation = "Let me count the fleets in us-west-2."
        final = "You have 2 fleets in us-west-2."

        def tool_script(call: int, messages: list) -> list[dict[str, Any]]:
            if call == 1:
                return _text_and_tool_events(explanation, "fleet_count", {"region": "us-west-2"})
            return _text_events(final)

        seen: list[str] = []

        def followup(call: int, messages: list) -> list[dict[str, Any]]:
            _assert_roles_alternate(messages)
            seen.append(json.dumps(messages))
            return _text_events(_FRESH_REPLY)

        store = _FakeMemoryStore()
        responses = _run_turns(store, [("What fleets do I have?", tool_script), (_FOLLOWUP_QUERY, followup)])

        assert responses == [final, _FRESH_REPLY]
        assert explanation in seen[0]
        assert final in seen[0]

    def test_model_failure_on_first_call_stores_the_shown_reply(self) -> None:
        def failing_script(call: int, messages: list) -> list[dict[str, Any]]:
            raise RuntimeError("model call failed")

        store = _FakeMemoryStore()
        [shown] = _run_turns(store, [(_COST_QUERY, failing_script)])

        stored = _stored_messages(store)
        assert [m["role"] for m in stored] == ["user", "assistant"]
        assert [block["text"].strip() for block in stored[1]["content"]] == [shown]
        assert _run_turns(store, [(_FOLLOWUP_QUERY, _followup_script)]) == [_FRESH_REPLY]


class TestFailClosedWrites:
    def test_create_event_failure_on_the_reply_stores_no_withheld_text_and_history_still_alternates(self) -> None:
        store = _FakeMemoryStore()
        store.fail_create_event = lambda messages: any(role == "assistant" for _, role in messages)
        responses = _run_turns(store, [(_SIZING_QUERY, lambda call, messages: _text_events(_WITHHELD_REPLY))])

        assert responses == [withheld_financial_reply_notice()]
        # Every attempted write, including the failed one, carried only shown text.
        assert _WITHHELD_FIGURE not in store.stored_text()
        assert _WITHHELD_FIGURE not in store.persisted_text()
        # The question was stored without its reply.
        assert [m["role"] for m in _stored_messages_written(store)] == ["user"]

        # The next turn restores repaired history: the follow-up script asserts
        # the roles it receives alternate.
        store.fail_create_event = None
        assert _run_turns(store, [(_FOLLOWUP_QUERY, _followup_script)]) == [_FRESH_REPLY]

    def test_create_event_failure_on_the_question_stores_nothing_from_the_turn(self) -> None:
        store = _FakeMemoryStore()
        store.fail_create_event = lambda messages: True
        responses = _run_turns(store, [(_SIZING_QUERY, lambda call, messages: _text_events(_WITHHELD_REPLY))])

        assert responses == [withheld_financial_reply_notice()]
        assert store.message_events == []
        assert _WITHHELD_FIGURE not in store.stored_text()

    def test_unhandled_failure_reaches_the_caller_and_stores_nothing(self) -> None:
        def failing_script(call: int, messages: list) -> list[dict[str, Any]]:
            raise RuntimeError("model call failed")

        store = _FakeMemoryStore()
        with pytest.raises(RuntimeError, match="model call failed"):
            _run_turns(store, [("Show me my GameLift fleets.", failing_script)])

        assert store.message_events == []

    def test_guardrail_redaction_through_the_agent_stores_only_the_redacted_question(self) -> None:
        def redacting_script(call: int, messages: list) -> list[dict[str, Any]]:
            return [
                {"messageStart": {"role": "assistant"}},
                {"contentBlockStart": {"start": {}}},
                {"contentBlockDelta": {"delta": {"text": "Sorry, I cannot help with that."}}},
                {"contentBlockStop": {}},
                {"redactContent": {"redactUserContentMessage": "[User input redacted.]"}},
                {"messageStop": {"stopReason": "guardrail_intervened"}},
            ]

        store = _FakeMemoryStore()
        _run_turns(store, [("My passphrase is zebra-923. What fleets do I have?", redacting_script)])

        stored = _stored_messages(store)
        assert stored[0]["role"] == "user"
        assert stored[0]["content"] == [{"text": "[User input redacted.]"}]
        assert "zebra-923" not in store.stored_text()


class TestOverlappingTurns:
    """Only one turn can be staged on a session manager at a time."""

    def test_second_begin_turn_is_refused_and_the_first_turn_is_kept(self) -> None:
        store = _FakeMemoryStore()
        manager = _build_manager(store)
        agent = MagicMock(agent_id="default")

        token = manager.begin_turn()
        manager.append_message({"role": "user", "content": [{"text": "question"}]}, agent)
        with pytest.raises(SessionException):
            token = manager.begin_turn()
        manager.append_message({"role": "assistant", "content": [{"text": _WITHHELD_REPLY}]}, agent)
        # The first turn's buffer survived the refused second start and is scrubbed on commit.
        manager.commit_turn(agent, "shown", token=token)

        assert [m["content"] for m in _stored_messages(store)] == [[{"text": "question"}], [{"text": "shown"}]]

    def test_commit_with_another_token_writes_nothing(self) -> None:
        store = _FakeMemoryStore()
        manager = _build_manager(store)
        agent = MagicMock(agent_id="default")

        token = manager.begin_turn()
        manager.append_message({"role": "assistant", "content": [{"text": _WITHHELD_REPLY}]}, agent)
        with pytest.raises(SessionException):
            manager.commit_turn(agent, None, token=object())
        manager.discard_turn(object())

        assert store.create_event_payloads == []
        manager.discard_turn(token)
        assert store.create_event_payloads == []

    def test_message_after_the_turn_is_committed_is_refused(self) -> None:
        store = _FakeMemoryStore()
        manager = _build_manager(store)
        agent = MagicMock(agent_id="default")

        token = manager.begin_turn()
        manager.commit_turn(agent, None, token=token)
        with pytest.raises(SessionException):
            manager.append_message({"role": "assistant", "content": [{"text": _WITHHELD_REPLY}]}, agent)

        assert store.create_event_payloads == []

    def test_overlapping_invocation_on_a_shared_manager_stores_no_withheld_text(self) -> None:
        """A second invocation on a manager with a staged turn fails instead of writing unscrubbed."""
        store = _FakeMemoryStore()
        shared = _build_manager(store, attach_agent=False)
        shared.begin_turn()

        with pytest.raises(SessionException):
            _run_turns(
                store,
                [(_SIZING_QUERY, lambda call, messages: _text_events(_WITHHELD_REPLY))],
                session_manager_class=lambda *args, **kwargs: shared,
            )

        assert store.create_event_payloads == []


class TestHistoryRepair:
    @staticmethod
    def _messages(*roles: str) -> list[SessionMessage]:
        return [
            SessionMessage.from_message({"role": role, "content": [{"text": f"{role}-{index}"}]}, index)
            for index, role in enumerate(roles)
        ]

    @pytest.mark.parametrize(
        ("roles", "expected"),
        [
            (("user", "assistant"), [("user", ["user-0"]), ("assistant", ["assistant-1"])]),
            (("user", "assistant", "user"), [("user", ["user-0"]), ("assistant", ["assistant-1"])]),
            # An unanswered question before the next one: both questions are kept.
            (
                ("user", "user", "assistant"),
                [("user", ["user-0", "user-1"]), ("assistant", ["assistant-2"])],
            ),
            # Stripped tool context leaves two assistant messages: both texts are kept.
            (
                ("assistant", "user", "assistant", "assistant"),
                [("user", ["user-1"]), ("assistant", ["assistant-2", "assistant-3"])],
            ),
            (("user",), []),
            ((), []),
        ],
    )
    def test_restored_history_alternates_and_keeps_every_reply(
        self, roles: tuple[str, ...], expected: list[tuple[str, list[str]]]
    ) -> None:
        repaired = _alternating_history(self._messages(*roles))

        assert [
            (m.to_message()["role"], [block["text"] for block in m.to_message()["content"]]) for m in repaired
        ] == expected

    @staticmethod
    def _stored_session(*roles: str) -> MemoryScopedSessionManager:
        """A real manager whose store already holds one message per role, in order."""
        manager = _build_manager(_FakeMemoryStore())
        agent = MagicMock(agent_id="default")
        for index, role in enumerate(roles):
            manager.append_message({"role": role, "content": [{"text": f"{role}-{index}"}]}, agent)
        return manager

    @staticmethod
    def _texts(messages: list[SessionMessage]) -> list[list[str]]:
        return [[block["text"] for block in m.to_message()["content"]] for m in messages]

    @pytest.mark.parametrize(
        ("roles", "offset", "limit", "expected"),
        [
            # A page edge is not a session edge: one message is still returned.
            (("user", "assistant", "user", "assistant"), 0, 1, [["user-0"]]),
            # A page never starts with an assistant message.
            (("user", "assistant", "user", "assistant"), 1, 2, [["user-2"]]),
            (("user", "assistant", "user", "assistant"), 1, None, [["user-2"], ["assistant-3"]]),
            (("user", "assistant", "user", "assistant"), 3, 1, []),
            # An offset starting on a user message keeps it and its reply.
            (("user", "assistant", "user", "assistant"), 2, None, [["user-2"], ["assistant-3"]]),
            # Offsets count repaired messages: the unanswered pair is one message.
            (("user", "user", "assistant", "user", "assistant"), 1, None, [["user-3"], ["assistant-4"]]),
            # A full read drops a true trailing question before slicing.
            (("user", "assistant", "user"), 0, None, [["user-0"], ["assistant-1"]]),
            (("user", "assistant", "user"), 1, None, []),
            # A bounded read cannot tell a page end from the session end, so it keeps the question.
            (("user", "assistant", "user"), 0, 3, [["user-0"], ["assistant-1"], ["user-2"]]),
        ],
    )
    def test_pagination_selects_from_the_repaired_history(
        self, roles: tuple[str, ...], offset: int, limit: Optional[int], expected: list[list[str]]
    ) -> None:
        manager = self._stored_session(*roles)

        page = manager.list_messages("s-923", "default", limit=limit, offset=offset)

        assert self._texts(page) == expected

    @pytest.mark.parametrize(("offset", "limit"), [(-1, None), (-1, 1), (0, -1), (1, -2), (True, None), (0, 1.5)])
    def test_negative_or_non_integer_paging_is_rejected(self, offset: Any, limit: Any) -> None:
        manager = self._stored_session("user", "assistant")

        with pytest.raises(ValueError):
            manager.list_messages("s-923", "default", limit=limit, offset=offset)

    def test_zero_limit_reads_nothing(self) -> None:
        manager = self._stored_session("user", "assistant")
        store = manager.memory_client
        store.list_max_results.clear()

        assert manager.list_messages("s-923", "default", limit=0) == []
        assert store.list_max_results == []

    def test_bounded_read_fetches_only_the_page_and_its_context(self) -> None:
        manager = self._stored_session(*(["user", "assistant"] * 6))
        store = manager.memory_client
        store.list_max_results.clear()

        page = manager.list_messages("s-923", "default", limit=2, offset=1)

        assert store.list_max_results == [1 + 2 + _REPAIR_CONTEXT_MESSAGES]
        # The read covers the newest 7 messages, as the base class's bounded read
        # does: assistant-5 .. assistant-11. Repair drops the leading assistant,
        # the page [assistant-7, user-8] drops its leading assistant too.
        assert self._texts(page) == [["user-8"]]

    def test_merge_uses_the_redacted_form(self) -> None:
        question = SessionMessage.from_message({"role": "user", "content": [{"text": "q"}]}, 0)
        first = SessionMessage.from_message({"role": "assistant", "content": [{"text": "original"}]}, 1)
        first.redact_message = {"role": "assistant", "content": [{"text": "[redacted]"}]}
        second = SessionMessage.from_message({"role": "assistant", "content": [{"text": "final"}]}, 2)

        [_, merged] = _alternating_history([question, first, second])

        assert merged.to_message()["content"] == [{"text": "[redacted]"}, {"text": "final"}]


class TestStagedRedaction:
    """Staged Guardrail redaction follows the Strands ``redact_latest_message`` contract."""

    _manager = staticmethod(lambda store: _build_manager(store))

    @staticmethod
    def _committed(store: _FakeMemoryStore) -> list[dict[str, Any]]:
        return _stored_messages(store)

    def test_every_identity_match_is_redacted(self) -> None:
        store = _FakeMemoryStore()
        manager = self._manager(store)
        agent = MagicMock(agent_id="default")
        user = {"role": "user", "content": [{"text": "blocked words"}]}

        token = manager.begin_turn()
        manager.append_message(user, agent)
        manager.append_message(user, agent)
        user["content"] = [{"text": "[redacted]"}]
        manager.redact_latest_message(user, agent)
        assert store.create_event_payloads == []
        manager.commit_turn(agent, token=token)

        assert [m["content"] for m in self._committed(store)] == [[{"text": "[redacted]"}]] * 2

    def test_every_tracking_id_match_is_redacted(self) -> None:
        store = _FakeMemoryStore()
        manager = self._manager(store)
        agent = MagicMock(agent_id="default")

        token = manager.begin_turn()
        manager.append_message({"role": "user", "content": [{"text": "blocked"}], "tracking_id": "t-1"}, agent)
        manager.append_message({"role": "assistant", "content": [{"text": "reply"}]}, agent)
        manager.append_message({"role": "user", "content": [{"text": "blocked"}], "tracking_id": "t-1"}, agent)
        manager.redact_latest_message(
            {"role": "user", "content": [{"text": "[redacted]"}], "tracking_id": "t-1"}, agent
        )
        manager.commit_turn(agent, token=token)

        assert [m["content"] for m in self._committed(store)] == [
            [{"text": "[redacted]"}],
            [{"text": "reply"}],
            [{"text": "[redacted]"}],
        ]

    def test_fallback_redacts_the_newest_message_when_its_role_matches(self) -> None:
        store = _FakeMemoryStore()
        manager = self._manager(store)
        agent = MagicMock(agent_id="default")

        token = manager.begin_turn()
        manager.append_message({"role": "user", "content": [{"text": "older"}]}, agent)
        manager.append_message({"role": "user", "content": [{"text": "newest"}]}, agent)
        manager.redact_latest_message({"role": "user", "content": [{"text": "[redacted]"}]}, agent)
        manager.commit_turn(agent, token=token)

        assert [m["content"] for m in self._committed(store)] == [[{"text": "older"}], [{"text": "[redacted]"}]]

    def test_fallback_rewrites_nothing_when_the_newest_role_differs(self) -> None:
        store = _FakeMemoryStore()
        manager = self._manager(store)
        agent = MagicMock(agent_id="default")

        token = manager.begin_turn()
        manager.append_message({"role": "user", "content": [{"text": "question"}]}, agent)
        manager.append_message({"role": "assistant", "content": [{"text": "reply"}]}, agent)
        manager.redact_latest_message({"role": "user", "content": [{"text": "[redacted]"}]}, agent)
        manager.commit_turn(agent, token=token)

        assert [m["content"] for m in self._committed(store)] == [[{"text": "question"}], [{"text": "reply"}]]

    def test_uncommitted_turn_is_never_written(self) -> None:
        store = _FakeMemoryStore()
        manager = self._manager(store)
        agent = MagicMock(agent_id="default")

        token = manager.begin_turn()
        manager.append_message({"role": "user", "content": [{"text": "question"}]}, agent)
        manager.append_message({"role": "assistant", "content": [{"text": _WITHHELD_REPLY}]}, agent)
        manager.discard_turn(token)

        assert store.create_event_payloads == []


def test_scrub_clears_every_model_authored_value() -> None:
    messages = [
        {"role": "user", "content": [{"text": "question"}]},
        {
            "role": "assistant",
            "content": [
                {"reasoningContent": {"reasoningText": {"text": "1,667"}}},
                {"text": "first 1,667"},
                {"toolUse": {"toolUseId": "t1", "name": "x", "input": {"note": "1,667 at $4,200"}}},
            ],
        },
        {
            "role": "user",
            "content": [{"toolResult": {"toolUseId": "t1", "status": "error", "content": [{"text": "$4,200"}]}}],
        },
    ]

    scrub_withheld_turn(messages, "shown")

    assert messages[0]["content"] == [{"text": "question"}]
    assert messages[1]["content"] == [{"toolUse": {"toolUseId": "t1", "name": "x", "input": {}}}]
    assert messages[2]["content"][0]["toolResult"]["content"] == [{"text": WITHHELD_TOOL_OUTPUT}]
    # The turn ended on a tool result, so the shown text is appended as the final reply.
    assert messages[3] == {"role": "assistant", "content": [{"text": "shown"}]}
    assert "1,667" not in json.dumps(messages)
    assert "4,200" not in json.dumps(messages)


def test_scrub_puts_the_shown_text_in_a_final_assistant_message() -> None:
    messages = [
        {"role": "user", "content": [{"text": "question"}]},
        {"role": "assistant", "content": [{"text": "1,667"}]},
    ]

    scrub_withheld_turn(messages, "shown")

    assert messages == [
        {"role": "user", "content": [{"text": "question"}]},
        {"role": "assistant", "content": [{"text": "shown"}]},
    ]


def test_scrub_of_an_empty_turn_stores_no_reply() -> None:
    messages: list[dict[str, Any]] = []

    scrub_withheld_turn(messages, "shown")

    assert messages == []
