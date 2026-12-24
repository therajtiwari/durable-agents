"""Storage behaviour that only a real Postgres can confirm."""

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest

from durable_agents import (
    ConcurrencyConflict,
    LLMResponse,
    PostgresEventStore,
    RunFailed,
    RunStarted,
    Runtime,
    ScriptedLLM,
    ToolCallInvocation,
    Worker,
    schema_sql,
    tool,
)


def _reply(content: str | None, *calls: ToolCallInvocation) -> LLMResponse:
    return LLMResponse(
        content=content, tool_calls=list(calls), stop_reason="stop", input_tokens=1,
        output_tokens=1, cost_usd=Decimal(0), latency_ms=1, provider_request_id="r",
    )


@pytest.mark.parametrize("value", ["a\x00b", "\ud800", float("nan")])
@pytest.mark.asyncio
async def test_a_result_postgres_would_reject_runs_its_side_effect_once(
    event_store: PostgresEventStore, value: Any
) -> None:
    ran: list[str] = []

    @tool(side_effect=True)
    async def act(note: str, idempotency_key: str) -> dict[str, Any]:
        ran.append(note)
        return {"out": value, "bad\x00key": value}

    call = ToolCallInvocation(id="c", name="act", arguments={"note": "x\x00y"})
    runtime = Runtime(event_store, ScriptedLLM([_reply(None, call), _reply("ok\x00")]), [act])
    run_id = await runtime.create("goal\x00")
    worker = Worker(runtime, stale_after_seconds=0)
    for _ in range(3):
        await worker.poll_once()
    assert ran == ["x\ufffdy"]
    assert (await runtime.get_state(run_id)).status == "completed"


@pytest.mark.asyncio
async def test_append_many_writes_all_or_nothing(event_store: PostgresEventStore) -> None:
    run_id = uuid4()
    now = datetime.now(timezone.utc)

    def failed(seq: int) -> RunFailed:
        return RunFailed(seq=seq, created_at=now, reason="unrecoverable_error", detail=None)

    started = RunStarted(
        seq=0, created_at=now, goal="g", model="m", max_steps=1, max_cost_usd=Decimal(1),
        requested_by="t", guardrail_profile="off",
    )
    await event_store.append_many(run_id, 0, [started, failed(1)])
    assert [e.seq for e in await event_store.read(run_id)] == [0, 1]

    # The first row is free here and only the second collides.
    other = uuid4()
    await event_store.append(other, 1, failed(1))
    with pytest.raises(ConcurrencyConflict):
        await event_store.append_many(other, 0, [started, failed(1)])
    assert [e.seq for e in await event_store.read(other)] == [1]


@pytest.mark.asyncio
async def test_packaged_schema_upgrades_an_existing_database(
    event_store: PostgresEventStore,
) -> None:
    # The fixture's database has only the 0.1.0 schema.
    for _ in range(2):
        await event_store._pool.execute(schema_sql())
    names = {r["indexname"] for r in await event_store._pool.fetch("SELECT * FROM pg_indexes")}
    assert {"idx_events_run_start", "idx_events_run_end"} <= names
