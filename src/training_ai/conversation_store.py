"""SQLite commands and queries for the application's single conversation owner."""

from __future__ import annotations

import fcntl
import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict, cast
from uuid import uuid4

from pydantic_ai.messages import (
    InstructionBaselinePart,
    InstructionDeltaPart,
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    UserPromptPart,
)

from training_ai import attachments
from training_ai.database_migrations import migrate

RunStatus = Literal["running", "completed", "failed", "interrupted"]

# Where the library records the context of a request: a full snapshot, or the changed blocks.
CONTEXT_PART_KINDS = (InstructionBaselinePart.part_kind, InstructionDeltaPart.part_kind)


def _compare_casefolded(left: str, right: str) -> int:
    left, right = left.casefold(), right.casefold()
    return (left > right) - (left < right)


# The columns of `Thread`; the others are internal to running a turn.
THREAD_COLUMNS = "id, title, created_at, updated_at"


class Thread(TypedDict):
    id: str
    title: str
    created_at: str
    updated_at: str


class Run(TypedDict):
    id: str
    thread_id: str
    status: RunStatus
    user_sequence: int
    created_at: str
    updated_at: str
    model: str  # The chat model id the run used.


class StoredMessage(TypedDict):
    sequence: int
    payload: dict[str, Any]  # One PydanticAI message in its JSON form.
    attachments: NotRequired[list[attachments.Attachment]]  # Only on user messages with files.


class ThreadDetail(Thread):
    messages: list[StoredMessage]
    run: Run | None


class MissingThread(Exception):
    pass


class RunConflict(Exception):
    pass


def now() -> str:
    return datetime.now(UTC).isoformat()


class ConversationStore:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser().resolve()

    @contextmanager
    def exclusive_session(self):
        """Hold one server's ownership across startup recovery and response generation."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with Path(str(self.path) + ".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError(
                    "Conversation database is in use; run one server worker."
                ) from exc
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    @contextmanager
    def connection(self):
        connection = sqlite3.connect(self.path, timeout=10)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            # SQLite's NOCASE and LIKE fold only ASCII; plan names and text are often Finnish.
            connection.create_collation("casefold", _compare_casefolded)
            connection.create_function("casefold", 1, str.casefold, deterministic=True)
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode = WAL")
            migrate(db)

    def interrupt_runs(self):
        with self.connection() as db:
            db.execute(
                "UPDATE runs SET status = 'interrupted', updated_at = ? WHERE status = 'running'",
                (now(),),
            )

    def list_threads(self) -> list[Thread]:
        with self.connection() as db:
            return [
                cast(Thread, dict(row))
                for row in db.execute(
                    f"SELECT {THREAD_COLUMNS} FROM threads ORDER BY updated_at DESC, id"
                )
            ]

    def create_thread(self) -> Thread:
        timestamp = now()
        thread: Thread = {
            "id": str(uuid4()),
            "title": "New conversation",
            "created_at": timestamp,
            "updated_at": timestamp,
        }
        with self.connection() as db:
            db.execute(
                "INSERT INTO threads (id, title, created_at, updated_at) "
                "VALUES (:id, :title, :created_at, :updated_at)",
                thread,
            )
        return thread

    def _require_thread(self, db, thread_id) -> Thread:
        row = db.execute(
            f"SELECT {THREAD_COLUMNS} FROM threads WHERE id = ?", (thread_id,)
        ).fetchone()
        if row is None:
            raise MissingThread
        return cast(Thread, dict(row))

    def get_thread(self, thread_id) -> ThreadDetail:
        with self.connection() as db:
            db.execute("BEGIN")
            thread = self._require_thread(db, thread_id)
            messages: list[StoredMessage] = [
                {"sequence": row["sequence"], "payload": json.loads(row["payload"])}
                for row in db.execute(
                    "SELECT * FROM messages WHERE thread_id = ? ORDER BY sequence", (thread_id,)
                )
            ]
            run = db.execute(
                "SELECT * FROM runs WHERE thread_id = ? ORDER BY rowid DESC LIMIT 1",
                (thread_id,),
            ).fetchone()
            return ThreadDetail(
                **thread, messages=messages, run=cast(Run, dict(run)) if run else None
            )

    def message_attachments(self, thread_id) -> dict[int, list[attachments.Attachment]]:
        with self.connection() as db:
            return attachments.for_thread(db, thread_id)

    def history_start(self, thread_id) -> int | None:
        """The first message still sent to the model, or `None` while the whole thread is."""
        with self.connection() as db:
            row = db.execute(
                "SELECT history_start_sequence FROM threads WHERE id = ?", (thread_id,)
            ).fetchone()
            return row[0] if row else None

    def rename_thread(self, thread_id, title):
        with self.connection() as db:
            self._require_thread(db, thread_id)
            db.execute(
                "UPDATE threads SET title = ?, updated_at = ? WHERE id = ?",
                (title, now(), thread_id),
            )

    def delete_thread(self, thread_id):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_thread(db, thread_id)
            if db.execute(
                "SELECT 1 FROM runs WHERE thread_id = ? AND status = 'running'", (thread_id,)
            ).fetchone():
                raise RunConflict("Wait for the response to finish before deleting this thread.")
            db.execute("DELETE FROM threads WHERE id = ?", (thread_id,))

    def latest_run_model(self, thread_id) -> str | None:
        """The model of the thread's latest run, or `None` before its first run."""
        with self.connection() as db:
            self._require_thread(db, thread_id)
            row = db.execute(
                "SELECT model FROM runs WHERE thread_id = ? ORDER BY rowid DESC LIMIT 1",
                (thread_id,),
            ).fetchone()
            return row["model"] if row else None

    def start_run(self, thread_id, text=None, attachment_ids=(), *, model: str) -> Run:
        """Commit the prompt, its attachment links and a running run; `None` text retries."""
        timestamp = now()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_thread(db, thread_id)
            last = db.execute(
                "SELECT * FROM runs WHERE thread_id = ? ORDER BY rowid DESC LIMIT 1",
                (thread_id,),
            ).fetchone()
            if last and last["status"] == "running":
                raise RunConflict("A response is already running in this thread.")
            if text is None:
                if not last or last["status"] not in ("failed", "interrupted"):
                    raise RunConflict("There is no interrupted or failed response to retry.")
                sequence = last["user_sequence"]
            else:
                sequence = db.execute(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 FROM messages WHERE thread_id = ?",
                    (thread_id,),
                ).fetchone()[0]
                payload = ModelMessagesTypeAdapter.dump_json(
                    [ModelRequest(parts=[UserPromptPart(text)])]
                ).decode()
                db.execute(
                    "INSERT INTO messages (thread_id, sequence, payload) VALUES (?, ?, ?)",
                    (thread_id, sequence, json.dumps(json.loads(payload)[0])),
                )
                names = attachments.link(db, thread_id, sequence, attachment_ids)
                if sequence == 1:
                    title = " ".join(text.split())[:80] or " ".join(names[0].split())[:80]
                    db.execute("UPDATE threads SET title = ? WHERE id = ?", (title, thread_id))
            run: Run = {
                "id": str(uuid4()),
                "thread_id": thread_id,
                "status": "running",
                "user_sequence": sequence,
                "created_at": timestamp,
                "updated_at": timestamp,
                "model": model,
            }
            db.execute(
                "INSERT INTO runs "
                "(id, thread_id, status, user_sequence, created_at, updated_at, model) "
                "VALUES (:id, :thread_id, :status, :user_sequence, "
                ":created_at, :updated_at, :model)",
                run,
            )
            db.execute("UPDATE threads SET updated_at = ? WHERE id = ?", (timestamp, thread_id))
        return run

    def history(self, thread_id):
        thread = self.get_thread(thread_id)
        return ModelMessagesTypeAdapter.validate_python([m["payload"] for m in thread["messages"]])

    def finish_run(
        self,
        run_id,
        status: RunStatus,
        messages=(),
        prompt_as_sent: ModelMessage | None = None,
        history_start: int | None = None,
        fingerprint: str | None = None,
    ):
        """End a run, saving the messages it added, the context sent with its user message and
        where the history it was given started, when that is not the first message.

        `fingerprint` describes the fixed instructions and tools of a run that took a new context
        snapshot; without one the thread keeps what it has."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            run = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if not run or run["status"] != "running":
                return
            sequence = db.execute(
                "SELECT COALESCE(MAX(sequence), 0) FROM messages WHERE thread_id = ?",
                (run["thread_id"],),
            ).fetchone()[0]
            if prompt_as_sent is not None:
                self._save_sent_context(db, run, prompt_as_sent)
            payloads = json.loads(ModelMessagesTypeAdapter.dump_json(list(messages)))
            for offset, payload in enumerate(payloads, 1):
                db.execute(
                    "INSERT INTO messages (thread_id, sequence, payload) VALUES (?, ?, ?)",
                    (run["thread_id"], sequence + offset, json.dumps(payload)),
                )
            timestamp = now()
            db.execute(
                "UPDATE runs SET status = ?, updated_at = ? WHERE id = ?",
                (status, timestamp, run_id),
            )
            db.execute(
                "UPDATE threads SET updated_at = ?, "
                "history_start_sequence = COALESCE(?, history_start_sequence), "
                "context_fingerprint = COALESCE(?, context_fingerprint) WHERE id = ?",
                (timestamp, history_start, fingerprint, run["thread_id"]),
            )

    def _save_sent_context(self, db, run, prompt_as_sent: ModelMessage):
        """Add what the library recorded on the run's user message to its saved row.

        The user's own parts stay as saved: memory evidence refers to them by position, and the
        sent ones can hold attachment bytes."""
        key = (run["thread_id"], run["user_sequence"])
        row = db.execute(
            "SELECT payload FROM messages WHERE thread_id = ? AND sequence = ?", key
        ).fetchone()
        saved = json.loads(row["payload"])
        [sent] = json.loads(ModelMessagesTypeAdapter.dump_json([prompt_as_sent]))
        recorded = [p for p in sent["parts"] if p["part_kind"] in CONTEXT_PART_KINDS]
        payload = sent | {"parts": [*saved["parts"], *recorded]}
        db.execute(
            "UPDATE messages SET payload = ? WHERE thread_id = ? AND sequence = ?",
            (json.dumps(payload), *key),
        )
