import asyncio
import json
import logging
import math
import os
import signal
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, assert_never
from uuid import UUID

from pydantic import ValidationError

from durable_agents.events import (
    ApprovalRequested,
    Event,
    GuardrailLayer,
    GuardrailTriggered,
    LLMCallCompleted,
    LLMCallFailed,
    LLMCallRequested,
    RunCompleted,
    RunFailed,
    RunFailureReason,
    ToolCallCompleted,
    ToolCallFailed,
    ToolCallInvocation,
    ToolCallRequested,
)
from durable_agents.guardrails.decisions import GuardrailProfile, decide, get_profile
from durable_agents.guardrails.input_scan import scan_input
from durable_agents.guardrails.output_validate import validate_output
from durable_agents.guardrails.patterns import PIIVault, redact_injections, scan_pii
from durable_agents.guardrails.run_level import detect_escalation, detect_loop
from durable_agents.guardrails.tool_result_scan import scan_tool_result, wrap_untrusted
from durable_agents.guardrails.types import GuardMatch
from durable_agents.llm.protocol import LLMClient
from durable_agents.state import InFlightOp, Message, RunState, rebuild_state, unanswered_calls
from durable_agents.storage.codec import storable_text
from durable_agents.storage.protocol import ConcurrencyConflict, EventStore
from durable_agents.tools.registry import Tool, idempotency_key


@dataclass(frozen=True)
class CallLLM:
    pass


@dataclass(frozen=True)
class ExecuteTool:
    tool_call: ToolCallInvocation


@dataclass(frozen=True)
class Finish:
    final_answer: str


Decision = CallLLM | ExecuteTool | Finish

# No handler is attached here on purpose: configuring output is the
# consuming application's job, not a library's.
logger = logging.getLogger(__name__)

# What different providers call "I was cut off", as opposed to "I'm done".
_INCOMPLETE_STOP_REASONS = frozenset({"length", "max_tokens", "content_filter", "refusal"})


class MissingToolError(RuntimeError):
    """This process was asked to continue a run that needs a tool it does
    not have.

    Raised and not recorded: the run is fine, this process is configured
    wrong, and one that has the tool can still finish it.
    """

    def __init__(self, run_id: UUID, tool_name: str) -> None:
        super().__init__(
            f"run {run_id} needs the tool {tool_name!r}, which is not registered here; "
            f"resume it from a process that has it"
        )
        self.run_id = run_id
        self.tool_name = tool_name


def _now() -> datetime:
    """Read when an event is recorded, never earlier: a timestamp taken
    before a slow call dates its outcome to before it happened.
    """

    return datetime.now(timezone.utc)


def _describe_error(exc: BaseException) -> str:
    # Some exceptions, TimeoutError for one, have no message.
    return _safe_str(exc) or type(exc).__name__


def _map_leaves(value: Any, fn: Callable[[str], str]) -> Any:
    """Apply a text transformation to every value inside JSON-like data.

    Numbers are included, because a card number is as likely to arrive as
    one, but a number fn leaves alone keeps its type.
    """

    if isinstance(value, str):
        return fn(value)
    if isinstance(value, int) and not isinstance(value, bool):
        text = str(value)
        changed = fn(text)
        return value if changed == text else changed
    if isinstance(value, dict):
        return {k: _map_leaves(v, fn) for k, v in value.items()}
    if isinstance(value, list):
        return [_map_leaves(v, fn) for v in value]
    return value


def _with_unique_ids(calls: list[ToolCallInvocation], seq: int) -> list[ToolCallInvocation]:
    """Give calls that share an id, or have none, one of their own.

    Results are matched to calls by id, so two calls sharing one were
    both answered by the first result and the second never ran. The new
    id is what gets sent back to the provider for call and result alike,
    so the conversation stays consistent.
    """

    used = {call.id for call in calls}
    seen: set[str] = set()
    unique: list[ToolCallInvocation] = []
    for i, call in enumerate(calls):
        if not call.id or call.id in seen:
            new_id = f"call_{seq}_{i}"
            while new_id in used:
                new_id += "_"
            used.add(new_id)
            call = call.model_copy(update={"id": new_id})
        seen.add(call.id)
        unique.append(call)
    return unique


def decide_next_action(state: RunState) -> Decision:
    """Pure: given the current state, what should happen next?

    No I/O, no clock, no randomness — kept separate from the impure
    orchestrator so this stays as easy to unit test as rebuild_state. Only ever called
    when state.in_flight is None — the caller (Orchestrator.run) reconciles
    any in-flight operation before this is reached.

    A model may ask for several tools in one response, and every one of
    them must get a result before it is called again — both because the
    caller genuinely wanted all of that work done, and because providers
    reject a conversation where an assistant's tool_calls aren't each
    answered. So this walks back to the most recent assistant turn and
    returns the first call in it that nothing has answered yet, one per
    iteration; only once the whole batch is answered does the model get
    called again.

    Executing them one at a time rather than concurrently is deliberate:
    it keeps exactly one operation in flight, so crash recovery stays the
    single-dangling-Requested case it has always been. Running a batch
    concurrently is an optimisation, and it would make recovery
    materially harder.
    """

    if state.status == "not_started":
        raise ValueError("cannot decide an action for a run with no RunStarted event yet")

    assistant_index = _last_assistant_index(state.messages)
    if assistant_index is None:
        return CallLLM()

    assistant = state.messages[assistant_index]
    if not assistant.tool_calls:
        return Finish(final_answer=assistant.content or "")

    unanswered = unanswered_calls(assistant.tool_calls, state.messages[assistant_index + 1 :])
    if unanswered:
        return ExecuteTool(tool_call=unanswered[0])
    return CallLLM()


def _last_assistant_index(messages: list[Message]) -> int | None:
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].role == "assistant":
            return i
    return None


def _tool_schemas(tools: dict[str, Tool]) -> list[dict[str, Any]]:
    """A neutral shape (name, description, a plain JSON schema under
    parameters) — not any one provider's wire format. Anthropic wants
    input_schema, OpenAI wants this wrapped in {"type": "function",
    "function": {...}}; translating that is each LLMClient
    implementation's job, so this stays provider-agnostic rather than
    baking one vendor's field name into the orchestrator itself.
    """

    return [
        {"name": t.name, "description": t.description, "parameters": t.parameters}
        for t in tools.values()
    ]


_MAX_RESULT_DEPTH = 20


def _json_safe(value: Any, depth: int = 0) -> Any:
    """Convert a value into something JSON — and therefore JSONB — can
    actually hold, preserving structure wherever possible.

    Anything unrecognised becomes its string form rather than raising,
    because the caller has already caused a side effect by the time this
    runs. Depth is capped so a deeply nested or self-referencing result
    degrades to a string instead of exhausting the stack.
    """

    if depth > _MAX_RESULT_DEPTH:
        return _safe_str(value)
    # bool first: it is a subclass of int, and both are JSON-native.
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, str):
        return storable_text(value)
    if isinstance(value, float):
        # NaN and Infinity are what Python's json emits by default and
        # what Postgres then rejects outright — "invalid input syntax for
        # type json" at the moment the outcome is being recorded, which
        # is the worst possible time to fail.
        return value if math.isfinite(value) else _safe_str(value)
    if isinstance(value, dict):
        return {_safe_str(k): _json_safe(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(v, depth + 1) for v in value]
    # Decimal, datetime, UUID, bytes, dataclasses, anything of the
    # caller's own.
    return _safe_str(value)


def _safe_str(value: Any) -> str:
    try:
        return storable_text(str(value))
    except Exception:  # a __str__ of someone else's making
        return f"<unrepresentable {type(value).__name__}>"


def normalize_tool_result(result: Any) -> dict[str, Any]:
    """Whatever a tool returned, as a dict that can be recorded.

    A tool is ordinary application code and returns ordinary Python: a
    string, None, a list, a dict holding a Decimal or a datetime. Every
    one of those used to raise while building ToolCallCompleted or while
    serialising it — *after* the tool had already run. The exception
    escaped run(), so nothing recorded the outcome, the log kept a
    dangling ToolCallRequested, and a Worker read that as "unfinished"
    and called the tool again. Every poll. Forever.

    That is the exact failure this project exists to prevent, so the one
    rule here is that this function never raises: a result that cannot be
    represented faithfully is recorded approximately, and the run
    continues. A non-dict is wrapped as {"result": ...} so the recorded
    shape is always an object, which is what the event schema and the
    conversation history both expect.
    """

    candidate = result if isinstance(result, dict) else {"result": result}
    safe = _json_safe(candidate)
    if not isinstance(safe, dict):  # pragma: no cover — _json_safe keeps dicts as dicts
        return {"result": _safe_str(result)}
    return safe


def _estimate_tokens(messages: Sequence[Message]) -> int:
    """Rough pre-call estimate only — the real count comes back with the
    response. ~4 characters per token is a common English-text
    approximation, good enough to size a request with.
    """

    total_chars = 0
    for message in messages:
        total_chars += len(message.content or "")
        for call in message.tool_calls or []:
            total_chars += len(call.name) + len(json.dumps(call.arguments))
    return total_chars // 4


_OMITTED_RESULT = "[earlier tool result omitted to fit the context window]"


def fit_context(messages: list[Message], max_tokens: int) -> list[Message]:
    """Drop the oldest tool results until the conversation fits.

    Contents are replaced, not messages removed: providers reject a
    conversation where a tool call has no answer. The goal, the model's
    own words and the results it has not seen yet are always kept, so
    this can still end up over budget, in which case the provider gets
    to say so.
    """

    fitted = list(messages)
    excess = _estimate_tokens(fitted) - max_tokens
    latest_turn = _last_assistant_index(fitted) or 0
    for i in range(latest_turn):
        if excess <= 0:
            break
        content = fitted[i].content or ""
        if fitted[i].role == "tool" and len(content) > len(_OMITTED_RESULT):
            fitted[i] = replace(fitted[i], content=_OMITTED_RESULT)
            excess -= (len(content) - len(_OMITTED_RESULT)) // 4
    return fitted


class Orchestrator:
    """The agent loop.

    Reloads events and rebuilds state at the top of every iteration, on
    purpose: it proves the loop holds no hidden memory, and it means
    normal operation and crash recovery run through the exact same code
    path. A dangling Requested event looks identical whether this process
    appended it a moment ago or a different process appended it and then
    died — rebuild_state can't tell the difference, and neither does this
    loop. It just finishes whatever's in flight.

    Exactly one operation is in flight at a time, including when a model
    asks for several tools at once — those are executed one after another,
    each with its own Requested/Completed pair. See decide_next_action.
    """

    def __init__(
        self,
        store: EventStore,
        llm: LLMClient,
        tools: dict[str, Tool],
        max_llm_attempts: int = 3,
        max_tool_attempts: int = 3,
        retry_base_delay_seconds: float = 1.0,
        policy_caps: Mapping[str, Mapping[str, float]] | None = None,
        max_context_tokens: int | None = None,
        kill_after_seq: int | None = None,
        kill_after_tool_execution_seq: int | None = None,
    ) -> None:
        self._store = store
        self._llm = llm
        self._tools = tools
        # Retry budgets are per-operation, counted from the event log
        # (RunState.in_flight.attempts) rather than a local variable, so
        # a resumed process inherits the budget a dead one had already
        # spent instead of starting over.
        #
        # Every exception is treated as retryable: distinguishing a
        # transient 429 from a permanent 400 needs provider-specific
        # knowledge this layer deliberately doesn't have. A bounded
        # budget makes retrying a non-transient error merely wasteful
        # rather than unsafe, and tool retries reuse the original
        # idempotency_key so a repeat can't double-charge.
        self._max_llm_attempts = max_llm_attempts
        self._max_tool_attempts = max_tool_attempts
        self._retry_base_delay_seconds = retry_base_delay_seconds
        self._policy_caps = policy_caps or {}
        self._max_context_tokens = max_context_tokens
        # Chaos-testing hooks only — both None in every normal path, since
        # nothing sets them unless a test explicitly asks for a kill point.
        # Passed explicitly rather than read from an env var here, to keep
        # this class itself unaware of any particular env var name (the
        # chaos test's own runner script owns that lookup).
        #
        # Two separate hooks, not one, because they test genuinely
        # different gaps: kill_after_seq fires right after an event is
        # durably recorded (e.g. right after ToolCallRequested — the tool
        # was never actually called yet, so a resumed reconcile calls it
        # exactly once). kill_after_tool_execution_seq fires right after
        # a tool's side effect actually ran but before its Completed is
        # recorded — the side effect already happened once; a resumed
        # reconcile calls the tool again, and only the idempotency key
        # stops that from becoming a second real refund. There is no
        # event seq that identifies that second moment on its own, since
        # it happens inside one reconcile() call between two appends.
        self._kill_after_seq = kill_after_seq
        self._kill_after_tool_execution_seq = kill_after_tool_execution_seq

    async def _backoff(self, attempts: int) -> None:
        """Exponential, applied before a retry rather than after a
        failure — so a process that resumes someone else's half-retried
        operation still waits, instead of hammering a provider that was
        already failing. No jitter yet: worth adding once many runs
        retry concurrently, but it would only add nondeterminism to
        tests today.
        """

        if attempts <= 0 or self._retry_base_delay_seconds <= 0:
            return
        delay = self._retry_base_delay_seconds * (2 ** (attempts - 1))
        logger.info("backing off %.2fs before retry attempt %d", delay, attempts + 1)
        await asyncio.sleep(delay)

    def _maybe_chaos_kill(self) -> None:
        # SIGKILL doesn't exist on Windows. os.kill() there calls
        # TerminateProcess for anything except Ctrl+C/Ctrl+Break — a
        # genuinely abrupt kill (verified: no code after this line runs),
        # just not literally named SIGKILL on this platform.
        kill_signal = getattr(signal, "SIGKILL", signal.SIGTERM)
        os.kill(os.getpid(), kill_signal)

    def _policy_caps_for(self, profile: GuardrailProfile) -> dict[str, dict[str, float]]:
        """The profile's caps with the consumer's own merged over them."""

        caps = {tool: dict(limits) for tool, limits in profile.policy_caps.items()}
        for tool_name, limits in self._policy_caps.items():
            caps[tool_name] = {**caps.get(tool_name, {}), **limits}
        return caps

    def _vault_for(self, state: RunState, profile: GuardrailProfile) -> PIIVault:
        """The numbering the model has been shown so far, so a placeholder
        in a recorded guardrail hit means the same thing it means there.
        """

        vault = PIIVault()
        self._sanitize_for_llm(state.messages, profile, vault)
        return vault

    def _sanitize_for_llm(
        self, messages: list[Message], profile: GuardrailProfile, vault: PIIVault | None = None
    ) -> list[Message]:
        """Applied only to what's sent to the LLM, never to state.messages
        itself — the stored history stays the raw ground truth an
        auditor can trust; this exists purely at the provider boundary.

        Recomputed fresh on every call rather than redacted once and
        persisted: a tool result from step 1 still needs to be delimited
        when the full history is resent at step 5. Messages are only ever
        added at the end, so walking them in order gives every value the
        same placeholder each time.

        Assistant turns are redacted too. They hold real values, because
        placeholders are restored before a response is recorded.

        Everything here follows the profile. The "off" profile leaves
        what the model sees exactly as the log recorded it, which is what
        "off" has to mean for it to be worth having.
        """

        shared = vault if vault is not None else PIIVault()

        def redact(text: str) -> str:
            if not profile.pii_detection:
                return text
            _matches, redacted = scan_pii(text, vault=shared)
            return redacted

        def redact_untrusted(text: str) -> str:
            text = redact(text)
            if not profile.injection_patterns:
                return text
            return redact_injections(text, lambda match: decide(match, profile) == "REDACT")

        sanitized: list[Message] = []
        for message in messages:
            content = message.content
            if message.role == "assistant":
                sanitized.append(
                    replace(
                        message,
                        content=redact(content) if content else content,
                        tool_calls=[
                            call.model_copy(
                                update={"arguments": _map_leaves(call.arguments, redact)}
                            )
                            for call in message.tool_calls
                        ]
                        if message.tool_calls
                        else message.tool_calls,
                    )
                )
            elif content is not None:
                content = redact_untrusted(content)
                if message.role == "tool" and profile.delimit_tool_results:
                    content = wrap_untrusted(message.tool_name or "unknown", content)
                sanitized.append(replace(message, content=content))
            else:
                sanitized.append(message)
        return sanitized

    def _guardrail_events(
        self,
        run_id: UUID,
        seq: int,
        layer: GuardrailLayer,
        step: int,
        matches: list[GuardMatch],
        profile: GuardrailProfile,
    ) -> tuple[list[Event], str]:
        """One GuardrailTriggered per match, numbered from seq, and the
        worst action among them — one BLOCK is enough to stop regardless
        of what any other match alone decided.

        Builds the events without appending them: they go into the log
        together with whatever was decided because of them, or not at all.
        """

        severity = {"ALLOW": 0, "REDACT": 1, "ESCALATE": 2, "BLOCK": 3}
        worst = "ALLOW"
        events: list[Event] = []
        # Detections from a layer this profile has switched off are
        # dropped here rather than at each call site, so every path gets
        # the filter and none can forget it. Nothing is appended for
        # them: an audit trail should record the checks that were
        # actually made, not a run of ALLOWs from checks that weren't.
        for match in [m for m in matches if profile.considers(m.rule)]:
            action = decide(match, profile)
            if action in ("BLOCK", "ESCALATE"):
                logger.warning(
                    "guardrail %s on run %s: %s rule=%s detail=%s",
                    action,
                    run_id,
                    layer,
                    match.rule,
                    match.detail,
                )
            else:
                logger.debug("guardrail %s on run %s: %s", action, run_id, match.rule)
            events.append(
                GuardrailTriggered(
                    seq=seq + len(events),
                    created_at=_now(),
                    layer=layer,
                    rule=match.rule,
                    action=action,
                    step=step,
                    detail=match.detail,
                    latency_ms=0,
                )
            )
            if severity[action] > severity[worst]:
                worst = action
        return events, worst

    async def _append(self, run_id: UUID, seq: int, *events: Event) -> bool:
        """Append events as one unit. False if another worker got there first.

        Losing that race needs no handling by the caller: whatever the
        winner appended is now the truth, and every caller falls through
        to the top of run()'s loop, which re-reads the log and re-decides.
        What matters is that a loser writes *nothing*. Everything one
        decision produces has to go through a single call here, since
        appending the second half after the first half lost would record
        a conclusion about a log that has moved on.
        """

        try:
            if len(events) == 1:
                await self._store.append(run_id, seq, events[0])
            else:
                await self._store.append_many(run_id, seq, events)
        except ConcurrencyConflict:
            return False
        if self._kill_after_seq is not None and any(
            e.seq == self._kill_after_seq for e in events
        ):
            self._maybe_chaos_kill()
        return True

    async def run(self, run_id: UUID) -> RunState:
        # Seqs of the Requested events THIS call appended. An in-flight op
        # not among them was already dangling, so finishing it is a real
        # recovery. Local to the call because one Orchestrator serves many
        # runs at once, and seqs from different runs collide.
        requested: set[int] = set()
        while True:
            events = await self._store.read(run_id)
            state = rebuild_state(events)
            next_seq = len(events)

            if state.status in ("completed", "failed", "awaiting_approval"):
                logger.info(
                    "run %s returning with status=%s at step %d (%d events)",
                    run_id,
                    state.status,
                    state.step,
                    len(events),
                )
                return state

            if state.in_flight is not None:
                recovered = state.in_flight.seq not in requested
                if recovered:
                    logger.info(
                        "run %s recovering in-flight %s op from seq %d (%d prior attempts)",
                        run_id,
                        state.in_flight.kind,
                        state.in_flight.seq,
                        state.in_flight.attempts,
                    )
                await self._reconcile(run_id, next_seq, state, recovered)
                continue

            decision = decide_next_action(state)
            match decision:
                case CallLLM():
                    await self._request_llm_call(run_id, next_seq, state, requested)
                case ExecuteTool(tool_call=tool_call):
                    await self._request_tool_call(run_id, next_seq, state, tool_call, requested)
                case Finish(final_answer=final_answer):
                    await self._finish(run_id, next_seq, state, final_answer)
                case _:
                    assert_never(decision)

    async def _finish(
        self, run_id: UUID, next_seq: int, state: RunState, final_answer: str
    ) -> None:
        if (state.last_stop_reason or "").lower() in _INCOMPLETE_STOP_REASONS:
            # The text so far stays readable on the LLMCallCompleted. What
            # it must not become is final_answer on a "completed" run: a
            # caller acting on that has no way to tell half a sentence
            # from a whole one.
            await self._append(
                run_id,
                next_seq,
                RunFailed(
                    seq=next_seq,
                    created_at=_now(),
                    reason="incomplete_response",
                    detail=f"the model stopped early (stop_reason={state.last_stop_reason})",
                ),
            )
            return
        await self._append(
            run_id,
            next_seq,
            RunCompleted(
                seq=next_seq,
                created_at=_now(),
                final_answer=final_answer,
                total_steps=state.step,
                total_tokens=state.total_tokens,
                total_cost_usd=state.total_cost_usd,
            ),
        )

    async def _request_llm_call(
        self, run_id: UUID, next_seq: int, state: RunState, requested: set[int]
    ) -> None:
        # Caps gate starting another model call and nothing else. That is
        # the only thing that spends either budget, and checking them any
        # earlier fails a run whose answer has already been paid for, or
        # one whose last permitted call was requested but not yet made.
        exceeded: RunFailureReason | None = None
        if state.max_steps is not None and state.step >= state.max_steps:
            exceeded = "max_steps_exceeded"
        elif state.max_cost_usd is not None and state.total_cost_usd >= state.max_cost_usd:
            exceeded = "max_cost_exceeded"
        if exceeded is not None:
            await self._append(
                run_id,
                next_seq,
                RunFailed(seq=next_seq, created_at=_now(), reason=exceeded, detail=None),
            )
            return

        hits: list[Event] = []
        if state.step == 0:
            # L1 — runs exactly once per run, on the very first LLM call.
            # state.step stays 0 until the first LLMCallRequested, which is
            # appended together with these hits, so this can't fire twice.
            profile = get_profile(state.guardrail_profile)
            scan_result = await scan_input(state.messages[0].content or "")
            hits, worst = self._guardrail_events(
                run_id, next_seq, "L1_input", state.step, scan_result.matches, profile
            )
            if worst in ("BLOCK", "ESCALATE"):
                # No tool call exists yet at this point to attach a
                # human-approval request to (that event shape assumes a
                # tool + arguments) — until that's designed, an L1
                # escalation fails closed instead of parking.
                await self._append(
                    run_id,
                    next_seq,
                    *hits,
                    RunFailed(
                        seq=next_seq + len(hits),
                        created_at=_now(),
                        reason="guardrail_block",
                        detail="L1 input scan blocked this run",
                    ),
                )
                return

        seq = next_seq + len(hits)
        if await self._append(
            run_id,
            next_seq,
            *hits,
            LLMCallRequested(
                seq=seq,
                created_at=_now(),
                step=state.step + 1,
                message_count=len(state.messages),
                estimated_tokens=_estimate_tokens(state.messages),
            ),
        ):
            requested.add(seq)

    async def _request_tool_call(
        self,
        run_id: UUID,
        next_seq: int,
        state: RunState,
        tool_call: ToolCallInvocation,
        requested: set[int],
    ) -> None:
        # A grant releases one specific call. Matching on the id matters
        # once a step can carry several calls: approving the one that
        # needed a human must not wave the others through. The step-level
        # comparison is the fallback for runs parked before approvals
        # recorded an id at all.
        if state.approved_tool_call_id is not None:
            already_approved = state.approved_tool_call_id == tool_call.id
        else:
            already_approved = state.approved_step is not None and state.approved_step == state.step

        def refused(seq: int, error: str) -> ToolCallFailed:
            return ToolCallFailed(
                seq=seq,
                created_at=_now(),
                step=state.step,
                tool=tool_call.name,
                arguments=tool_call.arguments,
                idempotency_key="",
                error=error,
                attempt=1,
                tool_call_id=tool_call.id,
            )

        tool_obj = self._tools.get(tool_call.name)
        if tool_obj is None:
            if already_approved:
                # Not a hallucination: the tool existed when a human was
                # asked about it. Recording "unknown tool" would throw
                # their approval away over a misconfigured process.
                raise MissingToolError(run_id, tool_call.name)
            await self._append(
                run_id, next_seq, refused(next_seq, f"unknown tool: {tool_call.name}")
            )
            return

        # L3 (schema/allowlist/policy/PII-in-output) + L4 loop detection.
        # tool_obj is already known non-None here, so validate_output's
        # own allowlist check can never fire through this path — the
        # unknown-tool case above already handled that non-adversarially.
        profile = get_profile(state.guardrail_profile)
        output_result = await validate_output(
            tool_call,
            self._tools,
            policy_caps=self._policy_caps_for(profile),
            vault=self._vault_for(state, profile),
        )
        matches = list(output_result.matches)
        loop_match = detect_loop(state, tool_call, self._tools, threshold=profile.loop_threshold)
        if loop_match is not None:
            matches.append(loop_match)
        events, worst = self._guardrail_events(
            run_id, next_seq, "L3_output", state.step, matches, profile
        )
        # A schema violation is the model getting an argument wrong, which
        # is the most ordinary mistake in tool calling — not an attack,
        # and not a reason to destroy a run that has already cost real
        # money. So the call does not execute, but the run continues, with
        # the error surfaced to the model to correct. Bounded by max_steps
        # like any other loop, since each correction costs a step.
        #
        # A violation of anything else — a policy cap actually exceeded, a
        # real loop — still ends the run, because continuing there is the
        # unsafe direction.
        if any(
            decide(m, profile) == "BLOCK"
            for m in matches
            if profile.considers(m.rule) and m.rule != "schema_invalid"
        ):
            seq = next_seq + len(events)
            await self._append(
                run_id,
                next_seq,
                *events,
                RunFailed(
                    seq=seq,
                    created_at=_now(),
                    reason="guardrail_block",
                    detail=f"blocked before executing {tool_call.name}",
                ),
            )
            return

        try:
            arguments = tool_obj.validate_arguments(tool_call.arguments).model_dump()
        except ValidationError as exc:
            # Under every profile, "off" included: with no usable
            # arguments there is nothing to call the function with.
            seq = next_seq + len(events)
            await self._append(
                run_id, next_seq, *events, refused(seq, f"invalid arguments: {exc}")
            )
            return

        # L4 escalation — N guardrail hits this run so far → force human
        # review regardless of what the tool's own requires_approval
        # predicate says. Reuses the exact same ApprovalRequested/grant/
        # deny machinery as an ordinary approval, since a real tool call
        # is already in context here.
        escalation_match = detect_escalation(
            state,
            threshold=profile.escalation_threshold,
            count_routine=profile.escalate_on_routine_hits,
        )
        approval_reason: str | None = None
        if escalation_match is not None:
            escalation_events, action = self._guardrail_events(
                run_id,
                next_seq + len(events),
                "L4_run_level",
                state.step,
                [escalation_match],
                profile,
            )
            events += escalation_events
            if action == "ESCALATE":
                approval_reason = "this run has triggered too many guardrails to act unreviewed"

        try:
            if tool_obj.requires_approval(arguments):
                approval_reason = f"{tool_call.name} requires approval for these arguments"
        except Exception as exc:
            # A rule that cannot answer is not a rule that said no.
            logger.exception("approval rule for %s raised on run %s", tool_call.name, run_id)
            approval_reason = (
                f"the approval rule for {tool_call.name} failed ({_describe_error(exc)}), "
                f"so a human has to decide"
            )

        seq = next_seq + len(events)
        if approval_reason is not None and not already_approved:
            await self._append(
                run_id,
                next_seq,
                *events,
                ApprovalRequested(
                    seq=seq,
                    created_at=_now(),
                    step=state.step,
                    tool=tool_call.name,
                    arguments=tool_call.arguments,
                    reason=approval_reason,
                    tool_call_id=tool_call.id,
                ),
            )
            return

        # A repeat of a call whose outcome was never learned keeps that
        # call's key: see UnresolvedCall.
        key = next(
            (
                call.idempotency_key
                for call in state.unresolved_calls
                if call.tool == tool_call.name and call.arguments == tool_call.arguments
            ),
            None,
        ) or idempotency_key(run_id, seq, tool_call.name, tool_call.arguments)
        if await self._append(
            run_id,
            next_seq,
            *events,
            ToolCallRequested(
                seq=seq,
                created_at=_now(),
                step=state.step,
                tool=tool_call.name,
                arguments=tool_call.arguments,
                idempotency_key=key,
                requires_approval=approval_reason is not None,
                approved_by_seq=state.approved_by_seq if already_approved else None,
                tool_call_id=tool_call.id,
            ),
        ):
            requested.add(seq)

    async def _reconcile(
        self, run_id: UUID, next_seq: int, state: RunState, recovered: bool
    ) -> None:
        op = state.in_flight
        assert op is not None
        if op.kind == "llm":
            await self._reconcile_llm(run_id, next_seq, state, op)
        else:
            await self._reconcile_tool(run_id, next_seq, state, op, recovered)

    async def _reconcile_llm(
        self, run_id: UUID, next_seq: int, state: RunState, op: InFlightOp
    ) -> None:
        profile = get_profile(state.guardrail_profile)
        vault = PIIVault()
        messages = self._sanitize_for_llm(state.messages, profile, vault)
        if self._max_context_tokens is not None:
            messages = fit_context(messages, self._max_context_tokens)

        await self._backoff(op.attempts)
        try:
            response = await self._llm.call(
                messages, _tool_schemas(self._tools), state.system_prompt
            )
        except Exception as exc:
            attempt = op.attempts + 1
            error = _describe_error(exc)
            logger.warning(
                "LLM call failed for run %s (attempt %d/%d): %s",
                run_id,
                attempt,
                self._max_llm_attempts,
                error,
            )
            failure = LLMCallFailed(
                seq=next_seq, created_at=_now(), step=op.step, error=error, attempt=attempt
            )
            if attempt < self._max_llm_attempts:
                await self._append(run_id, next_seq, failure)
                return
            # Nothing to hand back to the model here — the model is what's
            # failing. Unlike a tool error, there's no other actor left to
            # react, so the run ends.
            logger.error("LLM call budget exhausted for run %s after %d attempts", run_id, attempt)
            await self._append(
                run_id,
                next_seq,
                failure,
                RunFailed(
                    seq=next_seq + 1,
                    created_at=_now(),
                    reason="unrecoverable_error",
                    detail=f"LLM call failed {attempt} times: {error}",
                ),
            )
            return

        # The model only ever saw placeholders, so its reply speaks in
        # them. Everything downstream (tools, approvers, the final answer)
        # needs the real values back.
        await self._append(
            run_id,
            next_seq,
            LLMCallCompleted(
                seq=next_seq,
                created_at=_now(),
                step=op.step,
                content=vault.restore(response.content) if response.content else response.content,
                tool_calls=[
                    call.model_copy(
                        update={"arguments": _map_leaves(call.arguments, vault.restore)}
                    )
                    for call in _with_unique_ids(response.tool_calls, next_seq)
                ],
                stop_reason=response.stop_reason,
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
                cost_usd=response.cost_usd,
                latency_ms=response.latency_ms,
                provider_request_id=response.provider_request_id,
                model=response.model,
            ),
        )

    async def _reconcile_tool(
        self, run_id: UUID, next_seq: int, state: RunState, op: InFlightOp, recovered: bool
    ) -> None:
        assert op.tool is not None and op.arguments is not None
        tool_obj = self._tools.get(op.tool)
        if tool_obj is None:
            raise MissingToolError(run_id, op.tool)

        def failed(error: str, attempt: int, final_attempt: bool) -> ToolCallFailed:
            assert op.tool is not None and op.arguments is not None
            return ToolCallFailed(
                seq=next_seq,
                created_at=_now(),
                step=op.step,
                tool=op.tool,
                arguments=op.arguments,
                idempotency_key=op.idempotency_key or "",
                error=error,
                attempt=attempt,
                final_attempt=final_attempt,
                tool_call_id=op.tool_call_id,
            )

        attempt = op.attempts + 1
        try:
            validated = tool_obj.validate_arguments(op.arguments)
        except ValidationError as exc:
            # Validated before it was requested, so the tool's signature
            # has changed since. Retrying cannot help.
            await self._append(run_id, next_seq, failed(f"invalid arguments: {exc}", attempt, True))
            return
        # Attributes, not model_dump(): a parameter declared as a Pydantic
        # model has to arrive as that model.
        kwargs = {name: getattr(validated, name) for name in type(validated).model_fields}
        if tool_obj.needs_idempotency_key:
            kwargs["idempotency_key"] = op.idempotency_key

        await self._backoff(op.attempts)
        start = time.monotonic()
        try:
            result = await tool_obj.execute(**kwargs)
        except Exception as exc:
            final_attempt = attempt >= self._max_tool_attempts
            # A tool that raised is genuinely ambiguous: a payments call
            # that timed out may or may not have gone through. Retrying
            # reuses op.idempotency_key (the loop re-enters here with the
            # same in-flight op), so the backend's own dedup makes a
            # repeat safe. Surfacing to the model straight away would cost
            # it a step to ask for the same thing again.
            logger.warning(
                "tool %s failed for run %s (attempt %d/%d, final=%s): %s",
                op.tool,
                run_id,
                attempt,
                self._max_tool_attempts,
                final_attempt,
                _describe_error(exc),
            )
            await self._append(
                run_id, next_seq, failed(_describe_error(exc), attempt, final_attempt)
            )
            return
        duration_ms = int((time.monotonic() - start) * 1000)
        if (
            self._kill_after_tool_execution_seq is not None
            and next_seq == self._kill_after_tool_execution_seq
        ):
            # The side effect above already happened. Killing here,
            # before its Completed is recorded, is the exact gap
            # only the idempotency key protects against.
            self._maybe_chaos_kill()
        # From here on the side effect has happened, so everything
        # below must be able to record that fact. Normalising first
        # is what makes the rest safe: it is the only step that took
        # an arbitrary value from someone else's code, and it cannot
        # raise.
        recorded_result = normalize_tool_result(result)

        # L2 — every tool result is untrusted input. Detection here
        # drives the audit log and a BLOCK backstop; the actual
        # protection (redaction + untrusted-data delimiting) is applied
        # at the LLM boundary by _sanitize_for_llm, regardless of whether
        # anything matches here.
        # json.dumps, not a bare " ".join of the values: joining raw
        # values with a single space can accidentally weld two
        # unrelated fields' digits into one run a PII pattern then
        # matches for real (e.g. a random refund_id ending in digits
        # right next to amount_inr) — JSON's own quotes/colons/commas
        # reliably break that adjacency, the same serialization
        # state.py already uses to build this exact result into a
        # message.
        profile = get_profile(state.guardrail_profile)
        l2_result = await scan_tool_result(
            op.tool, json.dumps(recorded_result), vault=self._vault_for(state, profile)
        )
        events, worst = self._guardrail_events(
            run_id, next_seq, "L2_tool_result", op.step, l2_result.matches, profile
        )
        seq = next_seq + len(events)
        if worst == "BLOCK":
            # The side effect already ran — BLOCK here stops the run
            # from acting on what might be poisoned data, it can't
            # undo the tool call itself. This leaves in_flight
            # dangling with no ToolCallCompleted, a known gap: status
            # is checked before in_flight at the top of run()'s loop,
            # so a terminal status always wins regardless.
            await self._append(
                run_id,
                next_seq,
                *events,
                RunFailed(
                    seq=seq,
                    created_at=_now(),
                    reason="guardrail_block",
                    detail=f"blocked after {op.tool} returned a flagged result",
                ),
            )
            return

        await self._append(
            run_id,
            next_seq,
            *events,
            ToolCallCompleted(
                seq=seq,
                created_at=_now(),
                step=op.step,
                tool=op.tool,
                idempotency_key=op.idempotency_key or "",
                result=recorded_result,
                duration_ms=duration_ms,
                recovered=recovered,
                provider_dedup_hit=bool(recorded_result.get("dedup_hit")),
                tool_call_id=op.tool_call_id,
            ),
        )
