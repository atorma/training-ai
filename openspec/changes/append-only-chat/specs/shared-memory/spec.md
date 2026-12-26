# Spec Delta

## ADDED Requirements

### Requirement: Memory context is updated by part

The memory context SHALL reach a thread as five parts: required memory, earlier observations,
today's observations, referenced entries and withdrawal notices. Each part SHALL be sent in
full when the thread's context is taken and again in full only when its content has changed
since the thread last received it. The latest version of a part SHALL replace the earlier ones.

#### Scenario: Observation recorded in another thread

- **WHEN** a thread continues after "slept badly before the tempo run" was recorded elsewhere
- **THEN** its next request carries today's observations and repeats neither required memory nor
  earlier observations

#### Scenario: Nothing changed

- **WHEN** no memory part has changed since the thread's previous message
- **THEN** the next request carries no memory update

#### Scenario: Corrected goal

- **WHEN** the goal "10 km under 50 minutes" is corrected to "under 48 minutes" and a thread
  that received the old wording continues
- **THEN** its next request carries required memory in full with the corrected goal

### Requirement: Observations split by recording day

Recent observations SHALL reach a thread as two parts: those whose current revision was recorded
before the current day in `TIMEZONE`, and those recorded during it. Each part SHALL be limited by
`MEMORY_OBSERVATION_BUDGET` on its own, newest first.

#### Scenario: Next day

- **WHEN** a thread continues the day after "felt strong on the hill repeats" was recorded
- **THEN** its request carries earlier observations once, now including that observation

#### Scenario: Many observations in one day

- **WHEN** six observations are recorded in other threads during one day
- **THEN** a thread continued after each of them receives today's observations each time and
  earlier observations not at all

### Requirement: Entries recorded in the thread are not repeated

Today's observations and referenced entries SHALL omit an entry whose current revision was
recorded in the same thread when a tool result still sent to the model shows that revision.
Otherwise they SHALL include it under their usual rules. Required memory SHALL always be complete.
A constraint that has ended by its date since the thread's context contained it SHALL be included
even then, because the tool result shows it as active.

#### Scenario: Observation recorded while answering

- **WHEN** the assistant records "tired legs after the long run" while answering and the user
  sends another message the same day
- **THEN** the request carries no memory update for that observation

#### Scenario: Corrected in another thread

- **WHEN** that observation is later corrected in another thread
- **THEN** the first thread's next request carries the corrected revision

#### Scenario: Observation recorded by a failed attempt

- **WHEN** an attempt records "tired legs after the long run" and then fails, the retry answers
  without another memory tool call, and the user sends another message the same day
- **THEN** the request's observations of today include that observation

#### Scenario: Earlier observation corrected by a failed attempt

- **WHEN** an attempt corrects an observation the thread recorded earlier that day and then fails,
  the retry answers without another memory tool call, and the user sends another message
- **THEN** the request's observations of today include the corrected revision

#### Scenario: Goal recorded in the thread

- **WHEN** the assistant records the goal "finish a trail marathon" while answering
- **THEN** the thread's next request carries required memory in full, including that goal

#### Scenario: Constraint recorded in the thread ends by its date

- **WHEN** the assistant records "no running", ending on 1 June, while answering in May, and the
  user sends one message the next day and another on 1 June
- **THEN** the request on 1 June shows the constraint as ended among the referenced entries

### Requirement: Entries closed or ended since the context was taken

When a constraint or goal that a thread's context contained has since been ended or closed, the
thread's referenced entries SHALL include its current revision with its status.

#### Scenario: Goal closed in another thread

- **WHEN** a thread received the open goal "finish a half marathon" and the user later closes it
  as achieved in another thread
- **THEN** the first thread's next request shows that goal as achieved with its closing date

#### Scenario: Constraint ended

- **WHEN** a thread received the constraint "no running until the calf heals" and the user ends
  it elsewhere
- **THEN** the thread's next request shows the constraint with its end date

#### Scenario: Goal received in an update

- **WHEN** the goal "finish a half marathon" is recorded elsewhere after a thread's context was
  taken, reaches the thread with its next message, and is then closed elsewhere as achieved
- **THEN** the thread's following requests show that goal as achieved until its context restarts

#### Scenario: End date passes

- **WHEN** a thread received the constraint "no running", which ends on 1 June, and continues on
  1 June without any change to the entry
- **THEN** its request shows the constraint as ended with its end date

### Requirement: Forgetting restarts thread context

After an entry is forgotten, the next model request of every thread SHALL carry a memory context
without that entry's content, by restarting the thread's context. The run in which the entry is
forgotten SHALL finish without a restart. Context saved with thread messages SHALL remain
unchanged, like the transcript.

#### Scenario: Forgotten in another thread

- **WHEN** a thread received the observation "sore left knee" in its context and the user
  forgets it in another thread
- **THEN** the first thread's next request contains no context text for that observation

#### Scenario: Entry referenced by a replayed tool result

- **WHEN** the forgotten entry also appears in a tool result of a replayed turn
- **THEN** the request carries the unchanged turn and a withdrawal notice for that entry

#### Scenario: Forgetting during a run

- **WHEN** the assistant forgets an entry while answering and then continues with another tool
  call
- **THEN** the run completes without a restart and the restart happens on the thread's next
  message

## MODIFIED Requirements

### Requirement: Independent context budgets

Each context part SHALL have its own budget in characters of compact JSON:
`MEMORY_CONTEXT_BUDGET` (default 12,000) for required memory, `MEMORY_OBSERVATION_BUDGET` (4,000)
for recent observations, and `CONVERSATION_HISTORY_BUDGET` (200,000) for history. Unused allowance
SHALL NOT transfer between parts. Observations and history SHALL omit what does not fit.

#### Scenario: Required memory overflow

- **WHEN** required memory alone exceeds its budget
- **THEN** the turn fails before the model is called with a visible message, the prompt is kept, and
  retry works once memory is reduced or the budget raised

#### Scenario: Older observations reachable

- **WHEN** an observation is older than the recent window
- **THEN** it is omitted from automatic context but still found by the memory search tool

#### Scenario: In-flight answers unaffected

- **WHEN** memory changes while an answer is being generated
- **THEN** the running answer is not interrupted, and its memory tools read the latest committed state
