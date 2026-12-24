import json
from collections.abc import Sequence
from uuid import UUID

import asyncpg

from durable_agents.events import ApprovalRequested, Event
from durable_agents.storage.codec import event_to_payload, payload_to_event
from durable_agents.storage.protocol import (
    NO_WORKER_HOLDING_EVENT_TYPES,
    TERMINAL_OR_PARKED_EVENT_TYPES,
    ConcurrencyConflict,
    EventStore,
)


class PostgresEventStore(EventStore):
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    @classmethod
    async def connect(cls, dsn: str) -> "PostgresEventStore":
        pool = await asyncpg.create_pool(dsn)
        return cls(pool)

    async def append(self, run_id: UUID, expected_seq: int, event: Event) -> None:
        await self.append_many(run_id, expected_seq, [event])

    async def append_many(self, run_id: UUID, expected_seq: int, events: Sequence[Event]) -> None:
        rows = [
            (
                run_id,
                expected_seq + offset,
                event.type,
                json.dumps(event_to_payload(event)),
                event.created_at,
            )
            for offset, event in enumerate(events)
        ]
        try:
            # executemany is atomic in asyncpg: it runs in one implicit
            # transaction, so a conflict on any row leaves none behind.
            await self._pool.executemany(
                """
                INSERT INTO events (run_id, seq, type, payload, created_at)
                VALUES ($1, $2, $3, $4::jsonb, $5)
                """,
                rows,
            )
        except asyncpg.UniqueViolationError as exc:
            raise ConcurrencyConflict(
                f"seq {expected_seq} (or one following it) already exists for run {run_id}"
            ) from exc

    async def read(self, run_id: UUID) -> list[Event]:
        rows = await self._pool.fetch(
            "SELECT seq, type, payload, created_at FROM events "
            "WHERE run_id = $1 ORDER BY seq",
            run_id,
        )
        return [self._row_to_event(row) for row in rows]

    async def read_since(self, run_id: UUID, seq: int) -> list[Event]:
        rows = await self._pool.fetch(
            "SELECT seq, type, payload, created_at FROM events "
            "WHERE run_id = $1 AND seq > $2 ORDER BY seq",
            run_id,
            seq,
        )
        return [self._row_to_event(row) for row in rows]

    async def find_resumable_runs(
        self, *, stale_after_seconds: float, limit: int = 10
    ) -> list[UUID]:
        # Postgres rejects a negative LIMIT outright; returning nothing
        # matches the in-memory store so callers see one behaviour.
        if limit <= 0:
            return []

        # Narrows to unfinished runs first, from the two partial indexes
        # in schema.sql, and only then looks up each one's newest event.
        # Finished runs are nearly the whole table in a system that has
        # been up for a while, and this runs on every poll. The type
        # names are literals, not a parameter, because Postgres matches a
        # partial index against the query text.
        #
        # Note this compares the app-set created_at against the database
        # clock (now()). Clock skew between an application host and the
        # database shifts the effective staleness threshold slightly;
        # harmless here because racing workers are already safe, but
        # worth knowing before tightening the threshold.
        rows = await self._pool.fetch(
            """
            SELECT started.run_id
            FROM events started
            CROSS JOIN LATERAL (
                SELECT type, created_at
                FROM events
                WHERE run_id = started.run_id
                ORDER BY seq DESC
                LIMIT 1
            ) latest
            WHERE started.seq = 0
              AND NOT EXISTS (
                  SELECT 1 FROM events ended
                  WHERE ended.run_id = started.run_id
                    AND ended.type IN ('RunCompleted', 'RunFailed')
              )
              AND latest.type <> ALL($1::text[])
              AND (
                  latest.type = ANY($2::text[])
                  OR latest.created_at < now() - make_interval(secs => $3)
              )
            ORDER BY latest.created_at
            LIMIT $4
            """,
            list(TERMINAL_OR_PARKED_EVENT_TYPES),
            list(NO_WORKER_HOLDING_EVENT_TYPES),
            stale_after_seconds,
            limit,
        )
        return [row["run_id"] for row in rows]

    async def find_awaiting_approval(
        self, *, limit: int = 100
    ) -> list[tuple[UUID, ApprovalRequested]]:
        if limit <= 0:
            return []

        # An ApprovalRequested with nothing after it: found from the
        # partial index on type, then checked against the primary key.
        rows = await self._pool.fetch(
            """
            SELECT run_id, seq, type, payload, created_at
            FROM events asked
            WHERE type = 'ApprovalRequested'
              AND NOT EXISTS (
                  SELECT 1 FROM events later
                  WHERE later.run_id = asked.run_id AND later.seq > asked.seq
              )
            ORDER BY created_at
            LIMIT $1
            """,
            limit,
        )
        results: list[tuple[UUID, ApprovalRequested]] = []
        for row in rows:
            event = self._row_to_event(row)
            assert isinstance(event, ApprovalRequested)
            results.append((row["run_id"], event))
        return results

    @staticmethod
    def _row_to_event(row: asyncpg.Record) -> Event:
        return payload_to_event(
            json.loads(row["payload"]),
            seq=row["seq"],
            type=row["type"],
            created_at=row["created_at"],
        )
