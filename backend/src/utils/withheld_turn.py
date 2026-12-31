"""Scrub a turn whose model output the orchestrator withheld or replaced.

When the orchestrator returns a deterministic replacement instead of the
model's own reply, nothing the model wrote during that turn may reach a later
turn as conversation context. :func:`scrub_withheld_turn` rewrites the turn's
messages in place:

* every assistant message loses its text and reasoning blocks and keeps only
  its ``toolUse`` blocks, with each tool input cleared, because the model
  writes tool inputs too;
* every ``toolResult`` keeps its ID and status but loses its output;
* the text the user was shown is stored as the turn's final assistant reply,
  appended when the turn does not already end with an assistant message (a
  model call that failed first, or a turn that ended on a tool result), so the
  stored history still alternates user and assistant.

User text blocks (the question itself) are left unchanged.
"""

# Standard library
from typing import Any

__all__ = ["WITHHELD_TOOL_OUTPUT", "scrub_withheld_turn"]

WITHHELD_TOOL_OUTPUT = "Tool output withheld."


def scrub_withheld_turn(messages: list[dict[str, Any]], shown_text: str) -> None:
    """Replace every model-authored value in ``messages`` and end them with ``shown_text``.

    ``messages`` are the messages added during one invocation, in order. The
    list is changed in place and may grow by one assistant message. An empty
    list stays empty, so no reply is stored without its question.
    """
    for message in messages:
        content = message.get("content") or []
        if message.get("role") == "assistant":
            kept = []
            for block in content:
                tool_use = block.get("toolUse")
                if isinstance(tool_use, dict):
                    tool_use["input"] = {}
                    kept.append(block)
            message["content"] = kept
        elif message.get("role") == "user":
            for block in content:
                tool_result = block.get("toolResult")
                if isinstance(tool_result, dict):
                    tool_result["content"] = [{"text": WITHHELD_TOOL_OUTPUT}]

    for message in messages:
        if message.get("role") == "assistant" and not message["content"]:
            message["content"] = [{"text": shown_text}]

    if messages and messages[-1].get("role") == "assistant":
        last = messages[-1]["content"]
        if last != [{"text": shown_text}]:
            last.insert(0, {"text": shown_text})
    elif messages:
        messages.append({"role": "assistant", "content": [{"text": shown_text}]})
