# Application components

## Runtime

```mermaid
flowchart TD
    Browser[Browser: React and assistant-ui] -->|Static assets and JSON| Web[Starlette app / Uvicorn]
    Web -->|SSE: live replies and change notifications| Browser
    Web --> Chat[Conversation endpoints]
    Chat --> Store[ConversationStore]
    Store --> DB[(SQLite)]
    Chat --> Tasks[Server-owned async generation tasks]
    Tasks --> Store
    Tasks --> Training[Training agent / PydanticAI]
    Tasks --> Events[Active run replay buffers / change notifications]
    Events --> Chat
    Training --> Provider[Model provider]
    Training --> MCP[External MCP server]
    Training --> Memory[Memory tools / per-turn context]
    Training --> PlanTools[Plan tools / plan pointer]
    PlanTools --> PlanStore[PlanCommands / PlanQuery]
    PlanTools --> Extractor[Extraction sub-agent / PDF pass]
    Extractor --> Provider
    PlanStore --> DB
    Web --> PlanAPI[Plan endpoints]
    PlanAPI --> PlanStore
    PlanAPI --> Bytes
    Web --> MemoryAPI[Memory management endpoints]
    MemoryAPI --> MemoryStore[MemoryStore]
    Memory --> MemoryStore
    MemoryStore --> DB
    Web --> AttachmentAPI[Attachment endpoints]
    AttachmentAPI --> Store
    AttachmentAPI --> Bytes[(Byte store: local directory or GCS bucket)]
    Tasks -->|Current turn's attachments| Bytes
    Web --> Summary[POST /summary]
    Summary --> SummaryAgent[Summary agent / PydanticAI]
    SummaryAgent --> Provider
    SummaryAgent --> MCP
    SummaryAgent --> MemoryRead[Memory read tools / memory context]
    MemoryRead --> MemoryStore
    Summary -->|Optional delivery| Signal[Signal API]
```

| Component | Responsibility | Source |
| --- | --- | --- |
| Application factory | Build the Starlette app from a `Config`: create agents, register routes, serve built UI, expose agents on `app.state` for tests | [app.py](../src/training_ai/app.py) |
| Web entry point | Load configuration from the environment and expose the ASGI `app` for Uvicorn | [web.py](../src/training_ai/web.py) |
| Configuration | Parse and validate environment variables into a `Config` | [config.py](../src/training_ai/config.py) |
| Model catalog | Parse `CHAT_MODELS`, resolve every chat model at startup (missing keys fail it), labels without provider prefix, a thread's current model | [model_catalog.py](../src/training_ai/model_catalog.py) |
| Conversation API | Validate requests (including the run's model), call store commands/queries, own generation tasks and recovery; each run streams on its own model | [conversation_api.py](../src/training_ai/conversation_api.py) |
| Conversation store | SQLite commands/queries, transactions, ordered history, run state and process lock | [conversation_store.py](../src/training_ai/conversation_store.py) |
| Database migrations | Shared append-only schema/data migrations, atomic upgrades and version checks | [database_migrations.py](../src/training_ai/database_migrations.py) |
| Upgrade backup | Checked SQLite backup under the ownership lock before Kubernetes upgrades | [database_backup.py](../src/training_ai/database_backup.py) |
| Chat attachments | Upload validation, download and removal endpoints; metadata queries; placeholders and content parts for model requests | [attachment_api.py](../src/training_ai/attachment_api.py), [attachments.py](../src/training_ai/attachments.py) |
| Attachment byte store | Content-addressed bytes on local disk or in a private Google Cloud Storage bucket, chosen at startup | [attachment_store.py](../src/training_ai/attachment_store.py) |
| Live events | Replay active runs, notify connected browsers, send heartbeat comments | [conversation_events.py](../src/training_ai/conversation_events.py) |
| Training agent | Model instructions and tools from the external MCP server | [training_agent.py](../src/training_ai/training_agent.py) |
| Shared memory | Validated observations/goals/constraints, versioned commands, source links and receipts | [memory_models.py](../src/training_ai/memory_models.py), [memory_store.py](../src/training_ai/memory_store.py) |
| Memory agent integration | Read tools and instructions for any agent; write tools and instructions for the conversation agent | [memory_tools.py](../src/training_ai/memory_tools.py) |
| Memory context | Thread-independent selection from one snapshot: required memory and recent observations under their budgets | [memory_context.py](../src/training_ai/memory_context.py) |
| Conversation context | Once-per-turn preparation: memory context plus retry receipts and bounded history with current revisions or withdrawal notices | [conversation_context.py](../src/training_ai/conversation_context.py) |
| Context blocks | The chat's changing context (clock, plan pointer, memory) as named instruction blocks, and the fixed text that explains them | [context_blocks.py](../src/training_ai/context_blocks.py) |
| Memory management | HTTP inspection/edit/forget commands and responsive browser view | [memory_api.py](../src/training_ai/memory_api.py), [memory.tsx](../src/frontend/memory.tsx) |
| Frontend | Thread selection, SSE subscriptions, external-store runtime and thread-list adapter, run failure/retry and memory notices | [main.tsx](../src/frontend/main.tsx) |
| UI components | shadcn/ui (Base UI, `base-nova`) and assistant-ui elements copied into the repo and edited locally: Thread (Enter adds a new line), thread list sidebar, tool group/fallback, Markdown text, error and connection state, thinking indicator; the Memory dialog uses shadcn Dialog, Field, NativeSelect, Item, Alert and Collapsible | [components/](../src/frontend/components/), [components.json](../components.json) |
| Attachment adapter | Uploads composer files on pick, deletes removed uploads, maps chips to uploaded ids; sent attachments render with `MessageAttachments` | [attachments.ts](../src/frontend/attachments.ts), [message-attachment.tsx](../src/frontend/components/assistant-ui/elements/message-attachment.tsx) |
| Frontend API helper | JSON requests and typed HTTP errors | [api.ts](../src/frontend/api.ts) |
| Stream reader | AI SDK SSE parsing, Vercel protocol assembly and mapping to assistant-ui messages | [stream.ts](../src/frontend/stream.ts) |
| Training plans | Validated plan content and edit operations; the only writer (extraction saves, edits with a version check, re-extraction, deletion, receipts) and the read queries | [plan_models.py](../src/training_ai/plan_models.py), [plan_commands.py](../src/training_ai/plan_commands.py), [plan_query.py](../src/training_ai/plan_query.py) |
| Plan agent integration | The plan pointer, read tools for any agent, and extraction/edit tools with instructions for the conversation agent | [plan_context.py](../src/training_ai/plan_context.py), [plan_tools.py](../src/training_ai/plan_tools.py) |
| Plan extraction | Deterministic PDF pass (page text, red spans, page limit) and the structured-output sub-agent | [plan_pdf.py](../src/training_ai/plan_pdf.py), [plan_extraction.py](../src/training_ai/plan_extraction.py) |
| Plan API and page | Read-only plan endpoints, deletion, source downloads and the browser view | [plan_api.py](../src/training_ai/plan_api.py), [plans.tsx](../src/frontend/plans.tsx) |
| Summary path | Date-window validation, read-only memory context, summary generation and optional Signal delivery | [summary_api.py](../src/training_ai/summary_api.py), [summary_agent.py](../src/training_ai/summary_agent.py), [signal_sender.py](../src/training_ai/signal_sender.py) |

## Training plans

Coach documents attached in chat become **blocks** (dated sessions, non-overlapping) or
**programmes** (gym routines, seasonal guidance). Everything below runs inside the chat run that
asks for it; there is no job table.

| Step | What happens |
| --- | --- |
| Extraction | `extract_plan(attachment_ids, kind, start, end, athlete_context)` accepts only this thread's attachments, rejects documents over 40 pages and a block range overlapping another block before any model call, runs the PDF pass (page-tagged text and red-hued spans as key-session evidence), then a separate sub-agent with structured output (`PlanContent`). The content is validated, repaired where possible (out-of-range sessions and unknown workout names become open questions) and saved in one transaction. The tool returns a compact summary; the full content never enters chat context. |
| Pointer | The `current-plan` context block holds a deterministic plan pointer for the run's date: covering block, week and label, today's sessions with key flags, the next key session and active programmes, or the neighbouring blocks when no block covers the day. At most 1,500 characters. |
| Read tools | `get_plan(start, end)` (at most 62 days; whole days until an output budget, then `truncated` with `continue_from`), `get_workout(plan_id, name)` and `search_plan(query)` (newest plans first, 10 hits). |
| Edits | `edit_plan(plan_id, expected_version, operations)` applies row-level operations, validates the whole plan and commits only when the version is unchanged. Update fields that are omitted or null keep their values and `clear` empties optional ones; a violated rule returns `invalid` and changes nothing. Removing a workout clears its links with an open question in each linking plan, and other plans that lose a link get a new version. `reextract_plan` replaces a plan's content from its stored sources, keeping workout ids whose names survive so links from other plans stay valid. |
| Receipts | Each committed write records a receipt keyed by the source message and a hash of the action and its arguments. A retried run finds the receipt, the tool answers `already_applied`, and the retry's `current-turn` block lists the message's `plan_receipts`. Thread detail exposes them too. |
| Live updates | Every committed write sends the generic change event, so an open plan page refetches. |

The sub-agent runs on the chat run's model (the thread's selected model) and the plan records
that model id and the prompt version used. The training summary and other requests outside chat
use `MODEL`. Agents without a conversation get only the read tools and the read
instructions.

## Build and serving

The chat reads the server date and time once when a run starts, including continued conversations
and retries. Every model request of the run and every tool use that reading. `TIMEZONE` selects
the user's IANA timezone (default `UTC`), independent of the container's timezone.
The context includes the UTC offset,
weekday, and explicit dates for today, yesterday, and tomorrow. It is added alongside any
`BASE_INSTRUCTIONS` override. Invalid timezone configuration fails at startup. Summary requests
continue to use their own explicit `timezone` and date ranges.

```mermaid
flowchart LR
    Source[src/frontend] -->|Vite / Node| Assets[src/training_ai/web_assets/static]
    Assets -->|Served by Starlette| Browser[Browser]
    Assets --> Package[Python package / Docker image]
```

- `make run-web`: build UI once, then start Uvicorn with reload on port **7932**, serving the
  built assets as production does.
- `make dev-web`: Vite dev server with hot module reload on port **5173**, proxying `/api` and
  `/summary` to Uvicorn with reload on port 7932. Override the server port with `WEB_PORT`.
- `make build-web`: build static UI assets; `make build`: also package Python and assets.
- Node is build tooling. The application server is Python; no Assistant Cloud integration.
- Local access has no application login. Deployment manifests apply Basic Auth at the ingress.
- Optional Logfire instrumentation is configured by the application factory.
- On narrow screens, navigation opens in a modal drawer; thread actions use a compact popover.
- Uvicorn allows five seconds for graceful shutdown before cancelling open SSE connections.

## Context blocks

The chat's instructions have two parts. The fixed text (base, plan, memory and context block
instructions) is the same for every request. Everything that can change is in named blocks after it,
whose values are computed once when a run starts:

| Block | Content | Changes |
| --- | --- | --- |
| `constraints-and-goals` | Applicable constraints and open goals, always complete | Rarely |
| `earlier-observations` | Recent observations whose current revision was recorded before today | About daily |
| `todays-observations` | Observations recorded today, except this thread's own that a replayed tool result shows | When another thread or a failed attempt records one |
| `referenced-memories` | Current revisions of other entries the replayed turns mention, with the same exception, and of constraints and goals that applied at a completed run since the context was taken and no longer do | Rarely |
| `withdrawn-memories` | Notices for forgotten entries the replayed turns or retry receipts mention | Rarely |
| `current-plan` | The plan pointer | About daily, or after a plan edit |
| `current-turn` | Date and time, the message's source date and timezone, and on a retry the receipts of the failed attempt with their entries | Every run |

- An entry is in at most one block.
- Memory blocks are compact JSON on one line and never empty text. A line break inside one would let
  the library send its changes as diffs.
- A `<` that starts a `pyai:` or `system` tag is written as `\u003c` in every block, because the
  library frames the text without escaping it and titles come from extracted documents. The JSON
  value of a memory block stays the same.
- A block's name is its identity. Renaming one makes the library take a new snapshot.
- The fixed text is given to the agent as literal text. The library places the text of plain
  instruction functions after the blocks and the cache points.

Blocks are registered with `on_change="append"`: pydantic-ai appends a changed block to the
conversation instead of rewriting the instructions. Each request then extends the previous one,
which keeps the provider's cache and earlier reasoning valid.

This relies on what is saved and replayed:

- When a run completes, all parts the library recorded on its user message are added to the saved
  message: a snapshot of all blocks, or the blocks that changed, and any other record. The user's
  own parts and the message's timestamp stay as they were. A failed run adds nothing.
- The message with the latest snapshot in the replayed history is the *context start*. Everything
  from there on is replayed as saved, including reasoning.
- Turns before the context start are replayed without snapshots and reasoning, and without the
  provider's item IDs: OpenAI rejects an item whose reasoning item is missing.

The library behaviour below was checked offline against the pinned version, and
[test_append_context.py](../tests/test_append_context.py) fails if an upgrade changes it.

- A block's first value stays in the instructions, as
  `<pyai:context id="agent:<block name>">…</pyai:context>`. The model sees the block name.
- A changed value follows the user message it came with. Unchanged blocks are not sent again.
- The change is the full new value, or a unified diff against the previous value in a
  `<pyai:context_diff>` element when the diff is shorter. The library offers no setting for this and
  does not explain the diff, so the fixed text does. Only `current-plan` has arrived as a diff.
- The snapshot and the changes are saved as parts of the user message that starts the run.

| Model | How a change is sent |
| --- | --- |
| `anthropic:claude-opus-5-5`, `anthropic:claude-fable-5-2` | A `system` message after the user message |
| `openai:gpt-6.2-sol`, `openai:gpt-6.3-astra` | A `system` input item after the user message |
| `openai:gpt-6.1-sol` | A `user` input item, wrapped in `<system verified>…</system>` |

`openai:gpt-6.1-sol` has no system role inside the conversation, so the library also explains the
tag at the start of the instructions. By default it adds that text at the first change, which
rewrites the start of the request once per thread. The chat therefore sets
`framing_announcement="always"`, which puts it in the first request. The other models listed get no
such text.

### Context restarts

A restart leaves every snapshot out of the replayed history, so the library takes a new one at the
current message. That request has all blocks in its instructions and no earlier updates or reasoning.
The messages, tool calls and tool results are still replayed. The next message continues from there.

[context_start.py](../src/training_ai/context_start.py) decides it from saved data when a run starts:

| Condition | Why |
| --- | --- |
| The run moves the thread's [history start](shared-training-memory.md#what-the-assistant-sees-each-turn) | The beginning of the request changes |
| An entry was forgotten after the context was taken | Its text must not be sent again. Applies to every such thread, whether or not its context held the entry |
| A replayed turn from the context start on had attachments | Placeholders have replaced the content |
| The replayed history has no snapshot | The thread was saved before snapshots existed |

- "Taken" is the start of the run that took the snapshot. A forget during that run counts as later.
- A failed run saves nothing, so its retry decides the same way.

Changed fixed instructions or tools, for example after an upgrade, are left to the library:

- Fixed instructions: the library takes a new snapshot at the current message, which becomes the
  context start.
- Tools: the thread continues, and changed blocks are still appended.
- A Claude model that enforces its reasoning check, such as `claude-fable-5-2`, rejects the first
  request after either change. The library repeats it without the outdated reasoning. The response
  reports what was dropped, so later requests of the thread ask for the drop up front and are not
  rejected. This costs one rejected request per thread and change.
- `claude-opus-5-5` may give no error. The reasoning from before the change then reaches the model
  until the next context start.

## Chat attachments

Attachment bytes are addressed by SHA-256 under `<sha[0:2]>/<sha>` in one of two stores,
chosen at startup in `create_byte_store`:

| Setting | Store |
| --- | --- |
| `ATTACHMENT_BUCKET` set | Private Google Cloud Storage bucket, optional `ATTACHMENT_PREFIX`. Writes use a "create only if absent" precondition and set the object's content type to the detected media type. Credentials come from Application Default Credentials (Workload Identity in GKE). |
| Otherwise | `ATTACHMENT_DIR`, default `attachments/` next to `DATABASE_PATH`. Writes go to `.tmp/` and are renamed into place; `.tmp/` is cleared at startup. |

Both are small synchronous classes with `put` and `open`, called in a worker thread. Bytes are
written before the metadata row commits. An unreachable bucket logs a warning at startup;
uploads, downloads and runs that need attachment content then fail with a storage error while
text-only chat keeps working.

How attachments reach the model:

- Stored user messages keep only their text and what the library recorded. Attachment membership lives in
  SQLite.
- The current turn, on send and on retry, gets one extra prompt part with a label and the bytes
  of each attachment: images as image content, PDFs as document content. Empty text is omitted.
- Earlier turns replayed as history get a placeholder part instead, for example
  `[Attachment a1b2…: week-plan.pdf, application/pdf, 2.1 MB]`. Placeholders count toward
  `CONVERSATION_HISTORY_BUDGET` by their own length. The current turn's content is not part of
  that budget.
- Messages a run saves never contain bytes; echoed attachment content would be dropped before
  saving.

`make test-integration` runs the `integration`-marked tests, currently the bucket store, against
a local `fake-gcs-server` container. It needs Docker and no cloud access; `make test` skips them.

See [data model](data-model.md) and [frontend communication](frontend-backend.md).
See [Kubernetes deployment](kubernetes-deployment.md) for storage, backups, and rollout recovery.
See [shared training memory](shared-training-memory.md) for cross-thread context and evaluation.
