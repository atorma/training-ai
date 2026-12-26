"""Reading the chat's context blocks and prepared turns in tests."""

import json
import re

BLOCK = re.compile(r'<pyai:context id="agent:([a-z-]+)">\n(.*?)\n</pyai:context>', re.DOTALL)
DIFF = re.compile(r'<pyai:context_diff id="agent:([a-z-]+)">')


# How a function model receives context appended after a user message.
APPENDED = "<system><pyai:"


def user_prompts(messages):
    """The contents of all user prompts in a request, without appended context."""
    return [
        p.content
        for m in messages
        for p in m.parts
        if p.part_kind == "user-prompt" and not str(p.content).startswith(APPENDED)
    ]


def block_values(messages, instructions):
    """Each block's current value in a request: the instructions, then any appended change.

    Only the plan pointer has several lines, so only it may be appended as a diff."""
    texts = [
        instructions,
        *(str(p.content) for m in messages if m.kind == "request" for p in m.parts),
    ]
    diffs = {name for text in texts for name in DIFF.findall(text)}
    assert diffs <= {"current-plan"}, f"Blocks sent as a diff: {diffs}"
    return {name: value for text in texts for name, value in BLOCK.findall(text)}


def current_context(messages, instructions):
    """The latest value of every block as one text: what the model must go by."""
    return "\n".join(block_values(messages, instructions).values())


def memory_context(messages, instructions):
    """The memory blocks and retry context of a request, combined as one selection."""
    blocks = block_values(messages, instructions)
    _, _, retry = blocks["current-turn"].partition("RETRY CONTEXT (JSON data): ")
    retry = json.loads(retry) if retry else {}
    entries = list(retry.get("entries", []))
    for name in (
        "constraints-and-goals",
        "earlier-observations",
        "todays-observations",
        "referenced-memories",
    ):
        entries += json.loads(blocks[name])["entries"]
    return {
        "entries": entries,
        "receipts": retry.get("receipts", []),
        "withdrawals": json.loads(blocks["withdrawn-memories"])["withdrawals"],
    }


def observations(prepared):
    return prepared.earlier_observations.entries + prepared.todays_observations.entries


def combined(prepared):
    """All pools of a prepared turn as one projection, in selection order."""
    return {
        "entries": prepared.required.entries
        + prepared.receipt_targets.entries
        + observations(prepared)
        + prepared.history.entries,
        "receipts": prepared.receipts,
        "withdrawals": prepared.receipt_targets.withdrawals + prepared.history.withdrawals,
    }
