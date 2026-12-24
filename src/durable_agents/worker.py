import asyncio
import logging
import time
from dataclasses import dataclass
from uuid import UUID

from durable_agents.runtime import Runtime

logger = logging.getLogger(__name__)


@dataclass
class _Failure:
    count: int
    retry_at: float


class Worker:
    """Polls for runs that need work and resumes them.

    This is what turns durability into recovery. Without it, a run whose
    process died sits in the log forever until a human notices and calls
    resume() by hand — the log is durable, but nothing is self-healing.
    With a Worker running, a process can be killed mid-tool-call and
    something else picks the run up and finishes it, with the
    idempotency keys already in the log making sure no side effect
    happens twice.

    A worker and a recovery sweeper are the same mechanism — find a
    run_id, call resume() — differing only in how long a run must be
    quiet before it's considered abandoned, so this is one class with
    that duration as a parameter. Run one instance and it does both
    jobs, or run two with different thresholds to separate them.

    Nothing here is specific to any agent: a Worker takes a Runtime,
    which already carries the tools and LLM client the consumer
    configured.

    Up to max_concurrency runs are worked on at once, on one event loop.
    Agent work is nearly all waiting on a network, so that costs little,
    and it keeps one slow run from holding up the rest. A tool that
    blocks the loop (time.sleep, a synchronous client) still stalls every
    run here.

    A run whose resume() raises is retried after a delay that doubles
    each time, up to max_failure_backoff_seconds. It is not marked failed:
    the usual causes (a database outage, a deployment missing a tool) are
    this process's problem and not the run's, and RunFailed could never
    be taken back.
    """

    def __init__(
        self,
        runtime: Runtime,
        *,
        stale_after_seconds: float = 60.0,
        poll_interval_seconds: float = 1.0,
        batch_size: int = 10,
        max_concurrency: int = 10,
        max_failure_backoff_seconds: float = 300.0,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError(f"max_concurrency must be at least 1, got {max_concurrency}")
        self._runtime = runtime
        self._stale_after_seconds = stale_after_seconds
        self._poll_interval_seconds = poll_interval_seconds
        self._batch_size = batch_size
        self._max_concurrency = max_concurrency
        self._max_failure_backoff_seconds = max_failure_backoff_seconds
        self._active: dict[UUID, asyncio.Task[bool]] = {}
        self._failures: dict[UUID, _Failure] = {}

    async def poll_once(self) -> list[UUID]:
        """One pass: find resumable runs, resume each, return what was
        worked on once all of them are done.

        Separate from run_forever() so tests (and anything wanting its
        own scheduling) can drive a single pass without an infinite
        loop.
        """

        started: list[tuple[UUID, asyncio.Task[bool]]] = []
        queue = await self._find_work(self._batch_size)
        try:
            for run_id in queue:
                while len(self._active) >= self._max_concurrency:
                    await asyncio.wait(
                        self._active.values(), return_when=asyncio.FIRST_COMPLETED
                    )
                started.append((run_id, self._start(run_id)))
            results = await asyncio.gather(*(task for _, task in started))
        except asyncio.CancelledError:
            await self._cancel_active()
            raise
        return [run_id for (run_id, _), worked in zip(started, results) if worked]

    async def run_forever(self, *, stop: asyncio.Event | None = None) -> None:
        """Poll until `stop` is set (or forever, if none is given).

        Runs are worked on in the background while polling continues, so
        a run that takes an hour does not delay a new one by an hour.
        Stopping waits for the runs in progress; cancelling this task
        cancels them too, and they are recovered later like any crash.
        """

        stop = stop or asyncio.Event()
        logger.info(
            "worker started (poll every %.1fs, treating runs quiet for %.1fs as abandoned)",
            self._poll_interval_seconds,
            self._stale_after_seconds,
        )
        try:
            while not stop.is_set():
                try:
                    free = self._max_concurrency - len(self._active)
                    for run_id in await self._find_work(min(free, self._batch_size)):
                        self._start(run_id)
                except Exception:
                    # Covers failures of the polling query itself (e.g. the
                    # database going away), as opposed to a single run
                    # failing, which _work already handles. Keep looping so
                    # the worker recovers when the database comes back
                    # rather than needing a restart.
                    logger.exception("worker poll failed; continuing")

                try:
                    await asyncio.wait_for(stop.wait(), timeout=self._poll_interval_seconds)
                except TimeoutError:
                    pass
            await asyncio.gather(*self._active.values())
        except asyncio.CancelledError:
            await self._cancel_active()
            raise

        logger.info("worker stopped")

    async def _find_work(self, limit: int) -> list[UUID]:
        """Resumable runs, minus those already in progress here and those
        waiting out a failure.

        Asks the store for enough extra to cover everything it might have
        to skip. The store returns oldest first and a failing run never
        gets newer, so with a plain limit a handful of them would fill
        every batch and no other run would ever be reached.
        """

        if limit <= 0:
            return []
        now = time.monotonic()
        waiting = {run_id for run_id, f in self._failures.items() if f.retry_at > now}
        skip = waiting | self._active.keys()
        found = await self._runtime.store.find_resumable_runs(
            stale_after_seconds=self._stale_after_seconds, limit=limit + len(skip)
        )
        # A failed run that is due but no longer listed was finished by
        # some other process, or by a person.
        if len(found) < limit + len(skip):
            listed = set(found)
            for run_id in [r for r in self._failures if r not in skip and r not in listed]:
                del self._failures[run_id]
        return [run_id for run_id in found if run_id not in skip][:limit]

    def _start(self, run_id: UUID) -> asyncio.Task[bool]:
        task = asyncio.create_task(self._work(run_id))
        self._active[run_id] = task
        task.add_done_callback(lambda _task: self._active.pop(run_id, None))
        return task

    async def _work(self, run_id: UUID) -> bool:
        try:
            state = await self._runtime.resume(run_id)
        except Exception:
            # One poisoned run must not take the worker down with it —
            # that would turn a single bad run into an outage for every
            # other run in the system.
            previous = self._failures.get(run_id)
            count = previous.count + 1 if previous else 1
            delay = min(2.0 ** min(count - 1, 30), self._max_failure_backoff_seconds)
            self._failures[run_id] = _Failure(count, time.monotonic() + delay)
            logger.exception(
                "worker failed while resuming run %s (failure %d, next try in %.0fs)",
                run_id,
                count,
                delay,
            )
            return False
        self._failures.pop(run_id, None)
        logger.info("worker advanced run %s to status=%s", run_id, state.status)
        return True

    async def _cancel_active(self) -> None:
        tasks = list(self._active.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
