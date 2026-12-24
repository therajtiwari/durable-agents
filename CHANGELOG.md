# Changelog

## 0.2.0

This release fixes defects that repeated side effects, bypassed limits, or
stopped runs that had no fault. Read "Upgrade from 0.1.0" before you upgrade.

### Upgrade from 0.1.0

Event logs from 0.1.0 load without changes. These behaviors are different:

- `POST /runs/{id}/approve` and `/deny` require `approval_seq`. Read it from
  `GET /approvals` or `GET /runs/{id}`.
- `@tool` refuses a function that is not `async def`.
- `max_steps=N` allows N model calls. In 0.1.0 it allowed N-1.
- A run whose last answer was cut off ends as `failed` with the new reason
  `incomplete_response`. In 0.1.0 it ended as `completed`.
- `Runtime` raises `ValueError` for an unknown guardrail profile, for
  `max_steps` below 1, and for a `max_cost_usd` that is not above 0.
- An approval rule receives validated arguments, with default values filled in.
- `Worker` works on up to 10 runs at the same time. To get the old behavior, set
  `max_concurrency=1`.
- `create_schema()` adds two indexes. On a large live table, create them first
  with `CREATE INDEX CONCURRENTLY`. The statements are in
  `db/migrations/003_worker_poll_indexes.sql`.
- Processes on 0.1.0 cannot load the reason `incomplete_response`. Upgrade all
  workers and API servers together.

### Side effects

- A tool result that Postgres cannot store no longer makes the tool run again.
  NUL characters and broken Unicode are replaced with U+FFFD.
- If a tool fails on every attempt and the model asks for the same call again,
  the call keeps its idempotency key.
- A worker that loses a race records nothing. In 0.1.0 it was able to fail a
  successful run, or record a second result.
- Two calls with the same ID in one model response both run.
- `@tool(side_effect=True)` warns if there is no `idempotency_key` parameter.
- `@tool(timeout_seconds=...)` limits the time of one attempt.

### Approvals

- A decision applies only to the request that the approver saw.
- If an approval rule raises an error, the run waits for a human.
- `ToolCallRequested` records `requires_approval` and `approved_by_seq`
  correctly.

### Guardrails

- Policy caps apply to the validated value. In 0.1.0 the text `"500000"` passed
  a cap that stopped the number `500000`.
- `Runtime(policy_caps=...)` sets your own caps.
- Personal data is redacted after a line break and in earlier model messages.
- One placeholder means one value for the whole run. The real value is restored
  before a tool runs and in the final answer.
- Card and IBAN detection no longer matches timestamps and similar identifiers.
- Personal data and schema errors no longer force approvals in the default
  profile.
- Loop detection stops the third identical call. In 0.1.0 it stopped the second.
- The `REDACT` action removes the suspected injection from what the model sees.
- Tool output cannot close the untrusted-data wrapper.

### Limits and results

- Caps apply only before a new model call, so an answer that you paid for is kept.
- `Runtime(max_context_tokens=...)` omits old tool results from long conversations.
- Each event has the time at which it occurred.
- `LLMCallCompleted` records the model that answered.

### Worker, API, CLI and client

- Runs that fail repeatedly wait longer between attempts and do not block others.
- A slow run does not delay new runs.
- The worker query uses new indexes. With 500,000 events from finished runs, it
  took 13 ms. In 0.1.0 it took about 900 ms.
- A process that does not have a tool raises `MissingToolError` and does not
  change the run. `durable-agents resume` refuses such a run.
- `create_app()` accepts `api_key` and `default_system_prompt`.
- `OpenAICompatibleClient` accepts null `usage`, `finish_reason` and `id`, and
  reports errors that arrive with status 200.
- `init-db` hides a password in the query part of the connection string.

## 0.1.0

First release.
