# Design

## Context

See proposal.md for the motivation. The facts that shape the approach:

- pydantic-ai 2.55 re-renders every `@agent.instructions` function on each model request. The
  clock function returns the time to the second, so the system prompt differs between the two
  requests of a single tool call.
- Turn preparation rebuilds the memory context for every message and puts it in the
  instructions. It also re-selects the newest turns that fit the history budget, so a thread
  over the budget loses its oldest turn on each message.
- A turn's attachments are sent as bytes in that turn and as placeholders afterwards, which
  edits an earlier message.
- The user message is saved before the run and passed as the last item of the history. After the
  run, only `new_messages()` is saved. Failed runs save nothing.
- pydantic-ai 2.83 adds `on_change='append'` for named instruction blocks. A block's first value
  stays in the system prompt; later values are appended to the history as system messages. The
  library records a snapshot part (the block values and a digest of the fixed text) and change
  parts inside the request messages, and reads them back from the history on the next run.

An offline spike against a fake provider endpoint (no API calls) established:

- The snapshot and change parts are attached to the last request of the history, which is the
  already-saved user message. Saving only `new_messages()` loses them and the system prompt is
  rewritten every turn. Saving that message as the run returns it makes turns append-only.
- When the history holds no snapshot, the library takes a new one at the current message with
  current values. Change parts older than the snapshot are not sent.
- 2.83 retries a rejected request for `claude-fable-5-2` with the provider's option to drop
  mismatched reasoning. The accepted response reports each dropped block, the library saves that
  report with the response, and it asks for the drop up front on the thread's later requests: one
  rejected request per change, not one per message. With reasoning stripped from the turns before the
  snapshot, no request was rejected.
- With `cache: True`, cache points sit after the tools, after the fixed text and after the
  appended blocks, and the message history is cached automatically.

Task group 2 added, checked offline for the deployed models and `gpt-6.1-sol`:

- A changed block is sent as a line-by-line diff against its previous value when the diff is shorter
  than the full text, and in full otherwise. The library has no setting for this.
- The deployed models receive changes as system messages. `gpt-6.1-sol` has no system role inside
  the conversation, so it receives them as tagged user text, and by default the library adds an
  explanation of the tag to the start of the instructions at the first change.

## Goals / Non-Goals

**Goals:**

- No model-specific code in the app: the same request shape serves every configured model.
- The library owns the bookkeeping of what a thread has been told; the app stores only what the
  library cannot know.
- Every edit to earlier content happens at one well-defined point, a context restart.

**Non-Goals:**

- Summarising dropped turns.
- Scrubbing forgotten text from saved messages.
- Choosing cache lifetimes.

## Decisions

### Context as named append blocks

The fixed part of the instructions is the base instructions plus the memory read and write
instructions. Everything that varies becomes a named block registered with
`on_change='append'`:

| Block | Content | Changes |
| --- | --- | --- |
| `current-turn` | Date and time, the message's source date and time zone, retry receipts | Every run |
| `current-plan` | Plan pointer | About daily, or after a plan edit |
| `constraints-and-goals` | Applicable constraints and open goals | Rarely |
| `earlier-observations` | Recent observations recorded before today | About daily |
| `todays-observations` | Observations recorded today, outside this thread's sent turns | When another thread records one |
| `referenced-memories` | Current revisions of other entries the thread knows | Rarely |
| `withdrawn-memories` | Content-free notices for forgotten entries | Rarely |

The names are descriptive because the model sees them: the library wraps each block in an
element that carries the name. A name is also the block's identity. Renaming one later makes the
library treat it as a new block and take a new snapshot, so the names are chosen once.

All block values are computed once, when the run starts, and carried in the run's dependencies.
The instruction functions only return those values, so nothing changes between the requests of
a run. An entry appears in at most one block, as today.

Alternatives considered:

- Per-turn context written by the app as system messages: the same idea, with bookkeeping the
  library already provides.
- Memory and plans as tools only: the assistant would have to decide to look, and would guess
  more often.
- Sending the provider's "drop mismatched reasoning" option on every request: model-specific,
  and loses reasoning on every turn.

### Observations split by recording day

A changed memory block is appended in full (see Memory blocks are one line of JSON) and its earlier
copies stay in the history. Observations are
by far the most frequently recorded kind of memory: not on most messages, but often within a
conversation. A single observations block of up to 4,000 characters would be appended again each
time, and its stale copies would take up the history window.

So observations are split by the day their current revision was recorded, in `TIMEZONE`:

- `earlier-observations` holds those recorded before the run's today. Within a day it changes only
  when an older observation is corrected.
- `todays-observations` holds those recorded today, except those this thread recorded and whose
  current revision a tool result that is still sent shows.

`referenced-memories` leaves out entries by the same rule. Without it, each observation the thread
records would enter `referenced-memories` through the history lookup and re-send that block.

The rule looks for the entry's ID and revision in the tool results, not only for the message that
recorded it. A failed attempt's memory writes are kept but its tool calls are not saved, so when the
retry answers without calling the tool again, the transcript does not show the entry. The ID alone
is not enough either: the transcript may show an earlier revision.

An entry recorded elsewhere stays in its block even when a tool result shows it. Leaving it out
would change the block, and so re-send it, each time the assistant looks one up.

`constraints-and-goals` is always complete, including goals and constraints the thread recorded
itself. It is small and changes rarely.

Each of the two observation blocks is limited by `MEMORY_OBSERVATION_BUDGET` on its own. A shared
limit would shrink `earlier-observations` as `todays-observations` grows, and so re-send it during
the day.

Alternatives considered: freezing observations until the next restart, which would hide what
was said in another thread the same day; and only lowering the budget, which keeps the re-send
on every message.

### Memory blocks are one line of JSON

Each memory block keeps today's format: compact JSON on a single line, with all fields. A
change to a single line makes the diff hold both the old and the new line, so it is always longer
than the full text and the library sends the full text. The model always has a complete current
block and never has to apply a diff to an earlier one. Entries also keep the shape the memory
tools return, so the model can match IDs and revisions.

Line breaks between entries, or indented JSON, would turn on diffs without any error, so a test
guards the format.

The plan pointer is plain text over several lines and may arrive as a diff. The diff shows the
changed lines in full but leaves out lines that still apply, such as the active programmes, and the
library does not explain it. So the fixed instructions name both elements: `pyai:context` replaces
the block, and `pyai:context_diff` is a unified diff against the block's previous version, where
lines it does not show are unchanged. A test sends a real pointer diff and checks that the
instructions explain that element.

`current-turn` also has several lines, but no diff of it was seen. Its first two lines change with
every message, and a failed attempt saves nothing, so a retry is compared with the last completed
message and not with the attempt before it.

Alternatives considered:

- One JSON object per line: about a quarter fewer characters on a day with six observations from
  other threads, small against the history budget. The model would have to combine the block with
  every later diff, which is acceptable for the short plan pointer but not for every memory.
- Plain text lines: about 5% smaller than JSON, and a different shape from the memory tools' results.
- Leaving out empty fields: smaller, but a change to the format this change does not need.

### Text in a block cannot open or close one

The library puts a block's text in its element as written. Plan titles come from extracted
documents, and memories can quote them, so such text could close its block and open one that
replaces another. `context_blocks` therefore writes the `<` that starts a `pyai:` or `system` tag,
opening or closing, as `\u003c` in every block. Any other `<` stays, as in "HR < 140". In a memory
block that is a JSON escape, so the block holds the same value as the memory tools return.

Alternative: the library's `neutralize_tags`, which writes `&lt;`. In a memory block that would
change the value, and it leaves a tag name that is followed by a JSON quote or escape.

### The tag explanation is always sent

The chat sets the model setting `framing_announcement="always"`. A model without a system role inside
the conversation then gets the explanation of the tag from the first request, instead of having the
start of its instructions rewritten at the first change. The setting is the same for every model: the
requests of the four deployed models are identical with and without it.

### The run's user message is saved as returned

When a run completes, the app saves every message from the run's user message on, taken from
`all_messages()`: the existing row at the user message's sequence is updated and the rest are
inserted, in one transaction. The update only adds the library's parts and its fields for the
request; the user's text and timestamp are unchanged. The library's own timestamp for the request is
left out: it is the time of the run that completed, which for a retry is later than the message.
Attachment bytes are removed first, as today.

Alternative: pass the prompt as `user_prompt` so that it is part of `new_messages()`. That would
give up saving the prompt before the run, which failed-run recovery relies on.

### Context start is derived, history start is stored

Both are positions in a thread's messages:

```text
seq  message
 1   user        }
 ..              }  no longer sent to the model
40   assistant   }
41   user        <-- history start (stored on the thread)
42   assistant        sent without its reasoning
 ..
57   user        <-- context start (holds the latest snapshot)
58   assistant        sent in full, reasoning included
 ..
63   user        current message
```

**History start** is the first message that is sent to the model. Earlier messages stay saved
and visible but are not sent. It is stored (see Data model) because it cannot be worked out
afterwards: it depends on when the thread crossed the budget, and it must stay put until the
budget fills again.

**Context start** is the user message that holds the latest context snapshot. Turns from there
on were produced against the system prompt the model still receives, so their reasoning is
still valid. It is not stored: the library records the snapshot in that message, and a stored
copy could disagree with the messages, for example after a failed run.

The app finds it when loading the thread for a run. The saved payloads are validated into the
library's message objects, as today, and the app looks for the last request that has a part of
the library's public type `InstructionBaselinePart`. The app does not read the snapshot's
content.

The app uses the context start in four ways:

- It removes reasoning parts from every turn before it, and clears the provider's item IDs on the
  remaining parts of those turns. OpenAI rejects a message or tool call that names its stored item
  when the reasoning item it belongs to is missing.
- It passes only that snapshot part to the library and leaves out older ones, so the library
  continues from it and appends changes.
- It takes the context's time, the start time (`runs.created_at`) of the completed run that
  saved that message, for the forgotten-memory test and as the first of the runs examined for
  entries that no longer apply. The start is used, not the completion, so that a forget made during
  that run still counts as later than the context.
- It checks the turns from the context start on for attachments.

On a restart the app passes no snapshot part at all. The library then takes a new snapshot at
the current message, and once the run's messages are saved, that message is the context start.
The app writes nothing extra. In the picture, the context start would move from 57 to 63, and
reasoning in 58 to 62 would no longer be sent. A window cut moves both positions.

A thread saved before this change has no snapshot, so all its earlier reasoning is removed and
its first run takes one. No data migration is needed.

If the app ever fails to find a snapshot that exists, the thread restarts on every message. That
wastes cache and reasoning but sends a correct request.

### Context restart conditions

Each is decided from saved data when the run starts:

| Condition | Test |
| --- | --- |
| Window cut | This run moves the history start |
| Forgotten memory | Any entry's `forgotten_at` is later than the context's time |
| Attachments | A message at or after the context start, other than the current one, has attachments |
| No saved context | The included history holds no snapshot part |

The forgotten-memory test restarts every thread whose context is older than the forget, whether
or not it held the entry. Checking for the entry would mean reading the app's data back out of
library parts; idle threads have a cold cache anyway, so the simple test costs little.

A failed run saves nothing, so a retry evaluates the same conditions and restarts again.

### Changed instructions or tools

The app does not detect these; the library handles both.

- **Fixed instructions:** the library compares them with the snapshot's digest during the run and
  takes a new snapshot at the current message. From the next message on, that message is the
  context start, so the app leaves out the reasoning before it.
- **Tools:** the library does not treat a changed list as a context change. The thread continues
  with its snapshot, and changed blocks are appended as usual.

In both cases the first request still replays reasoning produced before the change. A model that
enforces its check rejects it once, and the library repeats it with the option to drop mismatched
reasoning. The accepted response reports the dropped blocks, the library saves the report with that
response, and it asks for the drop up front on later requests. This is Anthropic's behaviour. OpenAI
documents that its newer models drop such reasoning themselves and report it, without rejecting the
request.

A live check on `anthropic:claude-fable-5-2` (2026-12-26) added a tool between the second and third
of five messages. The third took one rejected and one accepted request. The fourth and fifth took one
request each and read almost all input from the cache.

Alternative: store a fingerprint of the instructions and tools per thread and restart the context
when it differs. It would save the rejected request and keep outdated reasoning from models that give
no error. It was built and then removed: it needed a column, a subclass to read the agent's
instructions, and the tool list before each run, for one rejected request per thread and change.

### History window

Cost is measured as today (compact JSON of the turns plus their referenced entries), ignoring
the saved `instructions` text and snapshot parts, which are not sent as messages.

At the start of a run, if the turns from the history start cost more than the budget, the start
moves to the earliest turn boundary from which they cost at most half the budget. The new value
is written with the run's messages when the run completes. If no earlier turn fits half the
budget, the history is empty.

### Referenced entries and withdrawals

`referenced-memories` holds what today's history pool holds: current revisions of entries that
replayed turns mention in tool calls, tool results, revisions or receipts, except those whose
current revision the transcript already shows (see Observations split by recording day). It also
holds constraints and goals that applied when some completed run of the thread started, from the one
that took the context on, and that do not apply today. Such an entry was in the thread's
`constraints-and-goals` block, because every open goal and applicable constraint is.

- Every completed run counts, not only the one that took the context, because an entry recorded
  later reaches the thread as an update. Looking only at the latest one would list the entry for one
  message and drop it on the next.
- "Applied" is judged on the revision in force at the run's start and the run's day, and "today" on
  the current revision. A constraint whose `ended_on` passes is thus found without a new revision.
  It is listed even when a tool result in the thread shows that revision, because the result shows
  it as active.

The block counts toward the history budget, as the history pool does today. `withdrawn-memories`
keeps today's rule: forgotten entries referenced by replayed turns or by retry receipts.

### History start marker

Thread detail includes `history_start_sequence` when it is set. The thread view renders the
marker before the message with that sequence.

## Data model

```mermaid
erDiagram
    threads ||--o{ messages : has
    threads ||--o{ runs : has
    threads {
        text id PK
        integer history_start_sequence "new, nullable"
    }
    messages {
        text thread_id PK
        integer sequence PK
        text payload "pydantic-ai message JSON"
    }
```

One additive migration, appended to the registry:

- `threads.history_start_sequence INTEGER`, nullable. `NULL` means the history starts at the
  first message. Otherwise it is the sequence of the user message of the first included turn.
- `CONSTRAINT ck_threads_history_start_sequence CHECK (history_start_sequence IS NULL OR
  history_start_sequence >= 1)`.
- No foreign key to `messages`: a composite key cannot be added by `ADD COLUMN`, and messages are
  only deleted together with their thread.

The snapshot and change parts live inside `messages.payload`. Their model is pydantic-ai's, so
they stay in the message JSON.

## Risks / Trade-offs

- [Forgotten text stays in saved message payloads] → It is no longer sent after the restart.
  Stated in the shared-memory delta; scrubbing is out of scope.
- [Rollback after the upgrade] → Messages saved by 2.83 contain part kinds that 2.55 cannot
  read. Rolling back the app means restoring the pre-upgrade backup.
- [28 minor versions of pydantic-ai and new major provider SDKs] → Upgrade first, on its own,
  with the full test suites green before any behaviour change.
- [The app depends on where the library records its snapshot] → It uses the public
  `InstructionBaselinePart` type, never the snapshot's content. The version is pinned exactly,
  and the tests in task group 2 fail on an upgrade that moves, renames or reinterprets the part.
  A missed snapshot degrades to a restart per message, not to a failed request.
- [A restart costs one uncached request and that thread's earlier reasoning] → Restarts are rare:
  one per roughly 100,000 characters of conversation, per forget, and per attachment turn.
- [The plan pointer and memory blocks are fixed for a run] → After the assistant edits the plan
  or memory, the same run sees the result in the tool's reply, and the blocks update on the next
  message.
- [Every upgrade that touches instructions or tools changes the start of all threads' requests] → One
  uncached request per thread on its next message, and on models that enforce the reasoning check one
  rejected request before it.
- [`claude-opus-5-5` may accept outdated reasoning without an error] → After a tool change, reasoning
  about the old tool list can reach the model until the thread's next context start. Accepted: the
  current tool list is in the same request. Reasoning is still removed at every restart, so text of a
  forgotten memory does not return this way. Not checked live.
- [Changed tools or instructions are not checked live on the OpenAI models] → Relies on OpenAI's and
  pydantic-ai's documentation, which describe dropped reasoning and no rejected request.
- [Unverified by the spike] → Attachments in the new save path, and the real provider's behaviour.
  Each has a task; the live check needs approval.

## Migration Plan

1. Deploy with the additive migration; the pre-upgrade backup is taken as usual.
2. Existing threads restart their context on their next message. Nothing is rewritten.
3. Rollback is a restore of the pre-upgrade backup, which loses messages sent after the upgrade.

## Open Questions

- Whether to request a one-hour cache lifetime for threads that are resumed after a pause. It
  changes cost only and can be decided from usage after release.
