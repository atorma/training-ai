"""Where a thread's context starts: which saved messages a run continues, and when it restarts.

The library records the context a request was sent with on its user message. The latest snapshot
among the replayed messages is the context start. A run continues from it, or restarts by leaving
every snapshot out, which makes the library take a new one at the current message.
"""

import sqlite3
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from pydantic_ai.messages import (
    InstructionBaselinePart,
    ModelMessage,
    ModelRequest,
    TextPart,
    ThinkingPart,
    ToolCallPart,
)

from training_ai.memory_context import is_required


def has_snapshot(message: ModelMessage) -> bool:
    return any(isinstance(part, InstructionBaselinePart) for part in message.parts)


def context_time(
    db: sqlite3.Connection,
    thread_id: str,
    snapshots: Sequence[int],
    attached: Sequence[int],
) -> str | None:
    """When the context the thread continues from was taken, or `None` when it must restart.

    `snapshots` and `attached` are the sequences of the replayed user messages that hold a context
    snapshot and of those that had attachments.

    It is the start of the run that took it, not the end, so that an entry forgotten during that
    run counts as forgotten later.

    Changed instructions or tools do not restart it here. The library takes a new snapshot when the
    fixed instructions change, and recovers when a provider rejects reasoning because of either."""
    if not snapshots:
        return None
    start = max(snapshots)
    # Placeholders have replaced the attachments' content, so the messages are not as they were.
    if any(sequence >= start for sequence in attached):
        return None
    taken = db.execute(
        "SELECT created_at FROM runs WHERE thread_id=? AND user_sequence=? AND status='completed'",
        (thread_id, start),
    ).fetchone()[0]
    # Whether or not the context held the entry: finding out would mean reading the library's parts.
    forgotten = db.execute(
        "SELECT 1 FROM memory_entries WHERE forgotten_at > ? LIMIT 1", (taken,)
    ).fetchone()
    return None if forgotten else taken


def applied_since(
    db: sqlite3.Connection, thread_id: str, taken: str, zone: ZoneInfo
) -> set[tuple[str, int]]:
    """(entry ID, revision) of every constraint and goal that applied when one of the thread's
    completed runs started, from the run that took the context on.

    Those that no longer apply have left the block that lists what does, which alone would not say
    why. Looking at every such run, not only the latest, keeps them listed until a restart."""
    return {
        (row["entry_id"], row["revision"])
        for row in db.execute(
            "SELECT runs.created_at, then_.* FROM runs JOIN memory_revisions AS then_ "
            "ON then_.revision = (SELECT MAX(revision) FROM memory_revisions "
            "WHERE entry_id = then_.entry_id AND changed_at <= runs.created_at) "
            "WHERE runs.thread_id = ? AND runs.status = 'completed' AND runs.created_at >= ? "
            "AND then_.kind IN ('constraint', 'goal')",
            (thread_id, taken),
        )
        if is_required(row, datetime.fromisoformat(row["created_at"]).astimezone(zone).date())
    }


def continued_messages(messages: list[ModelMessage], restart: bool = False) -> list[ModelMessage]:
    """The earlier messages as a run continues them.

    The messages from the context start on were produced with the context the library still sends,
    so they stay as they are. Earlier ones, or all of them on a restart, lose their snapshots, so
    the library continues from the latest or takes a new one, and their reasoning, which a provider
    may reject after the start of the request has changed."""
    latest = max((i for i, m in enumerate(messages) if has_snapshot(m)), default=len(messages))
    start = len(messages) if restart else latest
    return [_before_context_start(m) for m in messages[:start]] + messages[start:]


def _before_context_start(message: ModelMessage) -> ModelMessage:
    if isinstance(message, ModelRequest):
        parts = [p for p in message.parts if not isinstance(p, InstructionBaselinePart)]
        return replace(message, parts=parts)
    # OpenAI rejects an output item that names its stored ID without the reasoning item before it.
    # Without the ID the same text or call is sent as plain input. Tool call IDs are separate.
    return replace(
        message,
        parts=[
            replace(p, id=None) if isinstance(p, TextPart | ToolCallPart) else p
            for p in message.parts
            if not isinstance(p, ThinkingPart)
        ],
    )
