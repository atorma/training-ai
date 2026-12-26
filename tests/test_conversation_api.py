import asyncio
import json
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx2
import pytest
from anthropic import AsyncAnthropic
from context_helpers import APPENDED, block_values, user_prompts
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, is_retry
from pydantic_ai.models import infer_model, override_allow_model_requests
from pydantic_ai.models.function import DeltaThinkingPart, DeltaToolCall, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.toolsets import FunctionToolset
from starlette.testclient import TestClient

from training_ai import conversation_api, training_agent
from training_ai.context_blocks import BLOCK_NAMES
from training_ai.conversation_api import create_conversation_app
from training_ai.conversation_store import ConversationStore
from training_ai.memory_models import MemoryLimits
from training_ai.model_catalog import ModelCatalog
from training_ai.training_agent import CHAT_MODEL_SETTINGS, build_conversation_agent


def wait_for_status(client, thread_id, expected="completed"):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        detail = client.get(f"/api/threads/{thread_id}").json()
        if detail["run"] and detail["run"]["status"] == expected:
            return detail
        time.sleep(0.01)
    raise AssertionError(f"Run did not reach {expected}: {detail}")


def create_thread(client):
    response = client.post("/api/threads")
    assert response.status_code == 201
    return response.json()["id"]


def stream_response(respond):
    """Expose existing synthetic response fixtures through the streamed model API."""

    async def stream(messages, info):
        response = await respond(messages, info)
        for part in response.parts:
            if isinstance(part, TextPart):
                yield part.content

    return stream


def test_threads_persist_full_history_and_tool_results(tmp_path):
    agent = Agent(TestModel())

    @agent.tool_plain
    def training_context():
        return {"source": "synthetic test", "note": "easy week"}

    path = tmp_path / "chat.sqlite3"
    with TestClient(create_conversation_app(agent, path)) as first_device:
        assert first_device.get("/api/health").json() == {"status": "ok"}
        assert first_device.get("/api/threads").json() == []
        thread_id = create_thread(first_device)
        endpoint = f"/api/threads/{thread_id}"
        assert (
            first_device.post(endpoint + "/messages", json={"text": "First question"}).status_code
            == 202
        )
        detail = wait_for_status(first_device, thread_id)
        parts = [part for message in detail["messages"] for part in message["payload"]["parts"]]
        assert {"user-prompt", "tool-call", "tool-return", "text"} <= {
            p["part_kind"] for p in parts
        }
        assert detail["title"] == "First question"
        assert (
            first_device.patch(endpoint, json={"title": "Training discussion"}).status_code == 200
        )
        saved = detail["messages"]

    with TestClient(create_conversation_app(agent, path)) as second_device:
        assert second_device.get(endpoint).json()["messages"] == saved
        assert second_device.get("/api/threads").json()[0]["title"] == "Training discussion"
        assert (
            second_device.post(endpoint + "/messages", json={"text": "Continue"}).status_code == 202
        )
        detail = wait_for_status(second_device, thread_id)
        assert detail["messages"][: len(saved)] == saved
        history = second_device.app.state.conversation_store.history(thread_id)
        assert len(history) == len(detail["messages"])
        assert second_device.delete(endpoint).status_code == 200
        assert second_device.get(endpoint).status_code == 404
        with second_device.app.state.conversation_store.connection() as db:
            assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
            assert db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


def test_one_active_run_and_independent_threads(tmp_path):
    release = threading.Event()

    async def respond(messages, info):
        while not release.is_set():
            await asyncio.sleep(0.01)
        return ModelResponse(parts=[TextPart("Finished after disconnect")])

    app = create_conversation_app(
        Agent(FunctionModel(stream_function=stream_response(respond))), tmp_path / "chat.sqlite3"
    )
    with TestClient(app) as client:
        thread_id = create_thread(client)
        other_id = create_thread(client)
        endpoint = f"/api/threads/{thread_id}"
        assert client.post(endpoint + "/messages", json={"text": "Question"}).status_code == 202
        assert client.get(endpoint).json()["run"]["status"] == "running"
        with pytest.raises(RuntimeError, match="one server worker"):
            with TestClient(create_conversation_app(Agent(TestModel()), tmp_path / "chat.sqlite3")):
                pass
        assert client.get(endpoint).json()["run"]["status"] == "running"
        assert client.post(endpoint + "/messages", json={"text": "Duplicate"}).status_code == 409
        assert client.post(endpoint + "/retry").status_code == 409
        assert client.delete(endpoint).status_code == 409
        assert (
            client.post(f"/api/threads/{other_id}/messages", json={"text": "Other"}).status_code
            == 202
        )
        # The POST requests have ended; generation remains owned by the application.
        release.set()
        detail = wait_for_status(client, thread_id)
        assert (
            detail["messages"][-1]["payload"]["parts"][0]["content"] == "Finished after disconnect"
        )
        wait_for_status(client, other_id)


def test_restart_interrupts_run_and_retry_keeps_one_user_message(tmp_path):
    path = tmp_path / "chat.sqlite3"
    store = ConversationStore(path)
    store.initialize()
    thread_id = store.create_thread()["id"]
    store.start_run(thread_id, "Saved before a crash", model="test")
    with TestClient(create_conversation_app(Agent(TestModel()), path)) as client:
        endpoint = f"/api/threads/{thread_id}"
        assert client.get(endpoint).json()["run"]["status"] == "interrupted"
        assert client.post(endpoint + "/retry").status_code == 202
        detail = wait_for_status(client, thread_id)
        prompts = [
            p
            for m in detail["messages"]
            for p in m["payload"]["parts"]
            if p["part_kind"] == "user-prompt"
        ]
        assert len(prompts) == 1
        assert client.post(endpoint + "/retry").status_code == 409


def test_failed_response_can_be_retried(tmp_path):
    attempts = 0

    async def respond(messages, info):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("Synthetic provider failure")
        prompts = [p.content for m in messages for p in m.parts if p.part_kind == "user-prompt"]
        return ModelResponse(parts=[TextPart(" | ".join(prompts))])

    with TestClient(
        create_conversation_app(
            Agent(FunctionModel(stream_function=stream_response(respond))),
            tmp_path / "chat.sqlite3",
        )
    ) as client:
        thread_id = create_thread(client)
        endpoint = f"/api/threads/{thread_id}"
        client.post(endpoint + "/messages", json={"text": "Remember this"})
        wait_for_status(client, thread_id, "failed")
        assert client.post(endpoint + "/retry").status_code == 202
        wait_for_status(client, thread_id)
        client.post(endpoint + "/messages", json={"text": "Next question"})
        detail = wait_for_status(client, thread_id)
        assert (
            detail["messages"][-1]["payload"]["parts"][0]["content"]
            == "Remember this | Next question"
        )


def test_thread_saved_by_an_older_pydantic_ai_continues(tmp_path):
    """Rows exactly as pydantic-ai 2.55 saved them: signed reasoning and rejected tool calls."""
    fixture = Path(__file__).with_name("fixtures").joinpath("messages-pydantic-ai-2.55.json")
    saved = json.loads(fixture.read_text())
    prompt = saved[0]["parts"][0]["content"]
    path = tmp_path / "chat.sqlite3"
    store = ConversationStore(path)
    store.initialize()
    thread_id = store.create_thread()["id"]
    run = store.start_run(thread_id, prompt, model="test")
    # Raw rows: saving through finish_run would write them in the current version's format.
    with store.connection() as db:
        db.execute(
            "UPDATE messages SET payload = ? WHERE thread_id = ? AND sequence = 1",
            (json.dumps(saved[0]), thread_id),
        )
        db.executemany(
            "INSERT INTO messages (thread_id, sequence, payload) VALUES (?, ?, ?)",
            [(thread_id, i, json.dumps(payload)) for i, payload in enumerate(saved[1:], 2)],
        )
    store.finish_run(run["id"], "completed")
    requests = []

    async def respond(messages, info):
        requests.append((messages, info.instructions))
        return ModelResponse(parts=[TextPart("Rest tomorrow.")])

    agent = build_conversation_agent(FunctionModel(stream_function=stream_response(respond)))
    with TestClient(create_conversation_app(agent, path)) as client:
        endpoint = f"/api/threads/{thread_id}"
        assert [m["payload"] for m in client.get(endpoint).json()["messages"]] == saved
        client.post(endpoint + "/messages", json={"text": "And tomorrow?"})
        detail = wait_for_status(client, thread_id)
    assert last_reply(detail) == "Rest tomorrow."
    assert [m["payload"] for m in detail["messages"][: len(saved)]] == saved

    [(messages, instructions)] = requests
    parts = [part for message in messages for part in message.parts]
    assert user_prompts(messages) == [prompt, "And tomorrow?"]
    # No snapshot was saved, so the context is sent in full and the reasoning, which belongs to
    # another start of the request, is left out.
    assert set(block_values([], instructions)) == set(BLOCK_NAMES)
    assert any(p["part_kind"] == "thinking" for m in saved for p in m["parts"])
    assert not any(p.part_kind == "thinking" for p in parts)
    calls = [p.tool_call_id for p in parts if p.part_kind == "tool-call"]
    results = [p for p in parts if p.part_kind == "tool-return"]
    assert calls == [p.tool_call_id for p in results]
    # One call failed validation and one was rejected by the tool; the third succeeded.
    assert [is_retry(p) for p in results] == [True, True, False]
    assert "valid date" in str(results[0].content) and "try the next one" in results[1].content


class ReasoningModel:
    """Answers with signed reasoning, looks up memory for the first message, records requests."""

    def __init__(self):
        self.requests = []  # (instructions, [(part kind, content), ...]) per model request
        self.failures = 0

    async def respond(self, messages, info):
        parts = [
            (p.part_kind, p.args if p.part_kind == "tool-call" else p.content)
            for m in messages
            for p in m.parts
        ]
        self.requests.append((info.instructions, parts))
        n = len(self.requests)
        yield {0: DeltaThinkingPart(content=f"Reasoning {n}", signature=f"signature-{n}")}
        if self.failures:
            self.failures -= 1
            raise RuntimeError("Synthetic provider failure")
        if n == 1:
            yield {1: DeltaToolCall(name="search_memory", json_args="{}", tool_call_id="call-1")}
        else:
            yield f"Answer {n}"


def assert_restarted(request):
    """The request has every context block in its instructions and replays no reasoning."""
    instructions, parts = request
    assert set(block_values([], instructions)) == set(BLOCK_NAMES)
    assert not any(kind == "thinking" for kind, _ in parts)
    assert not any(str(content).startswith(APPENDED) for _, content in parts)


def assert_extends(earlier, later):
    """The later request repeats the earlier one, then adds reasoning and more."""
    assert later[0] == earlier[0]
    assert later[1][: len(earlier[1])] == earlier[1]
    assert later[1][len(earlier[1])][0] == "thinking"


@pytest.fixture
def hourly_clock(monkeypatch):
    """A clock that moves an hour per message, so that every message has changed context."""

    class HourlyDatetime(datetime):
        current = datetime(2026, 5, 4, 8, tzinfo=UTC)

        @classmethod
        def now(cls, tz=UTC):
            cls.current += timedelta(hours=1)
            return cls.current.astimezone(tz)

    monkeypatch.setattr(conversation_api, "datetime", HourlyDatetime)


@contextmanager
def chat(model, path, base="Coach.", toolsets=(), limits=None):
    """The real chat agent on a scripted model."""
    agent = build_conversation_agent(FunctionModel(stream_function=model.respond), base, toolsets)
    with TestClient(create_conversation_app(agent, path, limits=limits)) as client:
        yield client


@pytest.fixture
def reasoning_chat(tmp_path, hourly_clock):
    model = ReasoningModel()
    with chat(model, tmp_path / "chat.sqlite3") as client:
        yield client, model


def send(client, thread_id, text, expected="completed"):
    client.post(f"/api/threads/{thread_id}/messages", json={"text": text})
    return wait_for_status(client, thread_id, expected)["messages"]


def kinds(message):
    return [p["part_kind"] for p in message["payload"]["parts"]]


def test_completed_run_saves_the_context_with_its_user_message(reasoning_chat):
    client, model = reasoning_chat
    thread_id = create_thread(client)
    model.failures = 1
    [before] = send(client, thread_id, "How did my long run go?", "failed")
    client.post(f"/api/threads/{thread_id}/retry")
    first = wait_for_status(client, thread_id)["messages"]
    # The prompt and its timestamp stay as saved before the run; the snapshot is added after them.
    assert first[0]["sequence"] == before["sequence"] == 1
    assert first[0]["payload"]["parts"][0] == before["payload"]["parts"][0]
    assert kinds(before) == ["user-prompt"]
    assert kinds(first[0]) == ["user-prompt", "instruction-baseline"]
    assert [m["sequence"] for m in first] == list(range(1, len(first) + 1))

    second = send(client, thread_id, "And what about tomorrow?")
    assert second[: len(first)] == first
    assert kinds(second[len(first)]) == ["user-prompt", "instruction-delta"]


def test_retried_message_keeps_the_time_it_was_sent(reasoning_chat):
    client, model = reasoning_chat
    thread_id = create_thread(client)

    def shown_time(message):
        """As the thread view reads it: the message's own time before its first part's."""
        payload = message["payload"]
        return payload["timestamp"] or payload["parts"][0]["timestamp"]

    model.failures = 1
    [sent] = send(client, thread_id, "How did my long run go?", "failed")
    client.post(f"/api/threads/{thread_id}/retry")
    retried = wait_for_status(client, thread_id)["messages"][0]
    assert shown_time(retried) == shown_time(sent)
    # The run adds its own fields to the message and replaces nothing that was saved with it.
    changed = {k for k, v in sent["payload"].items() if retried["payload"][k] != v}
    assert changed == {"parts", "instructions", "run_id", "conversation_id"}
    assert all(sent["payload"][k] is None for k in changed - {"parts"})


def test_completed_run_saves_everything_the_library_records(tmp_path, monkeypatch):
    """Not only context: with a `thinking` setting the library records that too, and reads it back."""
    monkeypatch.setattr(
        training_agent, "CHAT_MODEL_SETTINGS", CHAT_MODEL_SETTINGS | {"thinking": "high"}
    )
    with chat(ReasoningModel(), tmp_path / "chat.sqlite3") as client:
        thread_id = create_thread(client)
        first = send(client, thread_id, "How did my long run go?")
        assert set(kinds(first[0])) == {
            "user-prompt",
            "instruction-baseline",
            "model-settings-delta",
        }
        second = send(client, thread_id, "And what about tomorrow?")
        assert "model-settings-delta" not in kinds(second[len(first)])


def test_each_request_extends_the_previous_one(reasoning_chat):
    from test_memory_api import goal, recorded

    client, model = reasoning_chat
    thread_id = create_thread(client)
    send(client, thread_id, "How did my long run go?")
    recorded(client, goal("Finish a trail marathon"))
    send(client, thread_id, "And what about tomorrow?")
    send(client, thread_id, "Thanks")

    instructions, requests = zip(*model.requests, strict=True)
    assert len(requests) == 4 and len(set(instructions)) == 1
    for earlier, later in zip(requests, requests[1:], strict=False):
        assert later[: len(earlier)] == earlier
    added = [later[len(earlier) :] for earlier, later in zip(requests, requests[1:], strict=False)]
    # Within a run only the call and its result are added; reasoning is replayed from then on.
    assert [kind for kind, _ in added[0]] == ["thinking", "tool-call", "tool-return"]
    # Later messages add the last answer, the new message and only the blocks that changed.
    for parts, answer, prompt, changed in [
        (
            added[1],
            "Answer 2",
            "And what about tomorrow?",
            {"current-turn", "constraints-and-goals"},
        ),
        (added[2], "Answer 3", "Thanks", {"current-turn"}),
    ]:
        assert [kind for kind, _ in parts[:3]] == ["thinking", "text", "user-prompt"]
        assert [content for _, content in parts[1:3]] == [answer, prompt]
        updates = "".join(content for _, content in parts[3:])
        assert {name for name in BLOCK_NAMES if f'id="agent:{name}"' in updates} == changed
    assert "Finish a trail marathon" in added[1][-1][1] + added[1][-2][1]


def test_failed_run_saves_nothing_and_its_retry_sends_the_same_request(reasoning_chat):
    client, model = reasoning_chat
    thread_id = create_thread(client)
    saved = send(client, thread_id, "How did my long run go?")
    model.failures = 1
    failed = send(client, thread_id, "And what about tomorrow?", "failed")
    assert failed[: len(saved)] == saved
    [prompt] = failed[len(saved) :]
    assert kinds(prompt) == ["user-prompt"]
    client.post(f"/api/threads/{thread_id}/retry")
    retried = wait_for_status(client, thread_id)["messages"]
    assert retried[: len(saved)] == saved
    assert retried[len(saved)]["payload"]["parts"][0] == prompt["payload"]["parts"][0]

    (first_instructions, first), (retry_instructions, retry) = model.requests[-2:]
    assert first_instructions == retry_instructions
    # Only the clock in the update differs, because the retry is an hour later.
    assert [kind for kind, _ in first] == [kind for kind, _ in retry]
    assert first[:-1] == retry[:-1]
    assert "T10:00:00" in first[-1][1] and "T11:00:00" in retry[-1][1]


def test_moving_the_history_start_restarts_the_context(tmp_path, hourly_clock):
    from test_memory_api import observation, recorded

    model = ReasoningModel()
    limits = MemoryLimits(history_budget=12_000)
    with chat(model, tmp_path / "chat.sqlite3", limits=limits) as client:
        entry = recorded(client, observation("Tired legs"))
        thread_id = create_thread(client)
        send(client, thread_id, "Question 1 " + "x" * 5000)
        # Forgetting makes the second message take the snapshot, so that the cut keeps its turn.
        client.request("DELETE", f"/api/memory/{entry['id']}", json={"expected_revision": 1})
        sent = []
        for n in range(2, 20):
            send(client, thread_id, f"Question {n}")
            sent.append(model.requests[-1])
            if not sent[-1][1][0][1].startswith("Question 1 "):
                break
        assert_restarted(sent[0])
        for earlier, later in zip(sent[:-2], sent[1:-1], strict=True):
            assert_extends(earlier, later)
        assert len(sent) > 2 and sent[-1][1][0] == ("user-prompt", "Question 2")
        assert_restarted(sent[-1])
        send(client, thread_id, "Next")
        assert_extends(sent[-1], model.requests[-1])


def test_thread_detail_reports_where_the_sent_history_starts(tmp_path):
    model = ReasoningModel()
    limits = MemoryLimits(history_budget=12_000)
    with chat(model, tmp_path / "chat.sqlite3", limits=limits) as client:
        short, long = create_thread(client), create_thread(client)
        send(client, short, "Hello")
        for n in range(1, 20):
            send(client, long, f"Question {n} " + "x" * 2000)
            detail = client.get(f"/api/threads/{long}").json()
            first_sent = model.requests[-1][1][0][1]
            if not first_sent.startswith("Question 1 "):
                break
            assert "history_start_sequence" not in detail
        start = detail["history_start_sequence"]
        [message] = [m for m in detail["messages"] if m["sequence"] == start]
        assert message["payload"]["parts"][0]["content"] == first_sent
        assert detail["messages"][0]["sequence"] == 1 < start  # Earlier ones stay visible.
        assert "history_start_sequence" not in client.get(f"/api/threads/{short}").json()
        assert not any("history_start_sequence" in t for t in client.get("/api/threads").json())


def test_thread_continues_after_its_instructions_or_tools_change(tmp_path, hourly_clock):
    """The app leaves both to the library, which also recovers when a provider rejects the replayed
    reasoning: `test_rejected_reasoning_is_dropped_and_later_requests_are_not_rejected`."""

    def list_activities(days: int) -> str:
        """Fictional activities."""
        return "None"

    def get_wellness(day: str) -> str:
        """Fictional wellness."""
        return "None"

    path = tmp_path / "chat.sqlite3"
    model = ReasoningModel()

    def reasoning(request):
        return [content for kind, content in request[1] if kind == "thinking"]

    with chat(model, path, toolsets=[FunctionToolset([list_activities])]) as client:
        thread_id = create_thread(client)
        send(client, thread_id, "One")
    server = FunctionToolset([list_activities])
    with chat(model, path, toolsets=[server]) as client:
        # A new process with the same instructions and tools, then one more tool on the tool server.
        send(client, thread_id, "Two")
        assert_extends(*model.requests[-2:])
        server.add_function(get_wellness)
        messages = send(client, thread_id, "Three")
        assert_extends(*model.requests[-2:])
        assert kinds(messages[-2]) == ["user-prompt", "instruction-delta"]
    with chat(model, path, "Coach kindly.", [server]) as client:
        messages = send(client, thread_id, "Four")
        # The library takes a new snapshot by itself: the context is sent in full, without updates.
        assert kinds(messages[-2]) == ["user-prompt", "instruction-baseline"]
        instructions, parts = model.requests[-1]
        assert "Coach kindly." in instructions
        assert set(block_values([], instructions)) == set(BLOCK_NAMES)
        assert not any(str(content).startswith(APPENDED) for _, content in parts)
        assert reasoning(model.requests[-1])
        # The app then sees that snapshot and leaves out the reasoning before it.
        send(client, thread_id, "Five")
        assert model.requests[-1][0] == instructions
        assert reasoning(model.requests[-1]) == [f"Reasoning {len(model.requests) - 1}"]
        send(client, thread_id, "Six")
        assert_extends(*model.requests[-2:])


@pytest.mark.filterwarnings(
    "ignore::pydantic_ai.models.anthropic.AnthropicStaleThinkingBlockWarning"
)
def test_rejected_reasoning_is_dropped_and_later_requests_are_not_rejected(tmp_path):
    """Claude's answers when the tools change between two requests of a run; no network access.

    Once a response reports the dropped reasoning, the library asks for the drop up front."""
    bodies = []

    def event_stream(*blocks, stop, dropped=()):
        def events():
            usage = {"input_tokens": 1, "output_tokens": 1}
            message = {"id": "msg", "type": "message", "role": "assistant", "content": []}
            message |= {"model": "claude-fable-5-2", "stop_reason": None, "usage": usage}
            message["input_transformations"] = [
                {"type": "thinking_dropped", "path": path, "reason": "prefix_binding_mismatch"}
                for path in dropped
            ]
            yield {"type": "message_start", "message": message}
            for i, (block, *deltas) in enumerate(blocks):
                yield {"type": "content_block_start", "index": i, "content_block": block}
                for delta in deltas:
                    yield {"type": "content_block_delta", "index": i, "delta": delta}
                yield {"type": "content_block_stop", "index": i}
            yield {"type": "message_delta", "delta": {"stop_reason": stop}, "usage": usage}
            yield {"type": "message_stop"}

        text = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events())
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, text=text)

    def handle(request):
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return event_stream(
                (
                    {"type": "thinking", "thinking": "", "signature": ""},
                    {"type": "thinking_delta", "thinking": "Look it up"},
                    {"type": "signature_delta", "signature": "signed"},
                ),
                (
                    {"type": "tool_use", "id": "call-1", "name": "search_memory", "input": {}},
                    {"type": "input_json_delta", "partial_json": "{}"},
                ),
                stop="tool_use",
            )
        if "block_binding" not in bodies[-1].get("thinking", {}):
            message = (
                "messages.1.content.0: Invalid `signature` in `thinking` block. "
                "The block is bound to a different conversation."
            )
            error = {"type": "invalid_request_error", "message": message}
            return httpx2.Response(400, json={"type": "error", "error": error})
        return event_stream(
            ({"type": "text", "text": ""}, {"type": "text_delta", "text": "Rest tomorrow."}),
            stop="end_turn",
            dropped=["messages.1.content.0"],
        )

    def provider(_):
        http = httpx2.AsyncClient(transport=httpx2.MockTransport(handle))
        client = AsyncAnthropic(api_key="test", http_client=http, max_retries=0)
        return AnthropicProvider(anthropic_client=client)

    with override_allow_model_requests(True):
        model = infer_model("anthropic:claude-fable-5-2", provider_factory=provider)
        app = create_conversation_app(build_conversation_agent(model), tmp_path / "chat.sqlite3")
        with TestClient(app) as client:
            thread_id = create_thread(client)
            send(client, thread_id, "What about tomorrow?")
            detail = client.get(f"/api/threads/{thread_id}").json()
            assert last_reply(detail) == "Rest tomorrow." and "context_error" not in detail
            assert len(bodies) == 3
            send(client, thread_id, "And the day after?")
    drop = {"prefix_mismatch_behavior": "drop_block"}
    assert "signed" in json.dumps(bodies[1]["messages"])
    assert "block_binding" not in json.dumps(bodies[1])
    # The next message is sent once, although it still replays the rejected reasoning.
    assert [body["thinking"]["block_binding"] for body in bodies[2:]] == [drop, drop]
    assert "signed" in json.dumps(bodies[3]["messages"])


def test_invalid_requests_do_not_mutate_history(tmp_path):
    with TestClient(
        create_conversation_app(Agent(TestModel()), tmp_path / "chat.sqlite3")
    ) as client:
        thread_id = create_thread(client)
        endpoint = f"/api/threads/{thread_id}"
        for body in [{"text": " "}, {"text": 3}, [], {"text": "x" * 1000001}]:
            assert client.post(endpoint + "/messages", json=body).status_code == 400
        assert client.post(endpoint + "/messages", content="{").status_code == 400
        assert client.patch(endpoint, json={"title": ""}).status_code == 400
        assert (
            client.post("/api/threads/missing/messages", json={"text": "hello"}).status_code == 404
        )
        assert client.get(endpoint).json()["messages"] == []


def named_model(name, fail=None):
    """A model that names itself and lists the user prompts and replies it received."""

    async def respond(messages, info):
        if fail is not None and fail.is_set():
            raise RuntimeError("synthetic provider failure")
        seen = [
            part.content
            for message in messages
            for part in message.parts
            if part.part_kind in ("user-prompt", "text")
        ]
        return ModelResponse(parts=[TextPart(f"{name} saw {seen}")])

    return FunctionModel(stream_function=stream_response(respond))


def last_reply(detail):
    return detail["messages"][-1]["payload"]["parts"][-1]["content"]


def two_model_app(path, fail=None, keep=None):
    """GPT (the default, failing while `fail` is set) and Claude; `keep` lists the ids offered."""
    models = {
        "test:gpt-6.1-sol": named_model("gpt", fail),
        "test:claude-opus-5-5": named_model("claude"),
    }
    offered = {k: v for k, v in models.items() if keep is None or k in keep}
    return create_conversation_app(
        Agent(TestModel()), path, models=ModelCatalog(next(iter(offered)), offered)
    )


def test_models_endpoint_lists_selectable_models_in_order(tmp_path):
    with TestClient(two_model_app(tmp_path / "chat.sqlite3")) as client:
        assert client.get("/api/models").json() == {
            "default": "test:gpt-6.1-sol",
            "models": [
                {"id": "test:gpt-6.1-sol", "label": "gpt-6.1-sol"},
                {"id": "test:claude-opus-5-5", "label": "claude-opus-5-5"},
            ],
        }


def test_thread_model_defaults_then_remembers_the_choice(tmp_path):
    path = tmp_path / "chat.sqlite3"
    with TestClient(two_model_app(path)) as client:
        thread_id = create_thread(client)
        assert client.get(f"/api/threads/{thread_id}").json()["model"] == "test:gpt-6.1-sol"
        response = client.post(
            f"/api/threads/{thread_id}/messages",
            json={"text": "How was my threshold session?", "model": "test:claude-opus-5-5"},
        )
        assert response.json()["model"] == "test:claude-opus-5-5"
        detail = wait_for_status(client, thread_id)
        assert last_reply(detail).startswith("claude saw")
    with TestClient(two_model_app(path)) as other_device:
        detail = other_device.get(f"/api/threads/{thread_id}").json()
        assert detail["model"] == "test:claude-opus-5-5"
        assert detail["run"]["model"] == "test:claude-opus-5-5"
        # Without a model the send continues on the thread's current model.
        other_device.post(f"/api/threads/{thread_id}/messages", json={"text": "And tomorrow?"})
        assert last_reply(wait_for_status(other_device, thread_id)).startswith("claude saw")


def test_removed_model_falls_back_to_default_and_keeps_its_record(tmp_path):
    path = tmp_path / "chat.sqlite3"
    with TestClient(two_model_app(path)) as client:
        thread_id = create_thread(client)
        client.post(
            f"/api/threads/{thread_id}/messages",
            json={"text": "Plan my easy week", "model": "test:claude-opus-5-5"},
        )
        wait_for_status(client, thread_id)
    with TestClient(two_model_app(path, keep=("test:gpt-6.1-sol",))) as client:
        detail = client.get(f"/api/threads/{thread_id}").json()
        assert detail["model"] == "test:gpt-6.1-sol"
        assert detail["run"]["model"] == "test:claude-opus-5-5"


def test_switching_mid_thread_replays_history_to_the_new_model(tmp_path):
    with TestClient(two_model_app(tmp_path / "chat.sqlite3")) as client:
        thread_id = create_thread(client)
        client.post(f"/api/threads/{thread_id}/messages", json={"text": "Easy run today?"})
        first = last_reply(wait_for_status(client, thread_id))
        assert first == "gpt saw ['Easy run today?']"
        client.post(
            f"/api/threads/{thread_id}/messages",
            json={"text": "And tomorrow?", "model": "test:claude-opus-5-5"},
        )
        reply = last_reply(wait_for_status(client, thread_id))
        assert reply == f"claude saw ['Easy run today?', {first!r}, 'And tomorrow?']"


def test_failed_run_can_be_retried_on_another_model(tmp_path):
    fail = threading.Event()
    fail.set()
    with TestClient(two_model_app(tmp_path / "chat.sqlite3", fail)) as client:
        thread_id = create_thread(client)
        client.post(f"/api/threads/{thread_id}/messages", json={"text": "Intervals on Thursday?"})
        assert wait_for_status(client, thread_id, "failed")["run"]["model"] == "test:gpt-6.1-sol"
        response = client.post(
            f"/api/threads/{thread_id}/retry", json={"model": "test:claude-opus-5-5"}
        )
        assert response.status_code == 202
        assert response.json()["model"] == "test:claude-opus-5-5"
        detail = wait_for_status(client, thread_id)
        assert last_reply(detail) == "claude saw ['Intervals on Thursday?']"
        assert sum(m["payload"]["kind"] == "request" for m in detail["messages"]) == 1


def test_unknown_model_is_rejected_without_saving(tmp_path):
    fail = threading.Event()
    fail.set()
    with TestClient(two_model_app(tmp_path / "chat.sqlite3", fail)) as client:
        thread_id = create_thread(client)
        for model in ("test:missing", 42):
            response = client.post(
                f"/api/threads/{thread_id}/messages", json={"text": "Hello", "model": model}
            )
            assert response.status_code == 400
            assert response.json() == {"error": "Unknown model."}
        assert client.get(f"/api/threads/{thread_id}").json()["messages"] == []
        client.post(f"/api/threads/{thread_id}/messages", json={"text": "Hello"})
        failed = wait_for_status(client, thread_id, "failed")
        response = client.post(f"/api/threads/{thread_id}/retry", json={"model": "test:missing"})
        assert response.status_code == 400
        after = client.get(f"/api/threads/{thread_id}").json()
        assert after["run"] == failed["run"]
        assert after["messages"] == failed["messages"]
