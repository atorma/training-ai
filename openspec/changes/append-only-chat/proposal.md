# Proposal

## Why

Some models, `anthropic:claude-fable-5-2` among them, reject a request when anything before a
replayed reasoning block has changed since that block was produced. The chat changes its
instructions on every model request (clock, plan pointer, memory context) and re-selects the
history window on every message, so these models fail after the first tool call and on every
second message of a thread. The same rewriting also defeats prompt caching.

## What Changes

- Model requests within a thread become append-only: the fixed instructions stay identical, and
  the changing context (date and time, plan pointer, shared memory) is sent as updates appended
  to the conversation when it changes.
- The date and time are read once per run instead of once per model request.
- The memory context is delivered as separate blocks (constraints and goals, earlier
  observations, today's observations, entries referenced by the thread, withdrawal notices), so
  a change to one block does not re-send the others. What a thread recorded itself is not sent
  to it again.
- The history window stops moving on every message. The default budget rises from 64,000 to
  200,000 characters; when a thread fills it, the window start moves forward once, to about half
  the budget, and is stored.
- The thread view shows a marker where the sent history starts, with a hint to start a new
  conversation.
- Events that must change earlier content (a window cut, forgetting a memory, a turn that
  carried attachments, changed instructions or tools) restart the thread's context on its next
  message: a fresh context snapshot, and earlier reasoning is no longer replayed.
- After a memory is forgotten, threads stop sending its text from their next message on.
- pydantic-ai is upgraded from 2.55 to 2.83, which provides append-on-change instructions and
  an automatic retry when a provider rejects replayed reasoning.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `conversations`: append-only model requests and context restarts; the history budget, the
  stored window start and its marker in the thread view.
- `training-assistant`: date and time are fixed for a run and delivered as context updates.
- `shared-memory`: memory context as separately updated blocks; entries closed or ended
  elsewhere stay visible with their final status; forgetting restarts thread context; the
  history budget default.

## Impact

- **Code**: turn preparation, agent instructions, run saving, thread detail API and the thread
  view. One additive migration adds two columns to `threads`.
- **Dependencies**: pydantic-ai 2.55 → 2.83, which brings new major versions of the provider
  SDKs.
- **Preserved**: every existing thread, message, memory entry and attachment. Existing threads
  need no data migration; they take their first context snapshot on their next message, and
  their earlier reasoning is not replayed from then on. Transcripts stay unchanged.
- **Out of scope**: summarising or compacting dropped turns; removing forgotten text from saved
  thread messages; cache lifetime settings; per-model instructions.
- **Needs explicit approval**: a live check against a paid model
  (`anthropic:claude-fable-5-2`) before the change is considered verified, and deployment.
