"""A fingerprint of what every request of a thread starts with: fixed instructions and tools."""

import hashlib
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any, cast

from pydantic_ai import RunContext
from pydantic_ai.models import Model
from pydantic_ai.toolsets import AbstractToolset
from pydantic_ai.usage import RunUsage


@asynccontextmanager
async def open_toolsets(toolsets: Sequence[AbstractToolset[Any]]) -> AsyncIterator[None]:
    """Keep the tool servers connected across the fingerprint and the run.

    A toolset forgets its tool list when its last user leaves, so without this the run would
    connect and list the tools again."""
    async with AsyncExitStack() as stack:
        for toolset in toolsets:
            await stack.enter_async_context(toolset)
        yield


async def context_fingerprint(
    instructions: Sequence[str],
    toolsets: Sequence[AbstractToolset[Any]],
    model: Model | str | None,
) -> str:
    """SHA-256 of the fixed instructions and every tool's name, description and parameters."""
    # Tools are listed for a run; none of the chat's depend on its deps or model.
    ctx = RunContext(deps=None, model=cast(Model, model), usage=RunUsage())
    tools = [
        tool.tool_def for toolset in toolsets for tool in (await toolset.get_tools(ctx)).values()
    ]
    described = {
        "instructions": list(instructions),
        "tools": [
            (tool.name, tool.description, tool.parameters_json_schema)
            for tool in sorted(tools, key=lambda tool: tool.name)
        ],
    }
    return hashlib.sha256(json.dumps(described, sort_keys=True).encode()).hexdigest()
