"""Events to and from the JSON a store holds.

Shared by every bundled store, so what a run looks like when it is read
back does not depend on which one it was written to.
"""

import math
from typing import Any

from pydantic import TypeAdapter

from durable_agents.events import Event

_event_adapter: TypeAdapter[Event] = TypeAdapter(Event)


def storable_text(text: str) -> str:
    """Text a Postgres JSONB column accepts.

    JSONB rejects two things a Python str can hold: NUL, and a surrogate
    with no partner. Both arrive in ordinary data (a binary file read as
    text, a truncated emoji), and a rejected INSERT after a tool has run
    means its side effect is never recorded and gets repeated. Each is
    replaced with U+FFFD, the standard "unrepresentable" character.
    """

    if "\x00" in text:
        text = text.replace("\x00", "\ufffd")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        # The round trip joins valid surrogate pairs into the character
        # they stand for, and replaces only the unpaired ones.
        text = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return text


def storable(value: Any) -> Any:
    """storable_text applied throughout an already JSON-shaped value,
    plus non-finite floats, which JSON has no way to write.
    """

    if isinstance(value, str):
        return storable_text(value)
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {storable_text(str(k)): storable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [storable(v) for v in value]
    return value


def event_to_payload(event: Event) -> dict[str, Any]:
    payload: dict[str, Any] = storable(
        event.model_dump(mode="json", exclude={"seq", "created_at", "type"})
    )
    return payload


def payload_to_event(payload: dict[str, Any], *, seq: int, type: str, created_at: Any) -> Event:
    return _event_adapter.validate_python(
        {**payload, "seq": seq, "type": type, "created_at": created_at}
    )
