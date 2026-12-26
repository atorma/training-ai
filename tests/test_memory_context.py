"""Thread-independent memory selection against real SQLite."""

import os
from datetime import date, timedelta
from uuid import UUID

import pytest
from context_helpers import combined
from pydantic_ai import Agent
from pydantic_ai.messages import (
    InstructionBaselinePart,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.test import TestModel
from starlette.testclient import TestClient
from test_conversation_context import current_source
from test_memory_api import constraint, goal, observation, record, recorded, source

from training_ai.conversation_api import create_conversation_app
from training_ai.conversation_context import prepare_turn
from training_ai.memory_context import compact, open_snapshot, read_memory_context
from training_ai.memory_models import MemoryContextLimit, MemoryLimits, model_memory

TODAY = date(2026, 10, 15)


@pytest.fixture
def memory_client(monkeypatch):
    with TestClient(
        create_conversation_app(
            Agent(TestModel(call_tools=[])), database_path=os.getenv("DATABASE_PATH")
        )
    ) as client:
        # Statuses from the API and from prepared turns must use the same fixed date.
        store = client.app.state.memory_store
        monkeypatch.setattr(store, "_today", lambda: TODAY.isoformat())
        yield client


def test_observation_with_only_future_end_date_is_current(memory_client):
    store = memory_client.app.state.memory_store
    ongoing, _ = record(
        memory_client,
        observation("Ongoing until next week", effective_to="2026-10-20", date_precision="exact"),
        "Ongoing until next week",
    )
    entries = read_memory_context(store, TODAY).observations.entries
    assert [e["id"] for e in entries] == [ongoing["id"]]


def test_read_memory_context_needs_no_source_and_matches_turn_preparation(memory_client):
    """Required memory and recent observations without a conversation turn, same selection."""
    store = memory_client.app.state.memory_store
    open_goal = recorded(
        memory_client,
        goal(statement="Gravel race", effective_from=date(2026, 11, 1), date_precision="exact"),
    )
    open_constraint = recorded(memory_client, constraint(statement="No running"))
    recent_observation = recorded(memory_client, observation(statement="Swim felt slow"))
    recorded(
        memory_client,
        constraint(statement="No lifting", ended_on=date(2026, 6, 1), date_precision="unknown"),
    )
    recorded(
        memory_client,
        goal(statement="Triathlon", closed_on=TODAY, outcome="withdrawn"),
    )
    recorded(
        memory_client,
        observation(
            statement="Shoulder pain",
            effective_to=TODAY - timedelta(days=31),
            date_precision="approximate",
        ),
    )
    forgotten = recorded(memory_client, observation(statement="Mistaken report"))
    store.forget(forgotten["id"], 1)

    context = read_memory_context(store, TODAY)

    required = sorted(
        (model_memory(open_goal), model_memory(open_constraint)), key=lambda e: e["id"]
    )
    assert context.required.entries == required
    assert context.required.withdrawals == []
    assert context.observations.entries == [model_memory(recent_observation)]
    assert context.context == {"entries": required + [model_memory(recent_observation)]}
    assert compact(context.context) == compact({"entries": context.context["entries"]})
    fresh = prepare_turn(store, source(memory_client, "Analyze my training"), TODAY)
    assert combined(fresh)["entries"] == context.context["entries"]


def test_read_memory_context_applies_required_and_observation_budgets(memory_client):
    store = memory_client.app.state.memory_store
    recorded(memory_client, constraint(statement="雪 no running"))
    recorded(memory_client, observation(statement="Swim felt slow"))
    context = read_memory_context(store, TODAY)
    # The required budget counts exactly the entries this context emits: no receipt or
    # withdrawal keys, unlike a conversation turn.
    size = len(compact({"entries": context.required.entries}))
    assert len(compact({"entries": context.required.entries}).encode()) > size
    exact = read_memory_context(store, TODAY, MemoryLimits(required_budget=size))
    assert exact.required == context.required
    with pytest.raises(MemoryContextLimit, match="^Required memory exceeds MEMORY_CONTEXT_BUDGET"):
        read_memory_context(store, TODAY, MemoryLimits(required_budget=size - 1))
    starved = read_memory_context(store, TODAY, MemoryLimits(observation_budget=10))
    assert starved.required == context.required
    assert starved.observations.entries == []
    assert starved.context == {"entries": context.required.entries}


def test_snapshot_resolves_live_forgotten_and_unknown_ids_without_lookups(memory_client):
    """One load per snapshot: live facts, forgotten notices and unknown IDs are all lookups."""
    store = memory_client.app.state.memory_store
    live = recorded(memory_client, observation(statement="Swim felt slow"))
    forgotten = recorded(memory_client, observation(statement="Mistaken report"))
    store.forget(forgotten["id"], 1)
    with open_snapshot(store, TODAY) as snapshot:
        assert [e["id"] for e in snapshot.entries()] == [live["id"]]
        assert snapshot.resolve(live["id"]) == model_memory(live)
        assert snapshot.resolve(forgotten["id"]) == {
            "id": forgotten["id"],
            "status": "forgotten",
            "forgotten_at": store.get(forgotten["id"])["forgotten_at"],
        }
        assert snapshot.resolve(str(UUID(int=0))) is None
        # The snapshot does not query the database again, so a later forget is invisible to it.
        store.forget(live["id"], 1)
        assert snapshot.resolve(live["id"]) == model_memory(live)


def recorded_at(client, data, when, support=None):
    """Record an entry at a fixed time, from its own thread unless a source is given."""
    support = support or source(client, data.statement)
    store = client.app.state.memory_store
    entry = store.record(data, support, data.statement)["entry"]
    set_recorded(client, entry["id"], when)
    return entry


def set_recorded(client, entry_id, when):
    with client.app.state.conversation_store.connection() as db:
        db.execute(
            "UPDATE memory_revisions SET changed_at=? WHERE entry_id=? AND revision="
            "(SELECT MAX(revision) FROM memory_revisions WHERE entry_id=?)",
            (when, entry_id, entry_id),
        )


def completed_turn(client, thread, text, data=None):
    """A completed turn, optionally recording an entry through a saved tool exchange."""
    conversations = client.app.state.conversation_store
    support = current_source(client, thread, text)
    entry, messages = None, []
    if data:
        entry = recorded_at(client, data, "2026-10-15T09:00:00+00:00", support)
        call = ToolCallPart("record_memory", {"quote": text}, "call-1")
        result = ToolReturnPart("record_memory", {"entry": model_memory(entry)}, "call-1")
        messages = [ModelResponse(parts=[call]), ModelRequest(parts=[result])]
    conversations.finish_run(
        support.run_id, "completed", [*messages, ModelResponse(parts=[TextPart("Noted")])]
    )
    return entry


def ids(pool):
    return [e["id"] for e in pool.entries]


def test_observations_move_to_the_earlier_block_at_midnight_in_the_users_timezone(memory_client):
    store = memory_client.app.state.memory_store
    # The source's timezone is Europe/Helsinki: 21:30 UTC is already the next day there.
    before = recorded_at(memory_client, observation("Slept badly"), "2026-10-14T20:30:00+00:00")
    after = recorded_at(memory_client, observation("Strong hills"), "2026-10-14T21:30:00+00:00")
    support = source(memory_client, "Question")
    prepared = prepare_turn(store, support, TODAY)
    assert ids(prepared.earlier_observations) == [before["id"]]
    assert ids(prepared.todays_observations) == [after["id"]]
    tomorrow = prepare_turn(store, support, TODAY + timedelta(days=1))
    assert set(ids(tomorrow.earlier_observations)) == {before["id"], after["id"]}
    assert ids(tomorrow.todays_observations) == []


def test_each_observation_block_has_the_whole_observation_budget(memory_client):
    store = memory_client.app.state.memory_store
    for n, day in enumerate(("2026-10-14", "2026-10-14", "2026-10-15", "2026-10-15")):
        recorded_at(memory_client, observation(f"Report {n}"), f"{day}T09:00:00+00:00")
    support = source(memory_client, "Question")
    full = prepare_turn(store, support, TODAY)
    size = len(compact({"entries": full.todays_observations.entries}))
    assert len(full.todays_observations.entries) == len(full.earlier_observations.entries) == 2
    fits = prepare_turn(store, support, TODAY, MemoryLimits(observation_budget=size))
    assert (fits.earlier_observations, fits.todays_observations) == (
        full.earlier_observations,
        full.todays_observations,
    )
    tight = prepare_turn(store, support, TODAY, MemoryLimits(observation_budget=size - 1))
    assert len(tight.todays_observations.entries) == len(tight.earlier_observations.entries) == 1


def test_entries_recorded_in_the_thread_are_left_to_its_transcript(memory_client):
    store = memory_client.app.state.memory_store
    thread = store.conversations.create_thread()["id"]
    own = completed_turn(memory_client, thread, "Tired legs", observation("Tired legs"))
    own_goal = completed_turn(memory_client, thread, "Finish a race", goal("Finish a race"))
    other = recorded_at(memory_client, observation("Slept badly"), "2026-10-15T09:00:00+00:00")

    support = current_source(memory_client, thread, "What now?")
    prepared = prepare_turn(store, support, TODAY)
    assert ids(prepared.todays_observations) == [other["id"]]
    assert ids(prepared.required) == [own_goal["id"]]  # Required memory is always complete.
    assert prepared.history.entries == []

    # A turn that is not replayed no longer shows its observation, so the block does.
    cut = prepare_turn(store, support, TODAY, MemoryLimits(history_budget=1))
    assert cut.history.messages == []
    assert set(ids(cut.todays_observations)) == {own["id"], other["id"]}

    # The next day it is among the earlier observations, like any other.
    tomorrow = prepare_turn(store, support, TODAY + timedelta(days=1))
    assert set(ids(tomorrow.earlier_observations)) == {own["id"], other["id"]}
    assert ids(tomorrow.todays_observations) == []


def test_entry_corrected_in_another_thread_returns_to_the_first_thread(memory_client):
    store = memory_client.app.state.memory_store
    thread = store.conversations.create_thread()["id"]
    own = completed_turn(memory_client, thread, "Tired legs", observation("Tired legs"))
    support = current_source(memory_client, thread, "What now?")
    assert ids(prepare_turn(store, support, TODAY).todays_observations) == []

    correction = source(memory_client, "My legs were sore, not tired")
    store.change(own["id"], 1, observation("Sore legs"), correction, "My legs were sore, not tired")
    set_recorded(memory_client, own["id"], "2026-10-15T10:00:00+00:00")
    [shown] = prepare_turn(store, support, TODAY).todays_observations.entries
    assert (shown["statement"], shown["revision"]) == ("Sore legs", 2)


def test_referenced_entry_is_left_out_only_when_a_tool_result_shows_it(memory_client):
    store = memory_client.app.state.memory_store
    conversations = store.conversations
    thread = conversations.create_thread()["id"]
    completed_turn(memory_client, thread, "Tired legs", observation("Tired legs"))
    # The attempt that recorded this one failed, and its retry answered without a tool call.
    failed = current_source(memory_client, thread, "Slept badly")
    unseen = recorded_at(
        memory_client, observation("Slept badly"), "2026-10-15T10:00:00+00:00", failed
    )
    conversations.finish_run(failed.run_id, "failed")
    retry = conversations.start_run(thread, model="test")
    conversations.finish_run(
        retry["id"], "completed", [ModelResponse(parts=[TextPart("Acknowledged")])]
    )

    support = current_source(memory_client, thread, "What now?")
    # No observation fits its own block, so the history lookup supplies the entry instead.
    prepared = prepare_turn(store, support, TODAY, MemoryLimits(observation_budget=1))
    assert ids(prepared.todays_observations) == []
    assert ids(prepared.history) == [unseen["id"]]


def test_looking_up_an_entry_from_another_thread_leaves_the_blocks_unchanged(memory_client):
    store = memory_client.app.state.memory_store
    thread = store.conversations.create_thread()["id"]
    other = recorded_at(memory_client, observation("Slept badly"), "2026-10-15T09:00:00+00:00")
    support = current_source(memory_client, thread, "How did I sleep?")
    before = prepare_turn(store, support, TODAY)
    call = ToolCallPart("get_memory", {"entry_id": other["id"]}, "call-1")
    result = ToolReturnPart("get_memory", model_memory(other), "call-1")
    store.conversations.finish_run(
        support.run_id,
        "completed",
        [
            ModelResponse(parts=[call]),
            ModelRequest(parts=[result]),
            ModelResponse(parts=[TextPart("Badly")]),
        ],
    )
    after = prepare_turn(store, current_source(memory_client, thread, "What now?"), TODAY)
    assert ids(before.todays_observations) == [other["id"]]
    assert after.todays_observations == before.todays_observations
    assert after.history.entries == before.history.entries == []


def test_retry_shows_what_the_failed_attempt_recorded_outside_the_observation_blocks(memory_client):
    """The failed attempt's tool call is not saved, so the transcript does not show the entry."""
    store = memory_client.app.state.memory_store
    thread = store.conversations.create_thread()["id"]
    support = current_source(memory_client, thread, "Tired legs")
    entry = recorded_at(
        memory_client, observation("Tired legs"), "2026-10-15T09:00:00+00:00", support
    )
    for today in (TODAY, TODAY + timedelta(days=1)):
        retry = prepare_turn(store, support, today)
        assert ids(retry.receipt_targets) == [entry["id"]]
        assert ids(retry.earlier_observations) == ids(retry.todays_observations) == []


def shown(prepared):
    return prepared.history.entries


def test_goal_and_constraint_closed_after_the_context_was_taken_are_referenced(memory_client):
    store = memory_client.app.state.memory_store
    conversations = store.conversations
    achieved = recorded(memory_client, goal("Finish a half marathon"))
    ended = recorded(memory_client, constraint("No running until the calf heals"))
    corrected = recorded(memory_client, goal("Swim 2 km"))
    long_closed = recorded(
        memory_client, goal("Old goal", closed_on=date(2026, 9, 1), outcome="withdrawn")
    )
    still_open = recorded(memory_client, goal("Ride 100 km"))

    def close(entry, **changes):
        data = entry["data"] | changes
        result = memory_client.patch(
            f"/api/memory/{entry['id']}",
            json={"expected_revision": entry["revision"], "data": data},
        )
        assert result.status_code == 200

    def finish(source, snapshot):
        parts = [InstructionBaselinePart(instructions=[])] if snapshot else []
        conversations.finish_run(
            source.run_id,
            "completed",
            [ModelResponse(parts=[TextPart("Noted")])],
            ModelRequest(parts=[UserPromptPart("As sent"), *parts]),
        )

    def prepare(thread):
        source = current_source(memory_client, thread, "What now?")
        return source, prepare_turn(store, source, TODAY)

    thread = conversations.create_thread()["id"]
    source, before = prepare(thread)
    assert before.history.entries == []
    finish(source, snapshot=True)

    close(achieved, closed_on="2026-10-14", outcome="achieved")
    close(ended, ended_on="2026-10-14")
    close(corrected, statement="Swim 3 km")
    close(long_closed, statement="Old goal, reworded")
    later = recorded(memory_client, goal("Short-lived goal"))
    close(later, closed_on="2026-10-14", outcome="withdrawn")

    # They stay listed for as long as the thread continues from that context.
    for _ in range(2):
        source, prepared = prepare(thread)
        assert set(ids(prepared.required)) == {corrected["id"], still_open["id"]}
        assert {e["id"]: (e["status"], e["closed_on"], e["ended_on"]) for e in shown(prepared)} == {
            achieved["id"]: ("achieved", "2026-10-14", None),
            ended["id"]: ("ended", None, "2026-10-14"),
        }
        finish(source, snapshot=False)

    # A context taken now never held them as open, so a restarted or a new thread leaves them out.
    source, _ = prepare(thread)
    finish(source, snapshot=True)
    assert shown(prepare(thread)[1]) == []
    assert shown(prepare(conversations.create_thread()["id"])[1]) == []
