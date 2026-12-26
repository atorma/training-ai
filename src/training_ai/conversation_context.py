"""Once-per-turn context for a conversation: memory, retry receipts and bounded history."""

import json
import sqlite3
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic_ai.messages import (
    InstructionBaselinePart,
    ModelMessage,
    ModelMessagesTypeAdapter,
)

from training_ai import attachments
from training_ai.attachments import Attachment
from training_ai.context_start import (
    closed_since,
    context_time,
    continued_messages,
    has_snapshot,
)
from training_ai.memory_context import (
    Pool,
    Selection,
    compact,
    enforce_budget,
    open_snapshot,
    select_observations,
    select_required,
)
from training_ai.memory_models import MemoryEntry, MemoryLimits, MemorySource
from training_ai.memory_store import MemoryStore
from training_ai.plan_commands import receipts_in
from training_ai.plan_models import PlanReceipt

Payload = dict[str, Any]
Turn = list[tuple[int, Payload]]


@dataclass
class HistoryPool(Pool):
    """Selected original turns plus the current records or notices they reference."""

    messages: list[Payload] = field(default_factory=list)

    def payload(self) -> dict[str, list]:
        return {
            "messages": self.messages,
            "entries": self.entries,
            "withdrawals": self.withdrawals,
        }


def required_payload(required: Pool, receipts: list[Payload], targets: Pool) -> dict[str, list]:
    """The projection counted against the required budget."""
    return {
        "entries": required.entries + targets.entries,
        "receipts": receipts,
        "withdrawals": targets.withdrawals,
    }


@dataclass(frozen=True)
class PreparedTurn:
    """Everything one run needs. An entry is in at most one of the pools."""

    messages: list[ModelMessage]
    required: Pool
    # Memory operations a failed attempt at this message committed, and the entries they concern
    # unless those are required anyway.
    receipts: list[Payload]
    receipt_targets: Pool
    earlier_observations: Pool
    todays_observations: Pool
    history: HistoryPool
    # The user message the history starts at, saved when the run completes; `None` for the first.
    history_start: int | None = None
    # The current message's attachments; the caller loads their bytes into the last message.
    attachments: list[Attachment] = field(default_factory=list)
    # Plan writes this message already committed, so a retried run refers to them.
    plan_receipts: list[PlanReceipt] = field(default_factory=list)

    def required_payload(self) -> dict[str, list]:
        return required_payload(self.required, self.receipts, self.receipt_targets)


def _memory_id(value: Any) -> bool:
    """Memory IDs are canonical uuid4 strings; training-data identifiers differ in shape."""
    if not isinstance(value, str):
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _tool_objects(payload: Payload, *part_kinds: str) -> Iterator[Payload]:
    """Every JSON object, at any depth, in the message's tool parts of the given kinds."""

    def visit(value: Any) -> Iterator[Payload]:
        if isinstance(value, dict):
            yield value
            for child in value.values():
                yield from visit(child)
        elif isinstance(value, list):
            for child in value:
                yield from visit(child)

    for part in payload["parts"]:
        if part["part_kind"] not in part_kinds:
            continue
        value = part.get("args") if part["part_kind"] == "tool-call" else part.get("content")
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                continue
        yield from visit(value)


def _structured_ids(payload: Payload) -> set[str]:
    """Memory IDs under known keys in any tool exchange, whatever tool produced them."""
    return {
        found[key]
        for found in _tool_objects(payload, "tool-call", "tool-return", "retry-prompt")
        for key in ("id", "entry_id", "target_entry_id")
        if _memory_id(found.get(key))
    }


def _shown_revisions(turn: Turn) -> set[tuple[str, int]]:
    """(entry ID, revision) of every memory entry the turn's tool results contain in full."""
    return {
        (found["id"], found["revision"])
        for _, payload in turn
        for found in _tool_objects(payload, "tool-return")
        if _memory_id(found.get("id")) and isinstance(found.get("revision"), int)
    }


def _complete(payloads: list[Payload]) -> bool:
    if not payloads or payloads[-1]["kind"] != "response":
        return False
    pending: set[str] = set()
    for payload in payloads:
        for part in payload["parts"]:
            if part["part_kind"] == "tool-call":
                call_id = part["tool_call_id"]
                if call_id in pending:
                    return False
                pending.add(call_id)
            elif part["part_kind"] in ("tool-return", "retry-prompt") and part.get("tool_call_id"):
                if part["tool_call_id"] not in pending:
                    return False
                pending.remove(part["tool_call_id"])
    return not pending


def select_receipts(selection: Selection, source: MemorySource) -> tuple[list[Payload], Pool]:
    """This message's retry receipts and the entries they concern."""
    receipts: list[Payload] = []
    targets = Pool()
    snapshot = selection.snapshot
    for receipt in snapshot.store._receipts(snapshot.db, source.thread_id, source.sequence):
        receipts.append({k: v for k, v in receipt.items() if k not in ("entry", "reused")})
        selection.add(targets, receipt["entry_id"])
    return receipts, targets


def _select_required_context(
    selection: Selection, source: MemorySource, limits: MemoryLimits
) -> tuple[Pool, list[Payload], Pool]:
    """Required memory and this message's receipts, which must fit their budget together."""
    required = select_required(selection)
    receipts, targets = select_receipts(selection, source)
    enforce_budget(
        required_payload(required, receipts, targets),
        limits.required_budget,
        "Required memory or retry context",
    )
    return required, receipts, targets


def check_required_context(
    store: MemoryStore, source: MemorySource, today: date, limits: MemoryLimits
) -> None:
    """Raise `MemoryContextLimit` when the run cannot be prepared, before it needs anything else."""
    with open_snapshot(store, today) as snapshot:
        _select_required_context(Selection(snapshot), source, limits)


def load_turns(
    db: sqlite3.Connection, source: MemorySource
) -> tuple[list[Turn], Payload, dict[int, list[Attachment]]]:
    """Completed earlier turns as (sequence, payload) lists, the current message payload and the
    thread's attachments by message. Earlier attachments become placeholder text, never content."""
    rows = db.execute(
        "SELECT sequence, payload FROM messages WHERE thread_id=? AND sequence<=? ORDER BY sequence",
        (source.thread_id, source.sequence),
    ).fetchall()
    files = attachments.for_thread(db, source.thread_id)
    turns: list[Turn] = []
    current: Payload | None = None
    for row in rows:
        payload = json.loads(row["payload"])
        if row["sequence"] == source.sequence:
            current = payload
            break
        payload = attachments.with_placeholders(payload, files.get(row["sequence"], []))
        if any(p["part_kind"] == "user-prompt" for p in payload["parts"]):
            turns.append([])
        if turns:
            turns[-1].append((row["sequence"], payload))
    if current is None:
        raise ValueError("The current source message no longer exists.")
    completed_sources = {
        r[0]
        for r in db.execute(
            "SELECT DISTINCT user_sequence FROM runs WHERE thread_id=? AND status='completed'",
            (source.thread_id,),
        )
    }
    completed = [
        turn
        for turn in turns
        if turn[0][0] in completed_sources and _complete([p for _, p in turn])
    ]
    return completed, current, files


def turn_refs(db: sqlite3.Connection, thread_id: str, turn: Turn) -> set[str]:
    """Entry IDs in memory tool calls/results, plus revisions and receipts sourced in the turn."""
    refs: set[str] = set()
    for sequence, payload in turn:
        refs.update(_structured_ids(payload))
        refs.update(
            r[0]
            for r in db.execute(
                "SELECT entry_id FROM memory_revisions WHERE source_thread_id=? AND source_sequence=? "
                "UNION SELECT target_entry_id FROM memory_operations WHERE thread_id=? AND sequence=?",
                (thread_id, sequence, thread_id, sequence),
            )
        )
    return refs


def _history_projection(models: list[ModelMessage]) -> list[Payload]:
    """JSON projection used for costing, without what is not sent as messages: the copies of the
    instructions and the snapshots that record them."""
    projection = ModelMessagesTypeAdapter.dump_python(models, mode="json")
    for message in projection:
        if message["kind"] == "request":
            message.pop("instructions", None)
            message["parts"] = [
                p for p in message["parts"] if p["part_kind"] != InstructionBaselinePart.part_kind
            ]
    return projection


def _recorded_in_thread(db: sqlite3.Connection, thread_id: str) -> dict[str, int]:
    """Entries whose current revision was recorded in the thread, with that revision."""
    return {
        row["entry_id"]: row["revision"]
        for row in db.execute(
            "SELECT entry_id, revision FROM current_memory WHERE source_thread_id=?",
            (thread_id,),
        )
    }


@dataclass(frozen=True)
class ReplayedTurn:
    """One earlier turn and what selection needs to know about it."""

    sequence: int  # Of its user message.
    has_snapshot: bool
    has_attachments: bool
    models: list[ModelMessage]
    projection: list[Payload]
    refs: set[str]
    shown: set[tuple[str, int]]


@dataclass(frozen=True)
class ThreadContext:
    """What a run gets from its thread; the messages are as the run continues them."""

    todays_observations: Pool
    history: HistoryPool
    messages: list[ModelMessage]
    history_start: int | None


def _history_start(db: sqlite3.Connection, thread_id: str) -> int | None:
    return db.execute(
        "SELECT history_start_sequence FROM threads WHERE id=?", (thread_id,)
    ).fetchone()[0]


def select_thread_context(
    selection: Selection,
    source: MemorySource,
    turns: list[Turn],
    attached: Collection[int],
    limits: MemoryLimits,
    fingerprint: str | None,
) -> ThreadContext:
    """The turns from the thread's history start with the entries they reference, and today's
    observations.

    The start stays put while the history fits its budget, so that each request extends the
    previous one. When it does not fit, the start moves to the earliest turn from which the
    history fits half the budget, or to the current message when even the newest turn does not.
    Moving it restarts the thread's context, as do the conditions of `context_time`.

    The pools depend on which turns are replayed: an entry recorded in this thread is left out when
    a tool result in one of them shows its current revision. A failed attempt's tool results are
    not saved, so what it recorded stays in. An entry recorded elsewhere stays in even when a tool
    result shows it: dropping it after a lookup would change its block."""
    snapshot = selection.snapshot
    zone = ZoneInfo(source.timezone)
    recorded = _recorded_in_thread(snapshot.db, source.thread_id)

    def load(turn: Turn) -> ReplayedTurn:
        models = ModelMessagesTypeAdapter.validate_python([p for _, p in turn])
        return ReplayedTurn(
            turn[0][0],
            has_snapshot(models[0]),
            turn[0][0] in attached,
            models,
            _history_projection(models),
            turn_refs(snapshot.db, source.thread_id, turn),
            _shown_revisions(turn),
        )

    def replaying(
        replayed: list[ReplayedTurn], start: int | None, taken: str | None = None
    ) -> ThreadContext:
        """The context for these turns, continued from when it was taken or restarted."""
        shown = {revision for turn in replayed for revision in turn.shown}
        trial = selection.fork()
        trial.supplied.update(e for e, revision in recorded.items() if (e, revision) in shown)
        observations = select_observations(
            trial,
            limits.observation_days,
            limits.observation_budget,
            lambda entry: not _recorded_before(entry, snapshot.today, zone),
        )
        history = HistoryPool(messages=[m for turn in replayed for m in turn.projection])
        # Ordered by ID, so an entry that another turn mentions again leaves the block unchanged.
        refs = {ref for turn in replayed for ref in turn.refs}
        if taken is not None:
            refs |= closed_since(snapshot.db, taken, zone)
        for entry_id in sorted(refs):
            trial.add(history, entry_id)
        messages = [m for turn in replayed for m in turn.models]
        return ThreadContext(
            observations, history, continued_messages(messages, restart=taken is None), start
        )

    def cost(context: ThreadContext) -> int:
        return len(compact(context.history.payload()))

    start = _history_start(snapshot.db, source.thread_id)
    replayed = [load(turn) for turn in turns if start is None or turn[0][0] >= start]
    taken = context_time(
        snapshot.db,
        source.thread_id,
        [turn.sequence for turn in replayed if turn.has_snapshot],
        [turn.sequence for turn in replayed if turn.has_attachments],
        fingerprint,
    )
    context = replaying(replayed, start, taken)
    if not replayed or cost(context) <= limits.history_budget:
        return context
    context = replaying([], source.sequence)
    for i in reversed(range(len(replayed))):
        candidate = replaying(replayed[i:], replayed[i].sequence)
        if cost(candidate) > limits.history_budget // 2:
            break
        context = candidate
    return context


def _recorded_before(entry: MemoryEntry, today: date, zone: ZoneInfo) -> bool:
    """Whether the entry's current revision was recorded before today, in the user's timezone."""
    return datetime.fromisoformat(entry["updated_at"]).astimezone(zone).date() < today


def prepare_turn(
    store: MemoryStore,
    source: MemorySource,
    today: date,
    limits: MemoryLimits | None = None,
    fingerprint: str | None = None,
) -> PreparedTurn:
    """Read identities, receipts, current revisions and original messages atomically.

    `fingerprint` describes the run's fixed instructions and tools; the thread's context restarts
    when they are not the ones it was taken with."""
    limits = limits or MemoryLimits()
    zone = ZoneInfo(source.timezone)
    with open_snapshot(store, today) as snapshot:
        selection = Selection(snapshot)
        required, receipts, targets = _select_required_context(selection, source, limits)
        earlier = select_observations(
            selection,
            limits.observation_days,
            limits.observation_budget,
            lambda entry: _recorded_before(entry, today, zone),
        )
        turns, current, files = load_turns(snapshot.db, source)
        thread = select_thread_context(selection, source, turns, files, limits, fingerprint)
        plan_receipts = receipts_in(snapshot.db, source.thread_id, source.sequence)
    return PreparedTurn(
        messages=thread.messages + ModelMessagesTypeAdapter.validate_python([current]),
        required=required,
        receipts=receipts,
        receipt_targets=targets,
        earlier_observations=earlier,
        todays_observations=thread.todays_observations,
        history=thread.history,
        history_start=thread.history_start,
        attachments=files.get(source.sequence, []),
        plan_receipts=plan_receipts,
    )
