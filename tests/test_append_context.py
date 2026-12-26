"""pydantic-ai behaviour that append-only chat relies on, checked against the pinned version.

Every run here has the application's shape: the user message is the last item of the history, and
the history has been through JSON, as saved messages have."""

import asyncio
import json

import httpx2
import pytest
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI
from pydantic_ai import Agent, RunContext
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    InstructionBaselinePart,
    InstructionDeltaPart,
    ModelMessagesTypeAdapter,
    ModelRequest,
    UserPromptPart,
)
from pydantic_ai.models import infer_model, override_allow_model_requests
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.providers.openai import OpenAIProvider

from training_ai.training_agent import CHAT_MODEL_SETTINGS

GOALS = "\n".join(f"- Fictional goal {n}: finish race number {n}" for n in range(1, 13))
CORRECTED_GOALS = GOALS.replace("goal 5: finish", "goal 5: win")
STATE_PARTS = (InstructionBaselinePart, InstructionDeltaPart)
CLOCK = '<pyai:context id="agent:current-turn">\nThe time is {}.\n</pyai:context>'


def context(clock, goals=GOALS):
    return {"current-turn": f"The time is {clock}.", "constraints-and-goals": goals}


def append_agent(model, **settings):
    """The chat's model settings, fixed instructions and two append blocks set by the run's deps."""
    agent = Agent(
        model,
        deps_type=dict,
        instructions="Fixed rules.",
        model_settings=CHAT_MODEL_SETTINGS | settings,
    )

    @agent.instructions(name="current-turn", on_change="append")
    def current_turn(ctx: RunContext[dict]) -> str:
        return ctx.deps["current-turn"]

    @agent.instructions(name="constraints-and-goals", on_change="append")
    def constraints_and_goals(ctx: RunContext[dict]) -> str:
        return ctx.deps["constraints-and-goals"]

    return agent


class Thread:
    """A conversation whose model records each request as (instructions, later texts)."""

    def __init__(self):
        self.requests = []
        self.history = []
        self.agent = append_agent(FunctionModel(stream_function=self.respond))

    async def respond(self, messages, info):
        texts = [str(p.content) for m in messages for p in m.parts]
        self.requests.append((info.instructions, texts))
        yield f"Answer {len(self.requests)}"

    def send(self, text, deps):
        self.history = asyncio.run(run_turn(self.agent, self.history, text, deps))
        return self.requests[-1]

    def state_kinds(self):
        """The library's own parts in each saved message that has any, by message index."""
        kinds = {
            i: [p.part_kind for p in m.parts if isinstance(p, STATE_PARTS)]
            for i, m in enumerate(self.history)
        }
        return {i: k for i, k in kinds.items() if k}

    def drop(self, part_type, message_indexes):
        for i in message_indexes:
            message = self.history[i]
            message.parts = [p for p in message.parts if not isinstance(p, part_type)]


async def run_turn(agent, history, text, deps):
    prompt = ModelRequest(parts=[UserPromptPart(text)])
    async with agent.run_stream(message_history=[*history, prompt], deps=deps) as result:
        await result.get_output()
    return ModelMessagesTypeAdapter.validate_json(
        ModelMessagesTypeAdapter.dump_json(result.all_messages())
    )


def test_changed_block_is_appended_and_the_instructions_keep_its_first_value():
    thread = Thread()
    first, _ = thread.send("One", context("08:00"))
    assert first.startswith("Fixed rules.")
    assert "The time is 08:00." in first and GOALS in first
    # The snapshot is recorded on the user message, which the application saved before the run.
    assert thread.state_kinds() == {0: ["instruction-baseline"]}

    second, texts = thread.send("Two", context("09:00"))
    assert second == first
    assert texts[:3] == ["One", "Answer 1", "Two"]
    assert len(texts) == 4 and "The time is 09:00." in texts[3]  # The unchanged goals are absent.
    assert thread.state_kinds() == {0: ["instruction-baseline"], 2: ["instruction-delta"]}

    third, later = thread.send("Three", context("09:00"))
    assert third == first
    assert later == [*texts, "Answer 2", "Three"]


def test_changed_one_line_block_is_appended_in_full():
    """Why the chat's memory blocks stay on one line: the model never has to apply a diff."""
    goals = [{"id": n, "statement": f"Fictional goal {n}"} for n in range(12)]
    thread = Thread()
    thread.send("One", context("08:00", json.dumps({"entries": goals})))
    goals[5]["statement"] = "Corrected fictional goal"
    corrected = json.dumps({"entries": goals})
    _, texts = thread.send("Two", context("08:00", corrected))
    assert corrected in texts[-1] and "context_diff" not in texts[-1]


def test_latest_of_two_snapshots_is_continued():
    thread = Thread()
    thread.send("One", context("08:00"))
    thread.send("Two", context("09:00"))
    old_snapshot = [p for p in thread.history[0].parts if isinstance(p, InstructionBaselinePart)]
    thread.drop(InstructionBaselinePart, [0])
    restarted, _ = thread.send("Three", context("10:00"))
    # Saved rows keep every snapshot; only loading for a run leaves the older ones out.
    thread.history[0].parts = [*thread.history[0].parts, *old_snapshot]
    assert thread.state_kinds() == {
        0: ["instruction-baseline"],
        2: ["instruction-delta"],
        4: ["instruction-baseline"],
    }

    instructions, texts = thread.send("Four", context("11:00"))
    assert instructions == restarted and "The time is 10:00." in instructions
    assert texts[:-1] == ["One", "Answer 1", "Two", "Answer 2", "Three", "Answer 3", "Four"]
    assert "The time is 11:00." in texts[-1]
    assert thread.state_kinds()[6] == ["instruction-delta"]


def test_history_without_a_snapshot_takes_a_new_one_and_ignores_older_changes():
    thread = Thread()
    thread.send("One", context("08:00"))
    thread.send("Two", context("09:00"))
    thread.drop(InstructionBaselinePart, [0])
    assert thread.state_kinds() == {2: ["instruction-delta"]}

    instructions, texts = thread.send("Three", context("10:00", CORRECTED_GOALS))
    assert "The time is 10:00." in instructions and CORRECTED_GOALS in instructions
    assert texts == ["One", "Answer 1", "Two", "Answer 2", "Three"]
    assert thread.state_kinds()[4] == ["instruction-baseline"]


def mapped_requests(model_id, **settings):
    """Three turns as (prefix texts, [(role, text), ...]) of the provider's request bodies.

    The bodies are captured in-process; nothing leaves the test."""
    thread, turns = Thread(), []
    for text, deps in [
        ("One", context("08:00")),
        ("Two", context("09:00", CORRECTED_GOALS)),
        ("Three", context("10:00", CORRECTED_GOALS)),
    ]:
        turns.append((thread.history, text, deps))
        thread.send(text, deps)
    bodies = []

    def handle(request):
        bodies.append(json.loads(request.content))
        error = {"type": "invalid_request_error", "message": "captured"}
        return httpx2.Response(400, json={"type": "error", "error": error})

    http = httpx2.AsyncClient(transport=httpx2.MockTransport(handle))
    options = {"api_key": "test", "http_client": http, "max_retries": 0}

    def provider(name):
        if name == "anthropic":
            return AnthropicProvider(anthropic_client=AsyncAnthropic(**options))
        return OpenAIProvider(openai_client=AsyncOpenAI(**options))

    async def capture():
        agent = append_agent(infer_model(model_id, provider_factory=provider), **settings)
        for history, text, deps in turns:
            with pytest.raises(ModelHTTPError):
                await run_turn(agent, history, text, deps)

    with override_allow_model_requests(True):
        asyncio.run(capture())
    assert len(bodies) == len(turns)
    return [split_prefix(body) for body in bodies]


def split_prefix(body):
    """A request body's text before the first user message, and its (role, text) messages after."""
    messages = [(m["role"], flat(m["content"])) for m in body.get("messages") or body["input"]]
    start = messages.index(("user", "One"))
    system = [block["text"] for block in body.get("system", [])]
    return system + [text for _, text in messages[:start]], messages[start:]


def flat(content):
    """Text of a message's content, which providers accept as a string or as text blocks."""
    return content if isinstance(content, str) else "".join(block["text"] for block in content)


@pytest.mark.parametrize(
    "model_id,change_role,change_frame",
    [
        # No system role after the first user message: tagged user text, explained in the prefix.
        ("openai:gpt-6.1-sol", "user", "<system verified>{}</system>"),
        ("openai:gpt-6.2-sol", "system", "{}"),
        ("openai:gpt-6.3-astra", "system", "{}"),
        ("anthropic:claude-opus-5-5", "system", "{}"),
        ("anthropic:claude-fable-5-2", "system", "{}"),
    ],
)
def test_changed_blocks_are_mapped_after_the_user_message(model_id, change_role, change_frame):
    requests = mapped_requests(model_id)
    prefixes, conversations = zip(*requests, strict=True)

    # The first values stay in the prefix, each in an element named after its block.
    assert prefixes[0] == prefixes[1] == prefixes[2]
    assert "Fixed rules." in prefixes[0] and CLOCK.format("08:00") in prefixes[0]
    assert f'<pyai:context id="agent:constraints-and-goals">\n{GOALS}' in prefixes[0][-1]
    assert any("<system verified>" in text for text in prefixes[0]) == (change_role == "user")

    # Each request extends the previous one, and changes follow the user message they came with.
    first, second, third = conversations
    assert first == [("user", "One")]
    assert second[:3] == [*first, ("assistant", "Answer 1"), ("user", "Two")]
    assert third[: len(second)] == second
    assert {role for role, _ in second[3:]} == {change_role}
    changes = "".join(text for _, text in second[3:])
    assert change_frame.format(CLOCK.format("09:00")) in changes
    # A small change to a long block is a diff against the value the model last received.
    assert '<pyai:context_diff id="agent:constraints-and-goals">' in changes
    assert "-- Fictional goal 5: finish" in changes and "+- Fictional goal 5: win" in changes
    assert "goal 12" not in changes
    # The third turn changes the clock only.
    added = "".join(text for _, text in third[len(second) :])
    assert CLOCK.format("10:00") in added and "constraints-and-goals" not in added


def test_default_announcement_rewrites_the_prefix_at_the_first_change():
    """Why the chat's model settings have `framing_announcement="always"`."""
    requests = mapped_requests("openai:gpt-6.1-sol", framing_announcement="when_needed")
    prefixes = [prefix for prefix, _ in requests]
    assert prefixes[1][1:] == prefixes[0] and "<system verified>" in prefixes[1][0]
    assert prefixes[2] == prefixes[1]
