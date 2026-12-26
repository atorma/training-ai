# Spec Delta

## ADDED Requirements

### Requirement: Append-only model requests

Within a thread, each model request SHALL extend the previous one: the fixed instructions and
every earlier message SHALL be sent unchanged, and changed context (date and time, plan pointer,
shared memory) SHALL be delivered as an update placed after the latest user message. Context
that has not changed SHALL NOT be sent again. The only exceptions are a context restart and a
change to the fixed instructions or the tool list.

#### Scenario: Tool call within a run

- **WHEN** the assistant calls a tool while answering "how did my long run go?"
- **THEN** the second model request is the first one followed only by the assistant's tool call
  and the tool result

#### Scenario: Second message in a thread

- **WHEN** the user sends "and what about tomorrow?" an hour after the first answer
- **THEN** the model request repeats the first run's instructions and messages unchanged,
  followed by the new message and an update carrying the new date and time

#### Scenario: Unchanged plan pointer

- **WHEN** the plan pointer is the same as when the thread last received it
- **THEN** the update for the new message does not contain the plan pointer

#### Scenario: Small change to the plan pointer

- **WHEN** only the date line of a long plan pointer has changed since the previous message
- **THEN** the update may show only the difference, and the fixed instructions state that lines it
  does not show still apply

### Requirement: Context text stays inside its block

Text from documents and shared memory SHALL NOT be able to end the context block it is sent in or
to open another one.

#### Scenario: Session title that imitates a block

- **WHEN** a session extracted from a coach document has a title that closes the plan pointer's
  block and opens an empty block of constraints and goals
- **THEN** the request holds one block of constraints and goals, with the actual entries, and the
  title is still part of the plan pointer

### Requirement: Message time on retry

Retrying a message SHALL NOT change the time shown for it.

#### Scenario: Retry after midnight

- **WHEN** a message sent at 23:50 fails and its retry completes at 00:10 the next day
- **THEN** the thread shows the message as sent at 23:50

### Requirement: Context restart

A thread's context SHALL restart on its next message when, since the context was last taken,
the history start moved, a memory entry was forgotten or an earlier turn carried attachments, and
when the thread has no saved context. A restarted request SHALL carry the current context in full in
place of earlier updates and SHALL NOT replay reasoning from earlier turns. Their messages, tool
calls and tool results SHALL still be replayed.

#### Scenario: Message after a turn with a PDF

- **WHEN** the user sends a follow-up in a thread whose previous message carried `week-plan.pdf`
- **THEN** the request carries a placeholder for the PDF, the current context in full, and no
  reasoning from earlier turns

#### Scenario: Thread saved before this behaviour existed

- **WHEN** the user continues a thread whose turns were all saved before the upgrade
- **THEN** every earlier turn within the history budget is replayed without its reasoning and
  the request carries the current context in full

#### Scenario: Message after a restart

- **WHEN** the user sends another message after a restarted one and none of the restart
  conditions has occurred again
- **THEN** the request extends the restarted request, including that turn's reasoning

### Requirement: Rejected reasoning does not fail the run

When a model provider rejects a request because replayed reasoning no longer matches the
conversation it was produced in, the run SHALL continue without that reasoning instead of
failing. When the provider reports what was dropped, later requests of the thread SHALL NOT be
rejected for the same reasoning again.

#### Scenario: Tool list changes during a run

- **WHEN** the tool server changes its tools between two model requests of one run and the
  provider rejects the replayed reasoning
- **THEN** the run completes with an answer and the thread shows no error

#### Scenario: Tool added by an upgrade

- **WHEN** the user sends two messages in a thread after an upgrade that added a tool, on a provider
  that rejects the replayed reasoning
- **THEN** both runs complete, and only the first has a rejected request

### Requirement: Changed fixed instructions

After the fixed instructions change, a thread's next request SHALL carry the new instructions and
the current context in full in place of earlier updates.

#### Scenario: Instructions changed by an upgrade

- **WHEN** the user continues a thread after an upgrade that changed the fixed instructions
- **THEN** the request carries the new instructions and the current context in full, without the
  updates sent before the upgrade

### Requirement: History start marker

Thread detail SHALL report the thread's history start as `history_start_sequence` when it is
past the first message. The UI SHALL show a marker above the first message that is still sent,
stating that earlier messages are no longer sent to the assistant and suggesting a new
conversation. A thread whose whole history is sent SHALL show no marker.

#### Scenario: Thread past its budget

- **WHEN** the user opens a thread whose oldest turns were omitted by an earlier cut
- **THEN** the marker appears between the last omitted turn and the first included one

#### Scenario: Short thread

- **WHEN** the user opens a thread that has never exceeded the history budget
- **THEN** no marker is shown and thread detail reports no `history_start_sequence`

## MODIFIED Requirements

### Requirement: Bounded conversation history

Each turn SHALL include the complete earlier turns of the thread from the thread's stored
history start, which begins at the first message. The history start SHALL move only when the
included turns exceed the configured history budget (`CONVERSATION_HISTORY_BUDGET`, default
200,000 characters); it then moves forward to the turn boundary at which the included turns fit
half the budget, and is saved when the run completes. Turns are omitted whole, never split.

#### Scenario: Long thread

- **WHEN** a thread's history exceeds the budget
- **THEN** the oldest turns are omitted from the model request while remaining saved and visible in the UI

#### Scenario: Window stays put after a cut

- **WHEN** the user sends another message after a run that moved the history start
- **THEN** the request includes the same earliest turn as that run did

#### Scenario: Thread under the budget

- **WHEN** a thread's earlier turns total less than the budget
- **THEN** every earlier completed turn is included

#### Scenario: Cut during a failed run

- **WHEN** the run that would have moved the history start fails and the user retries
- **THEN** the retried request omits the same turns and the history start is saved once the retry completes
