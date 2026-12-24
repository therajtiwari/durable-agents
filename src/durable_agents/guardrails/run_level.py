from durable_agents.events import ToolCallInvocation
from durable_agents.guardrails.types import GuardMatch
from durable_agents.state import Message, RunState, unanswered_calls
from durable_agents.tools.registry import Tool


# What an ordinary run produces: a customer record holds an email address,
# and a model gets an argument wrong. Neither suggests an attack.
_ROUTINE_RULES = ("pii_", "schema_invalid")


def _answered(calls: list[ToolCallInvocation], later: list[Message]) -> list[ToolCallInvocation]:
    open_ids = {id(call) for call in unanswered_calls(calls, later)}
    return [call for call in calls if id(call) not in open_ids]


def detect_loop(
    state: RunState, tool_call: ToolCallInvocation, tools: dict[str, Tool], threshold: int = 3
) -> GuardMatch | None:
    """Same tool + same arguments requested `threshold` times total
    (including this proposed call) → signal. Pure, over state.messages —
    every past tool call the model made is already sitting in the
    assistant messages that produced it, no separate history needed.

    Only applies to tools with a real side effect. A repeated read-only
    call — checking status again after a fix, polling until something
    changes — is normal investigative behavior, not a stuck agent; the
    run's own step/cost caps already bound plain wasted effort from an
    unproductive loop. This check exists for the case that's actually
    harmful: redoing something with a side effect (a second refund, a
    second rollback). Found via a real false positive: an incident-
    response agent legitimately re-checked read-only metrics right
    after applying a fix, and this blocked it as if it were stuck.
    """

    tool_obj = tools.get(tool_call.name)
    if tool_obj is None or not tool_obj.side_effect:
        return None

    # Only calls that already have an answer. The proposed call is itself
    # in the last assistant message, so counting every call there counted
    # it twice and tripped the threshold one repeat early.
    past_calls = [
        call
        for i, message in enumerate(state.messages)
        if message.role == "assistant" and message.tool_calls
        for call in _answered(message.tool_calls, state.messages[i + 1 :])
    ]
    repeat_count = sum(
        1 for call in past_calls if call.name == tool_call.name and call.arguments == tool_call.arguments
    )
    occurrences = repeat_count + 1
    if occurrences >= threshold:
        return GuardMatch(
            rule="loop_detected",
            confidence=1.0,
            detail={"tool": tool_call.name, "arguments": tool_call.arguments, "occurrences": occurrences},
        )
    return None


def detect_escalation(
    state: RunState, threshold: int, count_routine: bool = True
) -> GuardMatch | None:
    """N guardrail hits total this run → force human review regardless
    of what any single check decided on its own. This is what lets
    guardrails and the approval flow compose, per docs/THREAT_MODEL.md.

    count_routine=False leaves out PII and schema hits. One tool result
    listing three customers is three PII hits, and with them counted that
    alone put every later call in the run behind a human.
    """

    hit_count = sum(
        1
        for hit in state.guardrail_hits
        if count_routine or not hit.rule.startswith(_ROUTINE_RULES)
    )
    if hit_count >= threshold:
        return GuardMatch(
            rule="escalation_threshold_reached",
            confidence=1.0,
            detail={"hit_count": hit_count, "threshold": threshold},
        )
    return None
