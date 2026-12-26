# Tasks

## 1. Upgrade pydantic-ai

- [x] 1.1 Pin `pydantic-ai` and `pydantic-ai-slim[web]` to 2.83.0, relock, and fix what the
  upgrade breaks (provider SDK majors, test models, streaming events, the Vercel AI adapter)
  without changing behaviour; give the tool server's toolset an `id`, which 2.83 needs for the
  server's own instructions; verify `make lint`, `make test` and `make test-e2e` pass
- [x] 1.2 Add a test in `tests/test_conversation_api.py` that loads a message payload saved by
  2.55 (fixture copied from the current format, fictional content) and continues the thread;
  verify it passes

## 2. Verify library behaviour the design relies on

- [x] 2.1 Add `tests/test_append_context.py` with a function model that records its requests:
  a named append block keeps its first value in the instructions and a changed value arrives as
  a later system part; verify it passes
- [x] 2.2 In the same file, verify that with two snapshot parts in the history the library
  continues from the latest, and that with none it takes a new snapshot and ignores older change
  parts
- [x] 2.3 In the same file, verify how a changed block is rendered for an OpenAI model and an
  Anthropic model by mapping a history with a change part offline (no network); record the
  result in `docs/application-components.md`

## 3. Context blocks and the per-run clock

- [x] 3.1 Read the date and time once when a run starts and carry it in the run's dependencies;
  verify with a test in `tests/test_training_agent.py` that two model requests of one run with a
  tool call carry identical instructions while the patched clock advances
- [x] 3.2 Replace the clock, plan pointer and memory context instructions with the named append
  blocks `current-turn`, `current-plan`, `constraints-and-goals`, `earlier-observations`,
  `todays-observations`, `referenced-memories` and `withdrawn-memories`, computed once per run; keep
  each memory block as compact JSON on one line with all fields; move the memory read and write
  instructions to the fixed text; verify existing assertions on context
  content in `tests/test_memory_agent.py`, `tests/test_plan_context.py` and
  `tests/test_training_agent.py` pass against the new blocks
- [x] 3.3 Verify with an API test in `tests/test_memory_agent.py` that correcting one of several
  goals in another thread makes the thread's next request carry `constraints-and-goals` as complete,
  parseable JSON and not as a diff
- [x] 3.4 Set `framing_announcement="always"` for the chat agent; verify in
  `tests/test_append_context.py` that with the application's settings every listed model, including
  `openai:gpt-6.1-sol`, keeps the same request prefix after a change
- [x] 3.5 Split recent observations by recording day into `earlier-observations` and
  `todays-observations`, each limited by `MEMORY_OBSERVATION_BUDGET`, and leave entries the thread
  recorded out of `todays-observations` and `referenced-memories` when a still-sent tool result shows
  their current revision; verify with tests in `tests/test_memory_context.py` for the day
  rollover, an observation recorded in the thread, one recorded in another thread, one corrected in
  another thread, and a goal recorded in the thread, and with an API test in
  `tests/test_memory_agent.py` for an entry recorded or corrected by a failed attempt
- [x] 3.6 Verify with an API test in `tests/test_memory_agent.py` that a thread in which the
  assistant records an observation on each of three messages receives no memory update after the
  first request
- [x] 3.7 Add the retry-after-midnight case for the new clock and pointer to
  `tests/test_training_agent.py` and `tests/test_plan_context.py`; verify they pass
- [x] 3.8 Update `docs/application-components.md` and `docs/shared-training-memory.md` to
  describe the blocks; verify `make lint` passes

## 4. Save the run's user message and derive the context start

- [x] 4.1 Save all messages from the run's user message on when a run completes: update the
  existing row and insert the rest in one transaction, with attachment bytes removed; verify
  with an API test in `tests/test_conversation_api.py` that the saved user message keeps its
  text and timestamp and holds a snapshot part, and with one in `tests/test_attachment_api.py`
  that no attachment bytes are saved
- [x] 4.2 When loading a thread for a run, pass only the latest snapshot part and remove
  reasoning parts from turns before it; verify with an API test over three messages with a tool
  call that each request extends the previous one (same instructions, earlier messages
  unchanged, changed blocks after the latest user message, unchanged blocks absent)
- [x] 4.3 Verify with an API test that a thread saved without snapshot parts continues: earlier
  turns are replayed without reasoning and the request carries the context in full
- [x] 4.4 Verify with an API test that a failed run leaves the user message unchanged and that
  its retry sends the same request shape

## 5. History window

- [x] 5.1 Add the migration for `threads.history_start_sequence` with
  `ck_threads_history_start_sequence`; extend `tests/schema_checks.py` expectations and update
  `docs/data-model.md`; verify `make test` passes and the app starts on a copy of a local
  database
- [x] 5.2 Select history from the stored start, move it to half the budget when the budget is
  exceeded, and save it with the run's messages; raise the default of
  `CONVERSATION_HISTORY_BUDGET` to 200,000 in config, `.env.example`, `README.md` and
  `docs/shared-training-memory.md`; verify with tests in `tests/test_conversation_context.py`
  for a thread under the budget, a cut, the window staying put on the next message, and a cut in
  a failed run followed by a retry
- [x] 5.3 Exclude saved instruction text and snapshot parts from the history cost; verify with a
  test in `tests/test_conversation_context.py`

## 6. Context restarts

- [x] 6.1 Restart the context when the run moves the history start; verify with an API test
  that the request after a cut has no earlier reasoning and carries the context in full, and
  that the following request extends it
- [x] 6.2 Restart when an entry was forgotten after the context's time; verify with API tests in
  `tests/test_memory_api.py` or `tests/test_memory_agent.py` for a forget in another thread, a
  forget during a run (no restart until the next message), and a forgotten entry that a replayed
  tool result references (withdrawal notice present); remove the expected-failure mark
  from the `forget` case of `test_inflight_context_stays_prepared_and_next_turn_is_fresh`
- [x] 6.3 Restart on the message after a turn with attachments; verify with an API test in
  `tests/test_attachment_api.py` that the request carries the placeholder, the context in full
  and no earlier reasoning
- [x] 6.4 Add constraints and goals that were recorded before the context's time and ended or closed
  after it to `referenced-memories`; verify with tests in `tests/test_memory_context.py` for a goal
  closed and a constraint ended in another thread, and that an entry recorded and closed after the
  context's time is not added
- [x] 6.5 Leave changed fixed instructions and tools to the library; verify with an API test in
  `tests/test_conversation_api.py` that a thread continues after the tool server adds a tool, and
  that after the fixed instructions change it gets the context in full and the following message
  replays no reasoning from before the change
- [x] 6.6 Verify with a test using a fake provider endpoint that a rejected-reasoning response
  on `anthropic:claude-fable-5-2` is retried, the run completes and the next message is not
  rejected; no network access
- [x] 6.7 Update `docs/application-components.md` with the restart conditions
  and `docs/shared-training-memory.md` with the forgetting behaviour; verify `make lint` passes

## 7. History start marker

- [x] 7.1 Report `history_start_sequence` in thread detail when set; verify with an API test in
  `tests/test_conversation_api.py` for a cut thread and a short thread
- [x] 7.2 Show the marker in the thread view before the first included message; verify with a
  Playwright test that opens a thread past a small configured budget and sees the marker, and
  that a short thread shows none (`make test-e2e`)
- [x] 7.3 Describe the marker in `docs/frontend-backend.md`; verify `make lint` passes

## 8. Integration checks

- [x] 8.1 Run `make lint`, `make test` and `make test-e2e`; verify all pass
- [x] 8.2 With the user's explicit approval for paid model use, run one local thread on
  `anthropic:claude-fable-5-2` through three messages with a tool call, a forget and an
  attachment; verify no request is rejected and that later messages report cache reads
- [x] 8.3 With the user's explicit approval for paid model use, add a tool between two messages of a
  local thread on `anthropic:claude-fable-5-2`; verify one rejected request, then single requests
  with cache reads
- [x] 8.4 Save every part the library records on the run's user message; verify with an API test in
  `tests/test_conversation_api.py` that a `thinking` setting is saved and not recorded again
- [x] 8.5 With the user's explicit approval for paid model use, restart the context of a local thread
  that has reasoning and a tool call on `openai:gpt-6.2-sol` and `openai:gpt-6.3-astra`; verify the
  request without reasoning and item IDs is accepted, and that the same request with only the item
  IDs put back is rejected

## 9. Code review fixes

- [x] 9.1 Reference constraints and goals that applied at the start of any completed run since the
  context was taken and no longer apply; verify with API tests in `tests/test_memory_agent.py` for a
  goal received in an update and closed elsewhere, that it stays referenced on the message after
  that, and for a constraint whose end date passes without a new revision, recorded elsewhere or in
  the thread
- [x] 9.2 Keep a user message's saved timestamp when its run completes; verify with an API test in
  `tests/test_conversation_api.py` that a retried message keeps the time it was sent
- [x] 9.3 Explain the library's `context_diff` element in the fixed instructions; verify with an API
  test in `tests/test_plan_context.py` that a changed plan pointer arrives as a diff without the
  unchanged lines and that the instructions explain the element by its name
- [x] 9.4 Neutralize the library's tags in the text of every context block; verify with an API test
  in `tests/test_plan_context.py` that a session title and a goal that hold a forged block leave one
  `constraints-and-goals` block, and that the goal has the same JSON value
- [x] 9.5 Update this change's design and deltas, `docs/application-components.md`,
  `docs/data-model.md` and `docs/shared-training-memory.md`; verify `make lint` and `make test` pass

## Workflow follow-up

- The user tests the feature branch before any spec sync or archive.
- Deployment needs the user's explicit approval; rollback is a restore of the pre-upgrade backup.
