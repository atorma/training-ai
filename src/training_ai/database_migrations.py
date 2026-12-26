"""Append-only SQLite migrations shared by all application database changes."""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from sqlite3 import Connection


@dataclass(frozen=True)
class Migration:
    """A migration and the connection handling it requires."""

    apply: Callable[[Connection], None]
    suspend_foreign_keys: bool = False


def initial_schema(db: Connection) -> None:
    db.execute("""
               CREATE TABLE threads
               (
                   id         TEXT PRIMARY KEY,
                   title      TEXT NOT NULL,
                   created_at TEXT NOT NULL,
                   updated_at TEXT NOT NULL
               )
               """)
    db.execute("""
               CREATE TABLE messages
               (
                   thread_id TEXT    NOT NULL REFERENCES threads (id) ON DELETE CASCADE,
                   sequence  INTEGER NOT NULL,
                   payload   TEXT    NOT NULL,
                   PRIMARY KEY (thread_id, sequence)
               )
               """)
    db.execute("""
               CREATE TABLE runs
               (
                   id            TEXT PRIMARY KEY,
                   thread_id     TEXT    NOT NULL REFERENCES threads (id) ON DELETE CASCADE,
                   status        TEXT    NOT NULL CHECK (
                       status IN ('running', 'completed', 'failed', 'interrupted')
                       ),
                   user_sequence INTEGER NOT NULL,
                   created_at    TEXT    NOT NULL,
                   updated_at    TEXT    NOT NULL
               )
               """)
    db.execute("""
               CREATE UNIQUE INDEX one_active_run
                   ON runs (thread_id) WHERE status = 'running'
               """)


def _table_columns(db: Connection, table: str) -> tuple[str, ...]:
    return tuple(row[1] for row in db.execute(f"PRAGMA table_info({table})"))


def _table_shape(db: Connection, table: str) -> tuple[tuple[object, ...], ...]:
    return tuple(tuple(row) for row in db.execute(f"PRAGMA table_info({table})"))


def _conversation_naming(db: Connection) -> None:
    expected = {
        "threads": ("id", "title", "created_at", "updated_at"),
        "messages": ("thread_id", "sequence", "payload"),
        "runs": ("id", "thread_id", "status", "user_sequence", "created_at", "updated_at"),
    }
    for table, columns in expected.items():
        if _table_columns(db, table) != columns:
            raise RuntimeError(f"Unexpected version-1 columns in {table}.")

    expected_shapes = {
        "threads": (
            (0, "id", "TEXT", 0, None, 1),
            (1, "title", "TEXT", 1, None, 0),
            (2, "created_at", "TEXT", 1, None, 0),
            (3, "updated_at", "TEXT", 1, None, 0),
        ),
        "messages": (
            (0, "thread_id", "TEXT", 1, None, 1),
            (1, "sequence", "INTEGER", 1, None, 2),
            (2, "payload", "TEXT", 1, None, 0),
        ),
        "runs": (
            (0, "id", "TEXT", 0, None, 1),
            (1, "thread_id", "TEXT", 1, None, 0),
            (2, "status", "TEXT", 1, None, 0),
            (3, "user_sequence", "INTEGER", 1, None, 0),
            (4, "created_at", "TEXT", 1, None, 0),
            (5, "updated_at", "TEXT", 1, None, 0),
        ),
    }
    for table, shape in expected_shapes.items():
        if _table_shape(db, table) != shape:
            raise RuntimeError(f"Unexpected version-1 column rules in {table}.")

    objects = db.execute("""
                         SELECT type, name, tbl_name, sql
                         FROM sqlite_schema
                         WHERE name NOT LIKE 'sqlite_%'
                         ORDER BY type, name
                         """).fetchall()
    expected_objects = {
        ("table", "threads", "threads"),
        ("table", "messages", "messages"),
        ("table", "runs", "runs"),
        ("index", "one_active_run", "runs"),
    }
    actual_objects = {
        (row[0], row[1], row[2])
        for row in objects
        if row[2] in {"threads", "messages", "runs"}
        or (
            row[0] in {"trigger", "view"}
            and row[3]
            and any(re.search(rf"\b{table}\b", row[3], re.IGNORECASE) for table in expected)
        )
    }
    if actual_objects != expected_objects:
        raise RuntimeError("Unexpected schema objects in version-1 conversation database.")
    if any(
        db.execute(f"SELECT 1 FROM sqlite_schema WHERE name = '{name}'").fetchone()
        for name in ("threads_named", "messages_named", "runs_named")
    ):
        raise RuntimeError("Temporary conversation migration table already exists.")

    # Other tables and unrelated triggers/views, including declared child tables, stay untouched.

    for table, _columns in expected.items():
        if db.execute(
            "SELECT 1 FROM pragma_table_list WHERE name = ? AND strict = 1", (table,)
        ).fetchone():
            raise RuntimeError(f"Unexpected STRICT version-1 table: {table}.")

    db.execute("""
               CREATE TABLE threads_named
               (
                   id         TEXT
                       CONSTRAINT pk_threads PRIMARY KEY,
                   title      TEXT
                       CONSTRAINT nn_threads_title NOT NULL,
                   created_at TEXT
                       CONSTRAINT nn_threads_created_at NOT NULL,
                   updated_at TEXT
                       CONSTRAINT nn_threads_updated_at NOT NULL
               )
               """)
    db.execute("""
               CREATE TABLE messages_named
               (
                   thread_id TEXT
                       CONSTRAINT nn_messages_thread_id NOT NULL,
                   sequence  INTEGER
                       CONSTRAINT nn_messages_sequence NOT NULL,
                   payload   TEXT
                       CONSTRAINT nn_messages_payload NOT NULL,
                   CONSTRAINT pk_messages PRIMARY KEY (thread_id, sequence),
                   CONSTRAINT fk_messages_thread FOREIGN KEY (thread_id)
                       REFERENCES threads (id) ON DELETE CASCADE
               )
               """)
    db.execute("""
               CREATE TABLE runs_named
               (
                   id            TEXT
                       CONSTRAINT pk_runs PRIMARY KEY,
                   thread_id     TEXT
                       CONSTRAINT nn_runs_thread_id NOT NULL,
                   status        TEXT
                       CONSTRAINT nn_runs_status NOT NULL
                       CONSTRAINT ck_runs_status CHECK (
                           status IN ('running', 'completed', 'failed', 'interrupted')
                           ),
                   user_sequence INTEGER
                       CONSTRAINT nn_runs_user_sequence NOT NULL,
                   created_at    TEXT
                       CONSTRAINT nn_runs_created_at NOT NULL,
                   updated_at    TEXT
                       CONSTRAINT nn_runs_updated_at NOT NULL,
                   CONSTRAINT fk_runs_thread FOREIGN KEY (thread_id)
                       REFERENCES threads (id) ON DELETE CASCADE
               )
               """)
    db.execute(
        "INSERT INTO threads_named(rowid, id, title, created_at, updated_at) "
        "SELECT rowid, id, title, created_at, updated_at FROM threads"
    )
    db.execute(
        "INSERT INTO messages_named(rowid, thread_id, sequence, payload) "
        "SELECT rowid, thread_id, sequence, payload FROM messages"
    )
    db.execute(
        "INSERT INTO runs_named(rowid, id, thread_id, status, user_sequence, created_at, updated_at) "
        "SELECT rowid, id, thread_id, status, user_sequence, created_at, updated_at FROM runs"
    )

    comparisons = (
        ("threads", "threads_named", "id, title, created_at, updated_at"),
        ("messages", "messages_named", "thread_id, sequence, payload"),
        ("runs", "runs_named", "id, thread_id, status, user_sequence, created_at, updated_at"),
    )
    for old, new, fields in comparisons:
        if (
            db.execute(
                f"SELECT rowid, {fields} FROM {old} EXCEPT SELECT rowid, {fields} FROM {new}"
            ).fetchone()
            or db.execute(
                f"SELECT rowid, {fields} FROM {new} EXCEPT SELECT rowid, {fields} FROM {old}"
            ).fetchone()
        ):
            raise RuntimeError(f"Conversation migration copy validation failed for {old}.")

    db.execute("DROP TABLE messages")
    db.execute("DROP TABLE runs")
    db.execute("DROP TABLE threads")
    db.execute("ALTER TABLE threads_named RENAME TO threads")
    db.execute("ALTER TABLE messages_named RENAME TO messages")
    db.execute("ALTER TABLE runs_named RENAME TO runs")
    db.execute("CREATE UNIQUE INDEX one_active_run ON runs(thread_id) WHERE status = 'running'")
    db.execute("CREATE INDEX runs_by_thread ON runs(thread_id)")


def shared_training_memory(db: Connection) -> None:
    """Relational memory; replaces the explicitly disposable development schema."""
    db.execute("""
        CREATE TABLE memory_entries (
            id TEXT CONSTRAINT pk_memory_entries PRIMARY KEY CONSTRAINT nn_memory_entries_id NOT NULL,
            recorded_at TEXT CONSTRAINT nn_memory_entries_recorded_at NOT NULL,
            forgotten_at TEXT
        ) STRICT
    """)
    db.execute("""
        CREATE TABLE memory_revisions (
            entry_id TEXT CONSTRAINT nn_memory_revisions_entry_id NOT NULL,
            revision INTEGER CONSTRAINT nn_memory_revisions_revision NOT NULL CONSTRAINT ck_memory_revisions_revision CHECK (revision > 0),
            kind TEXT CONSTRAINT nn_memory_revisions_kind NOT NULL CONSTRAINT ck_memory_revisions_kind CHECK (kind IN ('observation', 'constraint', 'goal')),

            statement TEXT CONSTRAINT nn_memory_revisions_statement NOT NULL CONSTRAINT ck_memory_revisions_statement CHECK (length(trim(statement)) BETWEEN 1 AND 1500),
            attribution TEXT CONSTRAINT nn_memory_revisions_attribution NOT NULL CONSTRAINT ck_memory_revisions_attribution CHECK (length(trim(attribution)) BETWEEN 1 AND 300),
            effective_from TEXT,
            effective_to TEXT,
            date_precision TEXT CONSTRAINT nn_memory_revisions_date_precision NOT NULL
                CONSTRAINT ck_memory_revisions_date_precision CHECK (date_precision IN ('exact', 'approximate', 'unknown')),
            date_description TEXT CONSTRAINT nn_memory_revisions_date_description NOT NULL CONSTRAINT ck_memory_revisions_date_description CHECK (length(date_description) <= 300),
            reason TEXT CONSTRAINT nn_memory_revisions_reason NOT NULL CONSTRAINT ck_memory_revisions_reason CHECK (length(reason) <= 500),

            review_on TEXT,
            end_condition TEXT CONSTRAINT ck_memory_revisions_end_condition CHECK (end_condition IS NULL OR length(end_condition) <= 300),
            ended_on TEXT,
            closed_on TEXT,
            outcome TEXT CONSTRAINT ck_memory_revisions_outcome CHECK (outcome IN ('achieved', 'withdrawn')),

            changed_at TEXT CONSTRAINT nn_memory_revisions_changed_at NOT NULL,
            origin TEXT CONSTRAINT nn_memory_revisions_origin NOT NULL CONSTRAINT ck_memory_revisions_origin CHECK (origin IN ('conversation', 'manual')),
            source_timezone TEXT CONSTRAINT nn_memory_revisions_source_timezone NOT NULL,
            source_thread_id TEXT,
            source_sequence INTEGER,
            source_part INTEGER,
            source_start INTEGER,
            source_end INTEGER,

            CONSTRAINT pk_memory_revisions PRIMARY KEY (entry_id, revision),
            CONSTRAINT fk_memory_revisions_entry FOREIGN KEY (entry_id) REFERENCES memory_entries(id) ON DELETE CASCADE,
            CONSTRAINT fk_memory_revisions_source FOREIGN KEY (source_thread_id, source_sequence)
                REFERENCES messages(thread_id, sequence) ON DELETE SET NULL,

            CONSTRAINT ck_memory_revisions_source_pair CHECK ((source_thread_id IS NULL) = (source_sequence IS NULL)),
            CONSTRAINT ck_memory_revisions_evidence_span CHECK (
                (source_part IS NULL AND source_start IS NULL AND source_end IS NULL)
                OR
                (source_part IS NOT NULL AND source_start IS NOT NULL AND source_end IS NOT NULL
                 AND source_part >= 0 AND source_start >= 0 AND source_end > source_start)
            ),
            CONSTRAINT ck_memory_revisions_source_evidence CHECK (source_thread_id IS NULL OR source_part IS NOT NULL),
            CONSTRAINT ck_memory_revisions_manual_source CHECK (origin <> 'manual' OR (source_thread_id IS NULL AND source_part IS NULL)),
            CONSTRAINT ck_memory_revisions_effective_order CHECK (effective_from IS NULL OR effective_to IS NULL OR effective_from <= effective_to),
            CONSTRAINT ck_memory_revisions_date_precision_bounds CHECK (
                (date_precision = 'unknown' AND effective_from IS NULL AND effective_to IS NULL)
                OR (date_precision = 'exact' AND (effective_from IS NOT NULL OR effective_to IS NOT NULL))
                OR (date_precision = 'approximate'
                    AND (effective_from IS NOT NULL OR effective_to IS NOT NULL
                         OR length(trim(date_description)) > 0))
            ),
            CONSTRAINT ck_memory_revisions_observation_review CHECK (kind <> 'observation' OR review_on IS NULL),
            CONSTRAINT ck_memory_revisions_constraint_fields CHECK (kind = 'constraint' OR (end_condition IS NULL AND ended_on IS NULL)),
            CONSTRAINT ck_memory_revisions_goal_fields CHECK (kind = 'goal' OR (closed_on IS NULL AND outcome IS NULL)),
            CONSTRAINT ck_memory_revisions_goal_closure_pair CHECK ((closed_on IS NULL) = (outcome IS NULL)),
            CONSTRAINT ck_memory_revisions_constraint_end_order CHECK (ended_on IS NULL OR effective_from IS NULL OR ended_on >= effective_from),
            CONSTRAINT ck_memory_revisions_achievement_order CHECK (outcome IS NULL OR outcome <> 'achieved'
                   OR effective_from IS NULL OR closed_on >= effective_from)
        ) STRICT
    """)
    db.execute("""
        CREATE TABLE memory_revision_topics (
            entry_id TEXT CONSTRAINT nn_memory_revision_topics_entry_id NOT NULL,
            revision INTEGER CONSTRAINT nn_memory_revision_topics_revision NOT NULL CONSTRAINT ck_memory_revision_topics_revision CHECK (revision > 0),
            topic TEXT CONSTRAINT nn_memory_revision_topics_topic NOT NULL CONSTRAINT ck_memory_revision_topics_topic CHECK (length(topic) BETWEEN 1 AND 60 AND topic = trim(topic)),
            CONSTRAINT pk_memory_revision_topics PRIMARY KEY (entry_id, revision, topic),
            CONSTRAINT fk_memory_revision_topics_revision FOREIGN KEY (entry_id, revision)
                REFERENCES memory_revisions(entry_id, revision) ON DELETE CASCADE
        ) STRICT
    """)
    db.execute("""
        CREATE VIEW current_memory AS
        SELECT r.*, e.recorded_at
        FROM memory_entries AS e
        JOIN memory_revisions AS r ON r.entry_id = e.id
        WHERE e.forgotten_at IS NULL
          AND r.revision = (
              SELECT MAX(previous.revision)
              FROM memory_revisions AS previous
              WHERE previous.entry_id = e.id
          )
    """)
    db.execute("""
        CREATE TABLE memory_operations (
            thread_id TEXT CONSTRAINT nn_memory_operations_thread_id NOT NULL,
            sequence INTEGER CONSTRAINT nn_memory_operations_sequence NOT NULL,
            operation_key TEXT CONSTRAINT nn_memory_operations_operation_key NOT NULL CONSTRAINT ck_memory_operations_operation_key CHECK (length(operation_key) > 0),
            action TEXT CONSTRAINT nn_memory_operations_action NOT NULL CONSTRAINT ck_memory_operations_action CHECK (action IN ('record', 'change', 'forget')),
            part INTEGER CONSTRAINT nn_memory_operations_part NOT NULL CONSTRAINT ck_memory_operations_part CHECK (part >= 0),
            start INTEGER CONSTRAINT nn_memory_operations_start NOT NULL CONSTRAINT ck_memory_operations_start CHECK (start >= 0),
            end INTEGER CONSTRAINT nn_memory_operations_end NOT NULL CONSTRAINT ck_memory_operations_end CHECK (end > start),
            target_entry_id TEXT CONSTRAINT nn_memory_operations_target_entry_id NOT NULL,
            applied_revision INTEGER CONSTRAINT nn_memory_operations_applied_revision NOT NULL CONSTRAINT ck_memory_operations_applied_revision CHECK (applied_revision > 0),
            created_at TEXT CONSTRAINT nn_memory_operations_created_at NOT NULL,
            CONSTRAINT pk_memory_operations PRIMARY KEY (thread_id, sequence, operation_key),
            CONSTRAINT fk_memory_operations_source FOREIGN KEY (thread_id, sequence)
                REFERENCES messages(thread_id, sequence) ON DELETE CASCADE,
            CONSTRAINT fk_memory_operations_entry FOREIGN KEY (target_entry_id)
                REFERENCES memory_entries(id) ON DELETE RESTRICT
        ) STRICT
    """)
    db.execute("""
        CREATE INDEX memory_revisions_by_source
            ON memory_revisions(source_thread_id, source_sequence)
    """)
    db.execute("""
        CREATE INDEX memory_operations_by_entry
            ON memory_operations(target_entry_id)
    """)
    db.execute("""
        CREATE INDEX memory_revision_topics_by_topic
            ON memory_revision_topics(topic, entry_id, revision)
    """)
    db.execute("""
        CREATE UNIQUE INDEX memory_operations_record_evidence
            ON memory_operations(thread_id, sequence, part, start, end)
            WHERE action = 'record'
    """)
    db.execute("""
        CREATE UNIQUE INDEX memory_operations_target_action
            ON memory_operations(thread_id, sequence, action, target_entry_id)
            WHERE action IN ('change', 'forget')
    """)


def chat_attachments(db: Connection) -> None:
    """Attachment metadata; the bytes live in a content-addressed byte store."""
    db.execute("""
        CREATE TABLE attachment_contents (
            sha256 TEXT CONSTRAINT pk_attachment_contents PRIMARY KEY
                CONSTRAINT nn_attachment_contents_sha256 NOT NULL
                CONSTRAINT ck_attachment_contents_sha256 CHECK (length(sha256) = 64),
            size_bytes INTEGER CONSTRAINT nn_attachment_contents_size_bytes NOT NULL
                CONSTRAINT ck_attachment_contents_size_bytes CHECK (size_bytes > 0),
            created_at TEXT CONSTRAINT nn_attachment_contents_created_at NOT NULL
        ) STRICT
    """)
    db.execute("""
        CREATE TABLE attachments (
            id TEXT CONSTRAINT pk_attachments PRIMARY KEY CONSTRAINT nn_attachments_id NOT NULL,
            content_sha256 TEXT CONSTRAINT nn_attachments_content_sha256 NOT NULL,
            file_name TEXT CONSTRAINT nn_attachments_file_name NOT NULL
                CONSTRAINT ck_attachments_file_name CHECK (length(file_name) BETWEEN 1 AND 255),
            media_type TEXT CONSTRAINT nn_attachments_media_type NOT NULL
                CONSTRAINT ck_attachments_media_type CHECK (
                    media_type IN ('application/pdf', 'image/png', 'image/jpeg', 'image/webp')
                ),
            size_bytes INTEGER CONSTRAINT nn_attachments_size_bytes NOT NULL
                CONSTRAINT ck_attachments_size_bytes CHECK (size_bytes > 0),
            uploaded_at TEXT CONSTRAINT nn_attachments_uploaded_at NOT NULL,
            thread_id TEXT,
            message_sequence INTEGER,
            position INTEGER CONSTRAINT ck_attachments_position CHECK (position >= 0),
            CONSTRAINT fk_attachments_content FOREIGN KEY (content_sha256)
                REFERENCES attachment_contents(sha256) ON DELETE RESTRICT,
            CONSTRAINT fk_attachments_message FOREIGN KEY (thread_id, message_sequence)
                REFERENCES messages(thread_id, sequence) ON DELETE CASCADE,
            CONSTRAINT ck_attachments_message_link CHECK (
                (thread_id IS NULL AND message_sequence IS NULL AND position IS NULL)
                OR (thread_id IS NOT NULL AND message_sequence IS NOT NULL
                    AND position IS NOT NULL)
            )
        ) STRICT
    """)
    db.execute("""
        CREATE UNIQUE INDEX uq_attachments_message_position
            ON attachments(thread_id, message_sequence, position)
    """)
    db.execute("CREATE INDEX attachments_by_content ON attachments(content_sha256)")


def coach_training_plans(db: Connection) -> None:
    """Distilled coach plans: blocks and programmes with relational content and write receipts."""
    db.execute("""
        CREATE TABLE sports (
            code TEXT CONSTRAINT pk_sports PRIMARY KEY CONSTRAINT nn_sports_code NOT NULL
        ) STRICT
    """)
    db.executemany(
        "INSERT INTO sports (code) VALUES (?)",
        [
            (code,)
            for code in ("swim", "bike", "run", "strength", "mobility", "ski", "walk", "other")
        ],
    )
    db.execute("""
        CREATE TABLE plans (
            id TEXT CONSTRAINT pk_plans PRIMARY KEY CONSTRAINT nn_plans_id NOT NULL,
            kind TEXT CONSTRAINT nn_plans_kind NOT NULL
                CONSTRAINT ck_plans_kind CHECK (kind IN ('block', 'programme')),
            title TEXT CONSTRAINT nn_plans_title NOT NULL,
            phase TEXT,
            focus TEXT,
            start_date TEXT CONSTRAINT nn_plans_start_date NOT NULL,
            end_date TEXT CONSTRAINT nn_plans_end_date NOT NULL,
            version INTEGER CONSTRAINT nn_plans_version NOT NULL
                CONSTRAINT ck_plans_version CHECK (version > 0),
            extraction_model TEXT CONSTRAINT nn_plans_extraction_model NOT NULL,
            extraction_prompt_version TEXT
                CONSTRAINT nn_plans_extraction_prompt_version NOT NULL,
            created_at TEXT CONSTRAINT nn_plans_created_at NOT NULL,
            updated_at TEXT CONSTRAINT nn_plans_updated_at NOT NULL,
            CONSTRAINT ck_plans_range CHECK (start_date <= end_date)
        ) STRICT
    """)
    db.execute("CREATE INDEX plans_by_kind_dates ON plans(kind, start_date, end_date)")
    db.execute("""
        CREATE TABLE plan_sources (
            id TEXT CONSTRAINT pk_plan_sources PRIMARY KEY CONSTRAINT nn_plan_sources_id NOT NULL,
            plan_id TEXT CONSTRAINT nn_plan_sources_plan_id NOT NULL,
            attachment_content_sha256 TEXT CONSTRAINT nn_plan_sources_content NOT NULL,
            file_name TEXT CONSTRAINT nn_plan_sources_file_name NOT NULL,
            media_type TEXT CONSTRAINT nn_plan_sources_media_type NOT NULL,
            added_at TEXT CONSTRAINT nn_plan_sources_added_at NOT NULL,
            CONSTRAINT uq_plan_sources_content UNIQUE (plan_id, attachment_content_sha256),
            CONSTRAINT fk_plan_sources_plan FOREIGN KEY (plan_id)
                REFERENCES plans(id) ON DELETE CASCADE,
            CONSTRAINT fk_plan_sources_content FOREIGN KEY (attachment_content_sha256)
                REFERENCES attachment_contents(sha256) ON DELETE RESTRICT
        ) STRICT
    """)
    db.execute("CREATE INDEX plan_sources_by_content ON plan_sources(attachment_content_sha256)")
    db.execute("""
        CREATE TABLE plan_weeks (
            plan_id TEXT CONSTRAINT nn_plan_weeks_plan_id NOT NULL,
            week_start TEXT CONSTRAINT nn_plan_weeks_week_start NOT NULL
                CONSTRAINT ck_plan_weeks_monday CHECK (strftime('%w', week_start) = '1'),
            label TEXT,
            hours_min REAL,
            hours_max REAL,
            CONSTRAINT pk_plan_weeks PRIMARY KEY (plan_id, week_start),
            CONSTRAINT fk_plan_weeks_plan FOREIGN KEY (plan_id)
                REFERENCES plans(id) ON DELETE CASCADE,
            CONSTRAINT ck_plan_weeks_hours CHECK (
                (hours_min IS NULL OR hours_min >= 0) AND (hours_max IS NULL OR hours_max >= 0)
                AND (hours_min IS NULL OR hours_max IS NULL OR hours_min <= hours_max)
            )
        ) STRICT
    """)
    db.execute("""
        CREATE TABLE plan_sessions (
            id TEXT CONSTRAINT pk_plan_sessions PRIMARY KEY
                CONSTRAINT nn_plan_sessions_id NOT NULL,
            plan_id TEXT CONSTRAINT nn_plan_sessions_plan_id NOT NULL,
            date TEXT CONSTRAINT nn_plan_sessions_date NOT NULL,
            position INTEGER CONSTRAINT nn_plan_sessions_position NOT NULL
                CONSTRAINT ck_plan_sessions_position CHECK (position >= 0),
            title TEXT CONSTRAINT nn_plan_sessions_title NOT NULL,
            description TEXT,
            is_key INTEGER CONSTRAINT nn_plan_sessions_is_key NOT NULL
                CONSTRAINT ck_plan_sessions_is_key CHECK (is_key IN (0, 1)),
            start_time TEXT,
            location TEXT,
            CONSTRAINT uq_plan_sessions_position UNIQUE (plan_id, date, position),
            CONSTRAINT fk_plan_sessions_plan FOREIGN KEY (plan_id)
                REFERENCES plans(id) ON DELETE CASCADE
        ) STRICT
    """)
    db.execute("""
        CREATE TABLE plan_session_options (
            id TEXT CONSTRAINT pk_plan_session_options PRIMARY KEY
                CONSTRAINT nn_plan_session_options_id NOT NULL,
            session_id TEXT CONSTRAINT nn_plan_session_options_session_id NOT NULL,
            position INTEGER CONSTRAINT nn_plan_session_options_position NOT NULL
                CONSTRAINT ck_plan_session_options_position CHECK (position >= 0),
            condition TEXT,
            description TEXT,
            CONSTRAINT uq_plan_session_options_position UNIQUE (session_id, position),
            CONSTRAINT fk_plan_session_options_session FOREIGN KEY (session_id)
                REFERENCES plan_sessions(id) ON DELETE CASCADE
        ) STRICT
    """)
    db.execute("""
        CREATE TABLE plan_workouts (
            id TEXT CONSTRAINT pk_plan_workouts PRIMARY KEY
                CONSTRAINT nn_plan_workouts_id NOT NULL,
            plan_id TEXT CONSTRAINT nn_plan_workouts_plan_id NOT NULL,
            name TEXT CONSTRAINT nn_plan_workouts_name NOT NULL,
            sport TEXT,
            description TEXT CONSTRAINT nn_plan_workouts_description NOT NULL,
            url TEXT,
            CONSTRAINT uq_plan_workouts_name UNIQUE (plan_id, name),
            CONSTRAINT fk_plan_workouts_plan FOREIGN KEY (plan_id)
                REFERENCES plans(id) ON DELETE CASCADE,
            CONSTRAINT fk_plan_workouts_sport FOREIGN KEY (sport)
                REFERENCES sports(code) ON DELETE RESTRICT
        ) STRICT
    """)
    db.execute("CREATE INDEX plan_workouts_by_sport ON plan_workouts(sport)")
    db.execute("""
        CREATE TABLE plan_option_parts (
            option_id TEXT CONSTRAINT nn_plan_option_parts_option_id NOT NULL,
            position INTEGER CONSTRAINT nn_plan_option_parts_position NOT NULL
                CONSTRAINT ck_plan_option_parts_position CHECK (position >= 0),
            sport TEXT CONSTRAINT nn_plan_option_parts_sport NOT NULL,
            workout_id TEXT,
            duration_min_minutes INTEGER,
            duration_max_minutes INTEGER,
            description TEXT,
            CONSTRAINT pk_plan_option_parts PRIMARY KEY (option_id, position),
            CONSTRAINT fk_plan_option_parts_option FOREIGN KEY (option_id)
                REFERENCES plan_session_options(id) ON DELETE CASCADE,
            CONSTRAINT fk_plan_option_parts_sport FOREIGN KEY (sport)
                REFERENCES sports(code) ON DELETE RESTRICT,
            CONSTRAINT fk_plan_option_parts_workout FOREIGN KEY (workout_id)
                REFERENCES plan_workouts(id) ON DELETE SET NULL,
            CONSTRAINT ck_plan_option_parts_duration CHECK (
                (duration_min_minutes IS NULL OR duration_min_minutes > 0)
                AND (duration_max_minutes IS NULL OR duration_max_minutes > 0)
                AND (duration_min_minutes IS NULL OR duration_max_minutes IS NULL
                    OR duration_min_minutes <= duration_max_minutes)
            )
        ) STRICT
    """)
    db.execute("CREATE INDEX plan_option_parts_by_sport ON plan_option_parts(sport)")
    db.execute("CREATE INDEX plan_option_parts_by_workout ON plan_option_parts(workout_id)")
    db.execute("""
        CREATE TABLE plan_recurring (
            id TEXT CONSTRAINT pk_plan_recurring PRIMARY KEY
                CONSTRAINT nn_plan_recurring_id NOT NULL,
            plan_id TEXT CONSTRAINT nn_plan_recurring_plan_id NOT NULL,
            position INTEGER CONSTRAINT nn_plan_recurring_position NOT NULL
                CONSTRAINT ck_plan_recurring_position CHECK (position >= 0),
            text TEXT CONSTRAINT nn_plan_recurring_text NOT NULL,
            workout_id TEXT,
            CONSTRAINT uq_plan_recurring_position UNIQUE (plan_id, position),
            CONSTRAINT fk_plan_recurring_plan FOREIGN KEY (plan_id)
                REFERENCES plans(id) ON DELETE CASCADE,
            CONSTRAINT fk_plan_recurring_workout FOREIGN KEY (workout_id)
                REFERENCES plan_workouts(id) ON DELETE SET NULL
        ) STRICT
    """)
    db.execute("CREATE INDEX plan_recurring_by_workout ON plan_recurring(workout_id)")
    db.execute("""
        CREATE TABLE plan_guidance (
            id TEXT CONSTRAINT pk_plan_guidance PRIMARY KEY
                CONSTRAINT nn_plan_guidance_id NOT NULL,
            plan_id TEXT CONSTRAINT nn_plan_guidance_plan_id NOT NULL,
            position INTEGER CONSTRAINT nn_plan_guidance_position NOT NULL
                CONSTRAINT ck_plan_guidance_position CHECK (position >= 0),
            kind TEXT CONSTRAINT nn_plan_guidance_kind NOT NULL
                CONSTRAINT ck_plan_guidance_kind CHECK (kind IN ('rule', 'advice', 'upcoming')),
            topic TEXT CONSTRAINT nn_plan_guidance_topic NOT NULL,
            text TEXT CONSTRAINT nn_plan_guidance_text NOT NULL,
            event_date TEXT,
            url TEXT,
            CONSTRAINT uq_plan_guidance_position UNIQUE (plan_id, position),
            CONSTRAINT fk_plan_guidance_plan FOREIGN KEY (plan_id)
                REFERENCES plans(id) ON DELETE CASCADE,
            CONSTRAINT ck_plan_guidance_event_date CHECK (
                event_date IS NULL OR kind = 'upcoming'
            )
        ) STRICT
    """)
    db.execute("""
        CREATE TABLE plan_open_questions (
            id TEXT CONSTRAINT pk_plan_open_questions PRIMARY KEY
                CONSTRAINT nn_plan_open_questions_id NOT NULL,
            plan_id TEXT CONSTRAINT nn_plan_open_questions_plan_id NOT NULL,
            session_id TEXT,
            question TEXT CONSTRAINT nn_plan_open_questions_question NOT NULL,
            CONSTRAINT fk_plan_open_questions_plan FOREIGN KEY (plan_id)
                REFERENCES plans(id) ON DELETE CASCADE,
            CONSTRAINT fk_plan_open_questions_session FOREIGN KEY (session_id)
                REFERENCES plan_sessions(id) ON DELETE CASCADE
        ) STRICT
    """)
    db.execute("CREATE INDEX plan_open_questions_by_plan ON plan_open_questions(plan_id)")
    db.execute("CREATE INDEX plan_open_questions_by_session ON plan_open_questions(session_id)")
    db.execute("""
        CREATE TABLE plan_operations (
            thread_id TEXT CONSTRAINT nn_plan_operations_thread_id NOT NULL,
            sequence INTEGER CONSTRAINT nn_plan_operations_sequence NOT NULL,
            operation_key TEXT CONSTRAINT nn_plan_operations_operation_key NOT NULL,
            action TEXT CONSTRAINT nn_plan_operations_action NOT NULL
                CONSTRAINT ck_plan_operations_action CHECK (
                    action IN ('extract', 'reextract', 'edit')
                ),
            plan_id TEXT CONSTRAINT nn_plan_operations_plan_id NOT NULL,
            applied_version INTEGER CONSTRAINT nn_plan_operations_applied_version NOT NULL,
            created_at TEXT CONSTRAINT nn_plan_operations_created_at NOT NULL,
            CONSTRAINT pk_plan_operations PRIMARY KEY (thread_id, sequence, operation_key),
            CONSTRAINT fk_plan_operations_source FOREIGN KEY (thread_id, sequence)
                REFERENCES messages(thread_id, sequence) ON DELETE CASCADE,
            CONSTRAINT fk_plan_operations_plan FOREIGN KEY (plan_id)
                REFERENCES plans(id) ON DELETE CASCADE
        ) STRICT
    """)
    db.execute("CREATE INDEX plan_operations_by_plan ON plan_operations(plan_id)")


# Every run before chat model selection used this model.
_RUNS_BEFORE_MODEL_SELECTION = "openai:gpt-6.1-sol"


def run_models(db: Connection) -> None:
    """Record each run's chat model; existing runs get the only model used before."""
    db.execute(
        "ALTER TABLE runs ADD COLUMN model TEXT CONSTRAINT ck_runs_model CHECK (length(model) > 0)"
    )
    db.execute("UPDATE runs SET model = ?", (_RUNS_BEFORE_MODEL_SELECTION,))
    # Works on the SQLite 3.53.1 bundled with uv's Python, not on Debian's 3.46.1. SQLite cannot
    # name a NOT NULL added this way.
    db.execute("ALTER TABLE runs ALTER COLUMN model SET NOT NULL")


def thread_context_state(db: Connection) -> None:
    """Where a thread's replayed history starts and what its context was taken with."""
    db.execute(
        "ALTER TABLE threads ADD COLUMN history_start_sequence INTEGER "
        "CONSTRAINT ck_threads_history_start_sequence CHECK "
        "(history_start_sequence IS NULL OR history_start_sequence >= 1)"
    )
    db.execute(
        "ALTER TABLE threads ADD COLUMN context_fingerprint TEXT "
        "CONSTRAINT ck_threads_context_fingerprint CHECK "
        "(context_fingerprint IS NULL OR length(context_fingerprint) = 64)"
    )


# Position is the schema version: append migrations; never reorder or edit applied ones.
MIGRATIONS = (
    initial_schema,
    Migration(_conversation_naming, suspend_foreign_keys=True),
    shared_training_memory,
    chat_attachments,
    coach_training_plans,
    run_models,
    thread_context_state,
)


def _migration_entry(migration: Callable[[Connection], None] | Migration) -> Migration:
    return migration if isinstance(migration, Migration) else Migration(migration)


def migrate(
    db: Connection,
    migrations: Sequence[Callable[[Connection], None] | Migration] = MIGRATIONS,
) -> None:
    """Apply pending migrations, committing each schema/data/version change atomically."""
    if db.in_transaction:
        raise RuntimeError(
            "Database migrations require a connection without an active transaction."
        )

    while True:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version < 0 or version > len(migrations):
            raise RuntimeError(
                f"Unsupported database schema version {version}; "
                f"this application supports versions 0 through {len(migrations)}."
            )
        if version == len(migrations):
            return
        migration = _migration_entry(migrations[version])
        original_fk = None
        try:
            if migration.suspend_foreign_keys:
                original_fk = db.execute("PRAGMA foreign_keys").fetchone()[0]
                db.execute("PRAGMA foreign_keys = OFF")
                if db.execute("PRAGMA foreign_keys").fetchone()[0] != 0:
                    raise RuntimeError("Could not disable foreign-key enforcement for migration.")
            db.execute("BEGIN IMMEDIATE")
            locked_version = db.execute("PRAGMA user_version").fetchone()[0]
            if locked_version != version:
                db.rollback()
                if original_fk is not None:
                    db.execute(f"PRAGMA foreign_keys = {original_fk}")
                continue
            if (
                version == 0
                and db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' LIMIT 1"
                ).fetchone()
            ):
                raise RuntimeError("Cannot migrate a nonempty database without a schema version.")
            migration.apply(db)
            if migration.suspend_foreign_keys:
                violation = db.execute("PRAGMA foreign_key_check").fetchone()
                if violation:
                    raise RuntimeError("Foreign-key validation failed during database migration.")
            db.execute(f"PRAGMA user_version = {version + 1}")
            db.commit()
        except BaseException:
            if db.in_transaction:
                db.rollback()
            raise
        finally:
            if original_fk is not None:
                db.execute(f"PRAGMA foreign_keys = {original_fk}")
