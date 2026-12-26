import json
import sqlite3
from pathlib import Path

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest, UserPromptPart
from pydantic_ai.models.test import TestModel
from schema_checks import named_checks
from starlette.testclient import TestClient

from training_ai.conversation_api import create_conversation_app
from training_ai.conversation_store import THREAD_COLUMNS, ConversationStore
from training_ai.database_migrations import (
    MIGRATIONS,
    Migration,
    _conversation_naming,
    migrate,
    thread_context_state,
)


@pytest.fixture
def legacy_store(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript(Path(__file__).with_name("fixtures").joinpath("schema-v1.sql").read_text())
    store = ConversationStore(path)
    thread = store.create_thread()
    # A version-1 prompt and run, written as the app did before runs recorded their model.
    payload = ModelMessagesTypeAdapter.dump_json(
        [ModelRequest(parts=[UserPromptPart("Existing conversation")])]
    ).decode()
    with store.connection() as db:
        db.execute(
            "UPDATE threads SET title = 'Existing conversation' WHERE id = ?", (thread["id"],)
        )
        db.execute(
            "INSERT INTO messages (thread_id, sequence, payload) VALUES (?, 1, ?)",
            (thread["id"], json.dumps(json.loads(payload)[0])),
        )
        db.execute(
            "INSERT INTO runs (id, thread_id, status, user_sequence, created_at, updated_at) "
            "VALUES ('legacy-run', ?, 'failed', 1, 'created', 'updated')",
            (thread["id"],),
        )
    return store, thread["id"]


def test_fresh_database_and_repeated_initialization(tmp_path):
    store = ConversationStore(tmp_path / "nested" / "chat.sqlite3")
    store.initialize()
    thread = store.create_thread()
    store.start_run(thread["id"], "Keep this message", model="test")
    before = store.get_thread(thread["id"])
    store.initialize()
    assert store.get_thread(thread["id"]) == before
    with store.connection() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_legacy_database_opens_through_api_without_losing_data(legacy_store):
    store, thread_id = legacy_store
    before = store.get_thread(thread_id)
    with TestClient(create_conversation_app(Agent(TestModel()), store.path)) as client:
        assert client.get(f"/api/threads/{thread_id}").json() == {
            **before,
            "run": {**before["run"], "model": "openai:gpt-6.1-sol"},
            "model": "default",
        }
    with store.connection() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)


def test_pending_migrations_run_in_order_once_and_keep_store_writable(legacy_store):
    store, thread_id = legacy_store
    before = store.get_thread(thread_id)

    def add_archiving(db):
        db.execute("ALTER TABLE threads ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
        db.execute("ALTER TABLE messages ADD COLUMN format_version INTEGER NOT NULL DEFAULT 1")
        db.execute("ALTER TABLE runs ADD COLUMN error TEXT")

    def archive_existing_threads(db):
        db.execute("UPDATE threads SET archived = 1")

    migrations = (*MIGRATIONS, add_archiving, archive_existing_threads)
    with store.connection() as db:
        migrate(db, migrations)
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) + 2
    after = store.get_thread(thread_id)
    assert after["title"] == before["title"]
    assert after["messages"] == before["messages"]
    assert after["run"]["id"] == before["run"]["id"]
    with store.connection() as db:
        assert db.execute("SELECT archived FROM threads").fetchall()[0][0] == 1
    new_thread = store.create_thread()
    run = store.start_run(new_thread["id"], "New message after upgrade", model="test")
    store.finish_run(run["id"], "completed")
    with store.connection() as db:
        migrate(db, migrations)
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) + 2
        assert (
            db.execute("SELECT archived FROM threads WHERE id = ?", (new_thread["id"],)).fetchone()[
                0
            ]
            == 0
        )
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_thread_context_state_is_empty_after_an_upgrade_and_checked(legacy_store):
    store, thread_id = legacy_store
    version = MIGRATIONS.index(thread_context_state)
    with store.connection() as db:
        migrate(db, MIGRATIONS[:version])
    before = store.get_thread(thread_id)
    with store.connection() as db:
        migrate(db)
    # Existing threads keep their data, start at the first message and have no fingerprint.
    assert store.get_thread(thread_id) == before
    columns = "history_start_sequence, context_fingerprint"
    with store.connection() as db:
        assert named_checks(db, "threads") == {
            "ck_threads_history_start_sequence",
            "ck_threads_context_fingerprint",
        }
        assert tuple(db.execute(f"SELECT {columns} FROM threads").fetchone()) == (None, None)
        db.execute(f"UPDATE threads SET ({columns}) = (1, ?)", ("a" * 64,))
    for column, value in (("history_start_sequence", 0), ("context_fingerprint", "a" * 63)):
        with pytest.raises(sqlite3.IntegrityError, match=f"ck_threads_{column}"):
            with store.connection() as db:
                db.execute(f"UPDATE threads SET {column} = ?", (value,))
    # Both are internal to running a turn, so the API's thread objects leave them out.
    assert store.get_thread(thread_id) == before
    assert [set(thread) for thread in store.list_threads()] == [set(THREAD_COLUMNS.split(", "))]


def test_failed_migration_rolls_back_schema_data_and_version(legacy_store):
    store, thread_id = legacy_store
    before = store.get_thread(thread_id)

    def failing_upgrade(db):
        db.execute("ALTER TABLE threads ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
        db.execute("UPDATE threads SET title = 'Should roll back'")
        db.execute("INSERT INTO missing_table VALUES (1)")

    with store.connection() as db:
        with pytest.raises(sqlite3.OperationalError, match="missing_table"):
            migrate(db, (*MIGRATIONS, failing_upgrade))
        assert not db.in_transaction
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert "archived" not in {row[1] for row in db.execute("PRAGMA table_info(threads)")}
    # The real migrations committed (the legacy run gains its model); only the failing one rolled back.
    assert store.get_thread(thread_id) == {
        **before,
        "run": {**before["run"], "model": "openai:gpt-6.1-sol"},
    }

    def successful_upgrade(db):
        db.execute("ALTER TABLE threads ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")

    with store.connection() as db:
        migrate(db, (*MIGRATIONS, successful_upgrade))
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) + 1


def test_newer_database_prevents_application_startup(legacy_store):
    store, thread_id = legacy_store
    before = store.get_thread(thread_id)
    with store.connection() as db:
        db.execute("PRAGMA user_version = 99")
    with pytest.raises(RuntimeError, match="Unsupported database schema version 99"):
        with TestClient(create_conversation_app(Agent(TestModel()), store.path)):
            pass
    assert store.get_thread(thread_id) == before
    with store.connection() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 99


def test_unversioned_nonempty_database_is_rejected(tmp_path):
    with sqlite3.connect(tmp_path / "unknown.sqlite3") as db:
        db.execute("CREATE TABLE existing (id INTEGER)")
        with pytest.raises(RuntimeError, match="nonempty database without a schema version"):
            migrate(db)
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
        assert db.execute("SELECT * FROM existing").fetchall() == []


def test_migrations_do_not_commit_caller_transaction(legacy_store):
    store, thread_id = legacy_store
    with store.connection() as db:
        db.execute("UPDATE threads SET title = 'Uncommitted' WHERE id = ?", (thread_id,))
        with pytest.raises(RuntimeError, match="without an active transaction"):
            migrate(db)
        assert db.in_transaction
        db.rollback()
    assert store.get_thread(thread_id)["title"] == "Existing conversation"


def test_named_schema_migration_preserves_rows_rowids_and_payload_bytes(tmp_path):
    path = tmp_path / "preserve.sqlite3"
    payload = '{  "kind": "request",\n  "parts": [ {"tool": "雪"} ] }  '
    with sqlite3.connect(path) as db:
        db.executescript(Path(__file__).with_name("fixtures").joinpath("schema-v1.sql").read_text())
        db.execute(
            "INSERT INTO threads(rowid, id, title, created_at, updated_at) "
            "VALUES (9, 't1', '雪\nline', 'same', 'same')"
        )
        db.execute(
            "INSERT INTO threads(rowid, id, title, created_at, updated_at) "
            "VALUES (31, 't2', 'second', 'same', 'same')"
        )
        db.execute(
            "INSERT INTO messages(rowid, thread_id, sequence, payload) VALUES (17, 't1', 4, ?)",
            (payload,),
        )
        for rowid, run_id, state in (
            (6, "r1", "failed"),
            (25, "r2", "interrupted"),
            (40, "r3", "completed"),
            (78, "r4", "running"),
        ):
            db.execute(
                "INSERT INTO runs(rowid, id, thread_id, status, user_sequence, created_at, updated_at) "
                "VALUES (?, ?, 't1', ?, 4, 'same', 'same')",
                (rowid, run_id, state),
            )

    with sqlite3.connect(path) as db:
        migrate(db)
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert db.execute(f"SELECT rowid, {THREAD_COLUMNS} FROM threads ORDER BY 1").fetchall() == [
            (9, "t1", "雪\nline", "same", "same"),
            (31, "t2", "second", "same", "same"),
        ]
        saved = db.execute("SELECT rowid, payload FROM messages").fetchone()
        assert saved == (17, payload)
        assert db.execute("SELECT rowid, id, status FROM runs ORDER BY rowid").fetchall() == [
            (6, "r1", "failed"),
            (25, "r2", "interrupted"),
            (40, "r3", "completed"),
            (78, "r4", "running"),
        ]
        table_sql = "\n".join(
            row[0]
            for row in db.execute(
                "SELECT sql FROM sqlite_schema WHERE type = 'table' AND name IN "
                "('threads', 'messages', 'runs') ORDER BY name"
            )
        )
        for name in (
            "pk_threads",
            "nn_threads_title",
            "nn_threads_created_at",
            "nn_threads_updated_at",
            "pk_messages",
            "fk_messages_thread",
            "nn_messages_thread_id",
            "nn_messages_sequence",
            "nn_messages_payload",
            "pk_runs",
            "fk_runs_thread",
            "ck_runs_status",
            "nn_runs_thread_id",
            "nn_runs_status",
        ):
            assert name in table_sql
        indexes = {row[1] for row in db.execute("PRAGMA index_list(runs)")}
        assert {"one_active_run", "runs_by_thread"} <= indexes
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        migrate(db)
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)


@pytest.mark.parametrize("initial_fk", [0, 1])
def test_rebuild_restores_foreign_key_setting_and_preserves_external_children(tmp_path, initial_fk):
    path = tmp_path / f"fk-{initial_fk}.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript(Path(__file__).with_name("fixtures").joinpath("schema-v1.sql").read_text())
        db.execute("INSERT INTO threads VALUES ('t', 'title', 'created', 'updated')")
        db.execute(
            "CREATE TABLE audit_thread (thread_id TEXT REFERENCES threads(id) ON DELETE CASCADE)"
        )
        db.execute("INSERT INTO audit_thread VALUES ('t')")
        db.commit()
        db.execute(f"PRAGMA foreign_keys = {initial_fk}")
        migrate(db)
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == initial_fk
        assert db.execute("SELECT thread_id FROM audit_thread").fetchall() == [("t",)]
        if initial_fk:
            db.execute("DELETE FROM threads WHERE id = 't'")
            assert db.execute("SELECT * FROM audit_thread").fetchall() == []


def test_rebuild_failure_rolls_back_and_restores_foreign_keys(tmp_path):
    path = tmp_path / "failure.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript(Path(__file__).with_name("fixtures").joinpath("schema-v1.sql").read_text())
        db.execute("INSERT INTO threads VALUES ('t', 'title', 'created', 'updated')")
        db.commit()
        db.execute("PRAGMA foreign_keys = ON")

        def fail_after_rebuild(connection):
            _conversation_naming(connection)
            raise RuntimeError("injected migration failure")

        with pytest.raises(RuntimeError, match="injected migration failure"):
            migrate(db, (MIGRATIONS[0], Migration(fail_after_rebuild, suspend_foreign_keys=True)))
        assert not db.in_transaction
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert db.execute("SELECT id FROM threads").fetchall() == [("t",)]
        assert not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name IN ('threads_named', 'messages_named', 'runs_named')"
        ).fetchone()


def test_precommit_foreign_key_check_rejects_invalid_reference(tmp_path):
    path = tmp_path / "invalid-fk.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript(Path(__file__).with_name("fixtures").joinpath("schema-v1.sql").read_text())
        db.execute("PRAGMA foreign_keys = ON")

        def create_invalid_child(connection):
            connection.execute("CREATE TABLE child (thread_id TEXT REFERENCES threads(id))")
            connection.execute("INSERT INTO child VALUES ('missing')")

        with pytest.raises(RuntimeError, match="Foreign-key validation failed"):
            migrate(db, (MIGRATIONS[0], Migration(create_invalid_child, True)))
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'child'").fetchone()
