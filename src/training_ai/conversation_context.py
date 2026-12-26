"""Once-per-turn context for a conversation: memory, retry receipts and bounded history."""

import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic_ai.messages import (
    InstructionBaselinePart,
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    TextPart,
    ThinkingPart,
    ToolCallPart,
)

from training_ai import attachments
from training_ai.attachments import Attachment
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


def load_turns(
    db: sqlite3.Connection, source: MemorySource
) -> tuple[list[Turn], Payload, list[Attachment]]:
    """Completed earlier turns as (sequence, payload) lists, the current message payload and its
    attachments. Earlier attachments become placeholder text, never content."""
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
    return completed, current, files.get(source.sequence, [])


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


def _has_snapshot(message: ModelMessage) -> bool:
    return any(isinstance(part, InstructionBaselinePart) for part in message.parts)


def from_context_start(messages: list[ModelMessage]) -> list[ModelMessage]:
    """The earlier messages as a run continues them.

    The latest context snapshot marks the context start: the messages from there on were produced
    with the context the library still sends, so they stay as they are. Earlier ones lose their
    snapshots, so the library continues from the latest, and their reasoning, which a provider may
    reject after the start of the request has changed."""
    start = max((i for i, m in enumerate(messages) if _has_snapshot(m)), default=len(messages))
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


def _history_projection(models: list[ModelMessage]) -> list[Payload]:
    """JSON projection used for costing; historical instructions are replaced, not replayed."""
    projection = ModelMessagesTypeAdapter.dump_python(models, mode="json")
    for message in projection:
        if message["kind"] == "request":
            message.pop("instructions", None)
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


def select_thread_context(
    selection: Selection, source: MemorySource, turns: list[Turn], limits: MemoryLimits
) -> tuple[Pool, HistoryPool, list[ModelMessage]]:
    """Today's observations, the replayed turns with the entries they reference, and their messages.

    Turns fill newest first and stop at the first one that does not fit with its references. The
    pools depend on which turns are replayed: an entry recorded in this thread is left out when a
    tool result in one of them shows its current revision. A failed attempt's tool results are not
    saved, so what it recorded stays in. An entry recorded elsewhere stays in even when a tool
    result shows it: dropping it after a lookup would change its block."""
    snapshot = selection.snapshot
    zone = ZoneInfo(source.timezone)
    recorded = _recorded_in_thread(snapshot.db, source.thread_id)

    def pools(
        shown: set[tuple[str, int]], refs: set[str], messages: list[Payload]
    ) -> tuple[Pool, HistoryPool]:
        trial = selection.fork()
        trial.supplied.update(e for e, revision in recorded.items() if (e, revision) in shown)
        observations = select_observations(
            trial,
            limits.observation_days,
            limits.observation_budget,
            lambda entry: not _recorded_before(entry, snapshot.today, zone),
        )
        history = HistoryPool(messages=messages)
        # Ordered by ID, so an entry that another turn mentions again leaves the block unchanged.
        for entry_id in sorted(refs):
            trial.add(history, entry_id)
        return observations, history

    shown: set[tuple[str, int]] = set()
    refs: set[str] = set()
    selected: list[ModelMessage] = []
    observations, history = pools(shown, refs, [])
    for turn in reversed(turns):
        shown = shown | _shown_revisions(turn)
        refs = refs | turn_refs(snapshot.db, source.thread_id, turn)
        models = ModelMessagesTypeAdapter.validate_python([p for _, p in turn])
        candidate = pools(shown, refs, _history_projection(models) + history.messages)
        if len(compact(candidate[1].payload())) > limits.history_budget:
            break
        observations, history = candidate
        selected = models + selected
    return observations, history, selected


def _recorded_before(entry: MemoryEntry, today: date, zone: ZoneInfo) -> bool:
    """Whether the entry's current revision was recorded before today, in the user's timezone."""
    return datetime.fromisoformat(entry["updated_at"]).astimezone(zone).date() < today


def prepare_turn(
    store: MemoryStore, source: MemorySource, today: date, limits: MemoryLimits | None = None
) -> PreparedTurn:
    """Read identities, receipts, current revisions and original messages atomically."""
    limits = limits or MemoryLimits()
    zone = ZoneInfo(source.timezone)
    with open_snapshot(store, today) as snapshot:
        selection = Selection(snapshot)
        required = select_required(selection)
        receipts, targets = select_receipts(selection, source)
        enforce_budget(
            required_payload(required, receipts, targets),
            limits.required_budget,
            "Required memory or retry context",
        )
        earlier = select_observations(
            selection,
            limits.observation_days,
            limits.observation_budget,
            lambda entry: _recorded_before(entry, today, zone),
        )
        turns, current, current_files = load_turns(snapshot.db, source)
        todays, history, selected = select_thread_context(selection, source, turns, limits)
        plan_receipts = receipts_in(snapshot.db, source.thread_id, source.sequence)
    return PreparedTurn(
        messages=from_context_start(selected) + ModelMessagesTypeAdapter.validate_python([current]),
        required=required,
        receipts=receipts,
        receipt_targets=targets,
        earlier_observations=earlier,
        todays_observations=todays,
        history=history,
        attachments=current_files,
        plan_receipts=plan_receipts,
    )
