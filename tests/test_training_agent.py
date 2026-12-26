from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from context_helpers import block_values
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from starlette.testclient import TestClient
from test_conversation_api import create_thread, stream_response, wait_for_status

from training_ai import conversation_api, training_agent
from training_ai.config import Config
from training_ai.context_blocks import BLOCK_NAMES
from training_ai.conversation_api import create_conversation_app

CONFIG = Config("test", "http://unused.invalid/mcp", None, None, None, None, None, None)


@pytest.mark.parametrize(
    "zone,first,second,expected_first,expected_second",
    [
        (
            "Europe/Helsinki",
            "2026-12-31T21:59:00+00:00",
            "2026-12-31T22:01:00+00:00",
            ("2026-12-31T23:59:00+02:00", "Thursday", "2026-12-30", "2027-01-01"),
            ("2027-01-01T00:01:00+02:00", "Friday", "2026-12-31", "2027-01-02"),
        ),
        (
            "Europe/Helsinki",
            "2026-03-29T00:59:00+00:00",
            "2026-03-29T01:01:00+00:00",
            ("2026-03-29T02:59:00+02:00", "Sunday", "2026-03-28", "2026-03-30"),
            ("2026-03-29T04:01:00+03:00", "Sunday", "2026-03-28", "2026-03-30"),
        ),
        (
            "America/New_York",
            "2026-10-11T03:59:00+00:00",
            "2026-10-11T04:01:00+00:00",
            ("2026-10-10T23:59:00-04:00", "Saturday", "2026-10-09", "2026-10-11"),
            ("2026-10-11T00:01:00-04:00", "Sunday", "2026-10-10", "2026-10-12"),
        ),
    ],
)
def test_chat_clock_refreshes_in_saved_conversations(
    tmp_path, monkeypatch, zone, first, second, expected_first, expected_second
):
    current = datetime.fromisoformat(first)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=timezone.utc):
            return current.astimezone(tz)

    monkeypatch.setattr(conversation_api, "datetime", FixedDatetime)
    monkeypatch.setenv("BASE_INSTRUCTIONS", "Custom coaching instructions.")
    config = Config(
        model="test",
        mcp_server_url="http://unused.invalid/mcp",
        mcp_basic_auth_username=None,
        mcp_basic_auth_password=None,
        signal_api_url=None,
        signal_number=None,
        signal_basic_auth_username=None,
        signal_basic_auth_password=None,
        timezone=zone,
    )
    agent = training_agent.create_conversation_agent(config)
    requests = []

    async def respond(messages, info):
        requests.append((messages, info.instructions))
        yield "Synthetic response"

    path = tmp_path / "chat.sqlite3"
    with agent.override(model=FunctionModel(stream_function=respond), toolsets=[]):
        with TestClient(create_conversation_app(agent, path, zone)) as client:
            thread_id = create_thread(client)
            endpoint = f"/api/threads/{thread_id}"
            assert (
                client.post(endpoint + "/messages", json={"text": "What day is today?"}).status_code
                == 202
            )
            saved = wait_for_status(client, thread_id)["messages"]

        current = datetime.fromisoformat(second)
        with TestClient(create_conversation_app(agent, path, zone)) as client:
            assert client.get(endpoint).json()["messages"] == saved
            assert (
                client.post(endpoint + "/messages", json={"text": "How was yesterday?"}).status_code
                == 202
            )
            wait_for_status(client, thread_id)

    assert len(requests) == 2
    assert requests[0][1] == requests[1][1] and "Custom coaching instructions." in requests[0][1]
    for request, expected in zip(requests, [expected_first, expected_second], strict=True):
        timestamp, weekday, yesterday, tomorrow = expected
        turn = block_values(*request)["current-turn"]
        assert f"Current server date and time: {timestamp}." in turn
        assert f"User timezone: {zone}." in turn
        assert f"Today is {timestamp[:10]} ({weekday})" in turn
        assert f"yesterday is {yesterday}; tomorrow is {tomorrow}." in turn
    assert len(requests[1][0]) > len(requests[0][0])


def test_requests_of_one_run_carry_the_same_clock(tmp_path, monkeypatch):
    current = datetime.fromisoformat("2026-05-04T23:59:50+00:00")

    class AdvancingDatetime(datetime):
        @classmethod
        def now(cls, tz=timezone.utc):
            nonlocal current
            current += timedelta(seconds=5)
            return current.astimezone(tz)

    monkeypatch.setattr(conversation_api, "datetime", AdvancingDatetime)
    requests = []

    async def respond(messages, info):
        requests.append((info.instructions, messages))
        if len(requests) == 1:
            current_time = AdvancingDatetime.now()  # Midnight has passed since the run started.
            assert current_time.day == 5
            yield {0: DeltaToolCall(name="search_memory", json_args="{}", tool_call_id="call-1")}
        else:
            yield "Synthetic response"

    agent = training_agent.build_conversation_agent(FunctionModel(stream_function=respond))
    with TestClient(create_conversation_app(agent, tmp_path / "chat.sqlite3")) as client:
        thread_id = create_thread(client)
        client.post(f"/api/threads/{thread_id}/messages", json={"text": "What did I tell you?"})
        wait_for_status(client, thread_id)
    [(first, sent), (second, extended)] = requests
    assert first == second
    clock = "Current server date and time: 2026-05-04T23:59:55+00:00."
    assert clock in block_values(extended, second)["current-turn"]
    assert len(extended) == len(sent) + 2  # Only the tool call and its result were added.
    assert [p.part_kind for m in extended[-2:] for p in m.parts] == ["tool-call", "tool-return"]


def test_retry_after_midnight_has_a_new_clock_and_the_same_source_date(tmp_path, monkeypatch):
    current = datetime.fromisoformat("2026-05-04T20:50:00+00:00")  # 23:50 in Helsinki.

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=timezone.utc):
            return current.astimezone(tz)

    monkeypatch.setattr(conversation_api, "datetime", FixedDatetime)
    turns = []

    async def respond(messages, info):
        turns.append(block_values(messages, info.instructions)["current-turn"])
        if len(turns) == 1:
            raise RuntimeError("Synthetic failure before answering")
        yield "Synthetic response"

    agent = training_agent.build_conversation_agent(FunctionModel(stream_function=respond))
    path = tmp_path / "chat.sqlite3"
    with TestClient(create_conversation_app(agent, path, "Europe/Helsinki")) as client:
        thread_id = create_thread(client)
        client.post(f"/api/threads/{thread_id}/messages", json={"text": "How was today?"})
        wait_for_status(client, thread_id, "failed")
        current = datetime.fromisoformat("2026-05-04T21:10:00+00:00")
        client.post(f"/api/threads/{thread_id}/retry")
        wait_for_status(client, thread_id)
    before, after = turns
    assert "Today is 2026-05-04 (Monday)" in before
    assert "date and time: 2026-05-05T00:10:00+03:00." in after
    assert "Today is 2026-05-05 (Tuesday)" in after

    def source_lines(block):
        return [line for line in block.splitlines() if line.startswith("SOURCE_")]

    assert source_lines(before) == source_lines(after) and len(source_lines(after)) == 2


def test_fixed_instructions_precede_the_context_blocks():
    """The library puts text that may vary after the cache point behind the fixed text."""
    agent = training_agent.build_conversation_agent("test", "Custom coaching instructions.")
    parts = []

    def respond(messages, info):
        parts.extend(info.model_request_parameters.instruction_parts)
        return ModelResponse(parts=[TextPart("ok")])

    deps = SimpleNamespace(context=dict.fromkeys(BLOCK_NAMES, "Synthetic value"))
    agent.run_sync("Hello", model=FunctionModel(respond), deps=deps)
    fixed = [p.content for p in parts if not p.dynamic]
    assert parts[: len(fixed)] == [p for p in parts if not p.dynamic]
    for section in ("Custom coaching", "# Training plans", "# Shared training memory"):
        assert any(section in text for text in fixed)
    assert all(f"- {name}: " in "".join(fixed) for name in BLOCK_NAMES)
    blocks = parts[len(fixed) :]
    assert [p.id.name for p in blocks] == list(BLOCK_NAMES)
    assert {p.on_change for p in blocks} == {"append"}


def test_chat_agent_has_plan_instructions_and_the_summary_agent_does_not(tmp_path):
    from training_ai.memory_store import MemoryStore
    from training_ai.plan_tools import PLAN_READ_INSTRUCTIONS, PLAN_WRITE_INSTRUCTIONS
    from training_ai.summary_agent import SummaryDeps, create_summary_agent

    seen = {}

    def capture(name):
        async def respond(messages, info):
            seen[name] = (info.instructions, sorted(t.name for t in info.function_tools))
            return ModelResponse(parts=[TextPart("ok")])

        return respond

    chat = training_agent.create_conversation_agent(CONFIG)
    chat_model = FunctionModel(capture("chat"), stream_function=stream_response(capture("chat")))
    with chat.override(model=chat_model, toolsets=[]):
        with TestClient(create_conversation_app(chat, tmp_path / "chat.sqlite3")) as client:
            thread_id = create_thread(client)
            client.post(f"/api/threads/{thread_id}/messages", json={"text": "Hello"})
            wait_for_status(client, thread_id)
    instructions, tools = seen["chat"]
    for section in (
        "## When to read the plan",
        "## Extracting a coach document",
        "## Editing the plan",
    ):
        assert section in instructions
    assert {"extract_plan", "edit_plan", "reextract_plan", "get_plan"} <= set(tools)

    summary = create_summary_agent(CONFIG)
    store = MemoryStore(client.app.state.conversation_store)
    with summary.override(model=FunctionModel(capture("summary")), toolsets=[]):
        import asyncio

        asyncio.run(
            summary.run(
                "Summarize",
                deps=SummaryDeps(
                    activity_start_date="2030-03-01",
                    activity_end_date="2030-03-02",
                    fitness_start_date="2030-02-01",
                    fitness_end_date="2030-03-02",
                    send_signal=False,
                    store=store,
                    memory_context="{}",
                ),
            )
        )
    instructions, tools = seen["summary"]
    assert "## Extracting a coach document" not in instructions
    assert not {"extract_plan", "edit_plan", "reextract_plan"} & set(tools)
    assert PLAN_WRITE_INSTRUCTIONS.strip() not in instructions
    assert PLAN_READ_INSTRUCTIONS  # The summary gains the read half in its own change task.
