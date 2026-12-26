"""The chat's context blocks: everything in its instructions that can change within a thread.

Each block is computed once when a run starts. pydantic-ai keeps a block's first value in the
instructions and appends a changed value to the conversation. A block's name is its identity:
renaming one makes the library take a new snapshot in every thread.
"""

import re
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from pydantic_ai import Agent, RunContext

from training_ai.conversation_context import PreparedTurn
from training_ai.memory_context import compact
from training_ai.memory_models import MemorySource

# Ordered from the rarely to the frequently changing.
BLOCK_NAMES = (
    "constraints-and-goals",
    "earlier-observations",
    "todays-observations",
    "referenced-memories",
    "withdrawn-memories",
    "current-plan",
    "current-turn",
)

# The start of a tag in which the library frames context or speaks for the application.
FRAME_TAG = re.compile(r"<(?=\s*/?\s*(?:pyai:|system\b))", re.IGNORECASE)

CONTEXT_INSTRUCTIONS = """
# Context blocks

Context that can change during the conversation comes in the blocks below, whose ids start with
"agent:". When a block changes, the change follows the user message it was prepared for, as one of:

- <pyai:context>: the block's complete new version, which replaces all earlier ones.
- <pyai:context_diff>: a unified diff that turns the block's previous version into the new one.
  Lines it does not show are unchanged and still apply.

A block that is not repeated has not changed. The blocks are:

- current-turn: the server's date and time, and SOURCE_DATE and SOURCE_TIMEZONE of the current
  user message. When a failed answer is retried, RETRY CONTEXT lists what the failed attempt
  already committed: memory receipts with the entries they concern, and plan_receipts.
- current-plan: the plan pointer for today.
- constraints-and-goals: every applicable constraint and open goal.
- earlier-observations: recent observations recorded before today.
- todays-observations: observations recorded today, except those recorded in this conversation
  that its tool results already show.
- referenced-memories: current revisions of other entries this conversation has used, and of
  constraints and goals from its context that no longer apply, for example because they have been
  ended or closed.
- withdrawn-memories: notices for forgotten entries this conversation has used.

The memory blocks are JSON data.

## Date and time
- Use the date and time in the latest current-turn to answer date and time questions and to
  resolve relative dates in the current request, including dates passed to training-data tools.
- Do not infer the current date from model knowledge or earlier conversation turns.
- Keep dates referring to historical events anchored to their original context.
"""


def current_turn(now: datetime, source: MemorySource, prepared: PreparedTurn) -> str:
    """The clock, the message's own date and, on a retry, what the failed attempt committed."""
    today = now.date()
    yesterday, tomorrow = today - timedelta(days=1), today + timedelta(days=1)
    lines = [
        f"Current server date and time: {now.isoformat(timespec='seconds')}. "
        f"User timezone: {now.tzinfo}. "
        f"Today is {today.isoformat()} ({now.strftime('%A')}); "
        f"yesterday is {yesterday.isoformat()}; tomorrow is {tomorrow.isoformat()}.",
        f"SOURCE_DATE: {source.timestamp.astimezone(ZoneInfo(source.timezone)).isoformat()}",
        f"SOURCE_TIMEZONE: {source.timezone}",
    ]
    retry: dict[str, list] = {}
    if prepared.receipts:
        retry |= {"receipts": prepared.receipts, "entries": prepared.receipt_targets.entries}
    if prepared.plan_receipts:
        retry["plan_receipts"] = list(prepared.plan_receipts)
    if retry:
        lines.append("RETRY CONTEXT (JSON data): " + compact(retry))
    return "\n".join(lines)


def context_blocks(
    now: datetime, source: MemorySource, prepared: PreparedTurn, pointer: str
) -> dict[str, str]:
    """Every block's value for one run, by name.

    A memory block must stay on one line: the library sends a changed block as a line diff when
    that is shorter, and a diff of a single line never is. It is also never empty, because the
    library announces an empty block as withdrawn.

    The library frames a block without escaping it, so text from a document or a memory could close
    the block and open another. The JSON escape used for it leaves the value of a memory block
    unchanged.
    """
    withdrawals = prepared.receipt_targets.withdrawals + prepared.history.withdrawals
    blocks = {
        "constraints-and-goals": compact({"entries": prepared.required.entries}),
        "earlier-observations": compact({"entries": prepared.earlier_observations.entries}),
        "todays-observations": compact({"entries": prepared.todays_observations.entries}),
        "referenced-memories": compact({"entries": prepared.history.entries}),
        "withdrawn-memories": compact({"withdrawals": withdrawals}),
        "current-plan": pointer,
        "current-turn": current_turn(now, source, prepared),
    }
    return {name: FRAME_TAG.sub(r"\\u003c", value) for name, value in blocks.items()}


class ContextCarrying(Protocol):
    """Deps of a conversation run: the block values prepared before it."""

    @property
    def context(self) -> Mapping[str, str]: ...


def add_context_blocks(agent: Agent[Any, Any]) -> None:
    for name in BLOCK_NAMES:
        _add_block(agent, name)


def _add_block(agent: Agent[Any, Any], name: str) -> None:
    @agent.instructions(name=name, on_change="append")
    def block(ctx: RunContext[ContextCarrying]) -> str:
        return ctx.deps.context[name]
