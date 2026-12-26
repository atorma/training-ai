from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Any

from pydantic_ai import Agent
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.models import Model
from pydantic_ai.settings import ModelSettings
from pydantic_ai.toolsets import AbstractToolset

from training_ai.config import Config
from training_ai.context_blocks import CONTEXT_INSTRUCTIONS, add_context_blocks
from training_ai.memory_tools import (
    MEMORY_READ_INSTRUCTIONS,
    MEMORY_WRITE_INSTRUCTIONS,
    add_conversation_memory,
)
from training_ai.plan_tools import (
    PLAN_READ_INSTRUCTIONS,
    PLAN_WRITE_INSTRUCTIONS,
    add_plan_tools,
)

BASE_INSTRUCTIONS = (
    "You are a training assistant. You can access the user's training data through MCP tools. "
    "If the question needs data you do not have, say so and suggest what you can provide. "
    "When getting activities or wellness for a date range, do not get more than 14 days worth "
    "data. If user request can be satisfied with one date, do so."
)

# Models without a system role inside the conversation get appended context as tagged text. With
# "always" the tag is explained from the first request; by default the explanation is added at the
# first change, which rewrites the start of the request. Other models are not affected.
CHAT_MODEL_SETTINGS = ModelSettings(cache=True, framing_announcement="always")


def build_conversation_agent(
    model: Model | str,
    base_instructions: str = BASE_INSTRUCTIONS,
    toolsets: Sequence[AbstractToolset[Any]] = (),
) -> Agent[Any, str]:
    """The chat agent: fixed instructions, then the context blocks prepared for each run."""
    agent: Agent[Any, str] = Agent(
        model,
        # Literal text only: the library places function results after the context blocks and
        # the cache points, even when they never change.
        instructions=[
            base_instructions,
            PLAN_READ_INSTRUCTIONS + PLAN_WRITE_INSTRUCTIONS,
            MEMORY_READ_INSTRUCTIONS + MEMORY_WRITE_INSTRUCTIONS,
            CONTEXT_INSTRUCTIONS,
        ],
        toolsets=toolsets,
        model_settings=CHAT_MODEL_SETTINGS,
    )
    add_plan_tools(agent)
    add_conversation_memory(agent)
    add_context_blocks(agent)
    return agent


def create_conversation_agent(config: Config) -> Agent[Any, str]:
    mcp_server = MCPToolset(
        config.mcp_server_url,
        headers=config.mcp_headers(),
        id="training-data",
    )
    base_instructions = os.getenv("BASE_INSTRUCTIONS", BASE_INSTRUCTIONS)
    return build_conversation_agent(config.model, base_instructions, [mcp_server])
