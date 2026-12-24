import logging
import secrets
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, field_validator

from durable_agents.events import ApprovalDenied, ApprovalGranted, RunStarted
from durable_agents.guardrails.decisions import get_profile
from durable_agents.state import RunState, RunStatus, rebuild_state
from durable_agents.storage.protocol import ConcurrencyConflict, EventStore

logger = logging.getLogger(__name__)


class PendingApprovalResponse(BaseModel):
    approval_seq: int
    """Send this back when approving or denying, to say which request the
    decision is about.
    """
    tool: str
    arguments: dict[str, Any]
    reason: str


class PendingApprovalListItem(BaseModel):
    run_id: UUID
    approval_seq: int
    tool: str
    arguments: dict[str, Any]
    reason: str


class RunStatusResponse(BaseModel):
    run_id: UUID
    status: RunStatus
    step: int
    total_tokens: int
    total_cost_usd: Decimal
    pending_approval: PendingApprovalResponse | None
    final_answer: str | None
    failure_reason: str | None


class StartRunRequest(BaseModel):
    """Validated here rather than at execution time, because a run is
    recorded into an append-only log: a value accepted now can never be
    corrected, and the run it produces fails on its first execution with
    a reason ("max_steps_exceeded") describing a cap that was never
    reachable. A 422 at submission is far kinder than a 201 followed by
    a corpse.
    """

    goal: str = Field(min_length=1, max_length=100_000)
    requested_by: str = Field(default="unknown", max_length=500)
    system_prompt: str | None = Field(default=None, max_length=100_000)
    """Left out, the run gets create_app's default_system_prompt."""
    model: str | None = Field(default=None, max_length=200)
    """A label recorded on the run. It does not choose the model: that is
    set by the LLMClient of whichever worker executes the run.
    """
    max_steps: int | None = Field(default=None, ge=1, le=10_000)
    max_cost_usd: Decimal | None = Field(default=None, gt=0, le=Decimal("1000000"))
    guardrail_profile: str | None = None

    @field_validator("guardrail_profile")
    @classmethod
    def _known_profile(cls, value: str | None) -> str | None:
        # get_profile raises on an unknown name, but only when the run is
        # executed — which for an API-created run is inside a worker,
        # where it fails on every poll forever, logging a stack trace
        # each time and never reaching a terminal state.
        if value is not None:
            get_profile(value)
        return value


class ApproveRequest(BaseModel):
    approver: str
    approval_seq: int
    """From the pending approval being answered. Required, because a run
    can be approved, continue, and park on something else between a person
    reading a request and their click arriving.
    """


class DenyRequest(BaseModel):
    approver: str
    approval_seq: int
    reason: str


def get_store(request: Request) -> EventStore:
    return request.app.state.store  # type: ignore[no-any-return]


async def _load_state(run_id: UUID, store: EventStore) -> tuple[RunState, int]:
    """Returns the rebuilt state plus the event count (== next expected seq)."""
    events = await store.read(run_id)
    if not events:
        raise HTTPException(status_code=404, detail="run not found")
    return rebuild_state(events), len(events)


def _check_answers_pending(state: RunState, approval_seq: int) -> None:
    pending = state.pending_approval
    if pending is None:
        raise HTTPException(
            status_code=409, detail=f"run is not awaiting approval (status={state.status})"
        )
    if pending.requested_at_seq != approval_seq:
        raise HTTPException(
            status_code=409,
            detail=(
                f"the request at seq {approval_seq} is no longer pending; "
                f"the run is now waiting on seq {pending.requested_at_seq}"
            ),
        )


def _status_response(run_id: UUID, state: RunState) -> RunStatusResponse:
    return RunStatusResponse(
        run_id=run_id,
        status=state.status,
        step=state.step,
        total_tokens=state.total_tokens,
        total_cost_usd=state.total_cost_usd,
        pending_approval=(
            PendingApprovalResponse(
                approval_seq=state.pending_approval.requested_at_seq,
                tool=state.pending_approval.tool,
                arguments=state.pending_approval.arguments,
                reason=state.pending_approval.reason,
            )
            if state.pending_approval is not None
            else None
        ),
        final_answer=state.final_answer,
        failure_reason=state.failure_reason,
    )


def create_app(
    store: EventStore,
    *,
    default_model: str = "unspecified",
    default_max_steps: int = 25,
    default_max_cost_usd: Decimal = Decimal("1.00"),
    default_guardrail_profile: str = "validation",
    default_system_prompt: str = "",
    api_key: str | None = None,
) -> FastAPI:
    """The HTTP API over a store.

    Give default_system_prompt the same prompt as the Runtime your workers
    use. A run carries its own prompt from the moment it is recorded, and
    nothing here can see that Runtime.

    With api_key set, every endpoint requires `Authorization: Bearer
    <key>`. It is one shared key: it says the caller is allowed in, not
    who they are, and `approver` is recorded as sent. Put real user
    authentication in front if approvals have to be attributable.
    """

    get_profile(default_guardrail_profile)
    bearer = HTTPBearer(auto_error=False)

    async def require_key(
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    ) -> None:
        if api_key is None:
            return
        sent = credentials.credentials if credentials is not None else ""
        # Compared as bytes: compare_digest refuses non-ASCII str.
        if not secrets.compare_digest(sent.encode("utf-8"), api_key.encode("utf-8")):
            raise HTTPException(
                status_code=401,
                detail="missing or invalid API key",
                headers={"WWW-Authenticate": "Bearer"},
            )

    if api_key is None:
        logger.warning(
            "the durable-agents API has no api_key: anyone who can reach it can "
            "start runs and approve pending actions"
        )
    elif not api_key:
        raise ValueError("api_key must not be empty; pass None to run without one")

    app = FastAPI(title="durable-agents", dependencies=[Depends(require_key)])
    app.state.store = store

    @app.post("/runs", status_code=201, response_model=RunStatusResponse)
    async def start_run(
        body: StartRunRequest, store: EventStore = Depends(get_store)
    ) -> RunStatusResponse:
        # Records only — does not execute. An agent run can take minutes;
        # blocking an HTTP request for that is fragile against timeouts,
        # load balancers, and retries, and matches how approve/deny
        # already work here (they record a decision, a separate process
        # does the resuming). This mirrors Runtime.create(), not
        # Runtime.start() — see DECISIONS.md's "API surface" section for
        # the reasoning.
        run_id = uuid4()
        started = RunStarted(
            seq=0,
            created_at=datetime.now(timezone.utc),
            goal=body.goal,
            model=body.model or default_model,
            system_prompt=(
                default_system_prompt if body.system_prompt is None else body.system_prompt
            ),
            max_steps=body.max_steps if body.max_steps is not None else default_max_steps,
            max_cost_usd=(
                body.max_cost_usd if body.max_cost_usd is not None else default_max_cost_usd
            ),
            requested_by=body.requested_by,
            guardrail_profile=body.guardrail_profile or default_guardrail_profile,
        )
        await store.append(run_id, 0, started)
        return _status_response(run_id, rebuild_state([started]))

    @app.get("/approvals", response_model=list[PendingApprovalListItem])
    async def list_pending_approvals(
        limit: int = Query(default=100, ge=1, le=1000),
        store: EventStore = Depends(get_store),
    ) -> list[PendingApprovalListItem]:
        # An approver's dashboard needs to discover what needs a
        # decision without already knowing a run_id for each one — that
        # is the whole reason this exists. A dedicated resource rather
        # than a filtered /runs, since this queue is not "runs,
        # restricted somehow" — it's its own thing, and /runs?status=...
        # would misleadingly read as a general run-lister that 400s on
        # every value but one.
        pending = await store.find_awaiting_approval(limit=limit)
        return [
            PendingApprovalListItem(
                run_id=run_id,
                approval_seq=event.seq,
                tool=event.tool,
                arguments=event.arguments,
                reason=event.reason,
            )
            for run_id, event in pending
        ]

    @app.get("/runs/{run_id}", response_model=RunStatusResponse)
    async def get_run_status(
        run_id: UUID, store: EventStore = Depends(get_store)
    ) -> RunStatusResponse:
        state, _next_seq = await _load_state(run_id, store)
        return _status_response(run_id, state)

    @app.post("/runs/{run_id}/approve", status_code=204)
    async def approve_run(
        run_id: UUID, body: ApproveRequest, store: EventStore = Depends(get_store)
    ) -> None:
        state, next_seq = await _load_state(run_id, store)
        _check_answers_pending(state, body.approval_seq)
        try:
            await store.append(
                run_id,
                next_seq,
                ApprovalGranted(
                    seq=next_seq, created_at=datetime.now(timezone.utc), approver=body.approver
                ),
            )
        except ConcurrencyConflict as exc:
            raise HTTPException(
                status_code=409, detail="run state changed concurrently, retry"
            ) from exc

    @app.post("/runs/{run_id}/deny", status_code=204)
    async def deny_run(
        run_id: UUID, body: DenyRequest, store: EventStore = Depends(get_store)
    ) -> None:
        state, next_seq = await _load_state(run_id, store)
        _check_answers_pending(state, body.approval_seq)
        try:
            await store.append(
                run_id,
                next_seq,
                ApprovalDenied(
                    seq=next_seq,
                    created_at=datetime.now(timezone.utc),
                    approver=body.approver,
                    reason=body.reason,
                ),
            )
        except ConcurrencyConflict as exc:
            raise HTTPException(
                status_code=409, detail="run state changed concurrently, retry"
            ) from exc

    return app
