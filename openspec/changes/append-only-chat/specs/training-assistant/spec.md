# Spec Delta

## MODIFIED Requirements

### Requirement: Current date and time context

Every run, including continued conversations and retries, SHALL read the server date and time
once when it starts, in the configured `TIMEZONE` (IANA, default `UTC`, independent of the
container timezone): the UTC offset, weekday, and explicit dates for today, yesterday and
tomorrow. Every model request of that run SHALL carry the same reading. This context SHALL be
added alongside any `BASE_INSTRUCTIONS` override.

#### Scenario: Retry after midnight

- **WHEN** a prompt sent at 23:50 is retried at 00:10 the next day
- **THEN** the retried request carries the new current date

#### Scenario: Invalid timezone

- **WHEN** `TIMEZONE` is not a valid IANA name
- **THEN** the server fails at startup

#### Scenario: Tool calls within a run

- **WHEN** a run started at 08:59:58 makes a second model request after a tool call at 09:00:03
- **THEN** both requests carry the date and time read at 08:59:58

#### Scenario: Next message in the thread

- **WHEN** the user sends another message the following morning
- **THEN** that run's requests carry the new date and time as the current one
