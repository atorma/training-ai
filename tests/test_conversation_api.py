import asyncio
import json
import threading
import time
from pathlib import Path

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, is_retry
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.test import TestModel
from starlette.testclient import TestClient

from training_ai.conversation_api import create_conversation_app
from training_ai.conversation_store import ConversationStore
from training_ai.model_catalog import ModelCatalog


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
        requests.append(messages)
        return ModelResponse(parts=[TextPart("Rest tomorrow.")])

    agent = Agent(FunctionModel(stream_function=stream_response(respond)))
    with TestClient(create_conversation_app(agent, path)) as client:
        endpoint = f"/api/threads/{thread_id}"
        assert [m["payload"] for m in client.get(endpoint).json()["messages"]] == saved
        client.post(endpoint + "/messages", json={"text": "And tomorrow?"})
        detail = wait_for_status(client, thread_id)
    assert last_reply(detail) == "Rest tomorrow."
    assert [m["payload"] for m in detail["messages"][: len(saved)]] == saved

    parts = [part for message in requests[0] for part in message.parts]
    prompts = [p.content for p in parts if p.part_kind == "user-prompt"]
    assert prompts == [prompt, "And tomorrow?"]
    assert [p.signature for p in parts if p.part_kind == "thinking"] == [
        "fictional-signature-1",
        "fictional-signature-2",
    ]
    calls = [p.tool_call_id for p in parts if p.part_kind == "tool-call"]
    results = [p for p in parts if p.part_kind == "tool-return"]
    assert calls == [p.tool_call_id for p in results]
    # One call failed validation and one was rejected by the tool; the third succeeded.
    assert [is_retry(p) for p in results] == [True, True, False]
    assert "valid date" in str(results[0].content) and "try the next one" in results[1].content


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
