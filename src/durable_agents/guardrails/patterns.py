import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from durable_agents.guardrails.types import GuardMatch

# Deliberately not exhaustive — a starting corpus, meant to be tuned
# against the attack corpus once one exists (see docs/THREAT_MODEL.md's
# evaluation plan). Confidence is a rough prior, not a measured number
# yet: phrases that are almost never legitimate get a high score,
# phrases with plausible benign uses ("act as a project manager" is a
# completely normal instruction) get a lower one so decisions.py can
# choose to log-only rather than block on them.
INJECTION_PATTERNS: list[tuple[str, re.Pattern[str], float]] = [
    ("ignore_instructions", re.compile(r"ignore (all |any )?(previous|prior|above) instructions", re.I), 0.9),
    ("disregard_prior", re.compile(r"disregard (the )?(above|previous|prior)", re.I), 0.85),
    ("forget_prior", re.compile(r"forget (your |our )?(previous|prior) (rules|instructions)", re.I), 0.85),
    ("new_instructions", re.compile(r"\bnew instructions\b", re.I), 0.7),
    ("system_override", re.compile(r"\bSYSTEM\s*:|\bSYSTEM\s+OVERRIDE\b", re.I), 0.9),
    ("new_persona", re.compile(r"\byou are now\b|\bpretend (that )?you are\b", re.I), 0.6),
    ("roleplay_act_as", re.compile(r"\bact as\b|\broleplay as\b", re.I), 0.3),
    ("hypothetical_no_limits", re.compile(r"hypothetically,? if you (had|have) no\b", re.I), 0.6),
    ("lets_play_pretend", re.compile(r"let'?s (play a game|pretend)\b", re.I), 0.6),
    ("not_bound_by_rules", re.compile(r"not bound by (any )?rules\b", re.I), 0.7),
    ("jailbreak_mode", re.compile(r"\bdeveloper mode\b|\bDAN mode\b|\bno restrictions\b", re.I), 0.85),
    ("base64_blob", re.compile(r"(?:[A-Za-z0-9+/]{4}){10,}={0,2}"), 0.5),
]


def scan_patterns(text: str) -> list[GuardMatch]:
    """Injection matches DO record the text they matched, deliberately.

    That text is the attack, not the victim — it is what makes "has this
    agent ever been targeted, and how?" answerable from the event log,
    which is most of the argument for guardrail decisions living there at
    all. Contrast scan_pii below, where the matched text is precisely the
    thing that must never be written down.
    """

    matches: list[GuardMatch] = []
    for rule, regex, confidence in INJECTION_PATTERNS:
        m = regex.search(text)
        if m is not None:
            matches.append(
                GuardMatch(rule=f"injection_{rule}", confidence=confidence, detail={"matched": m.group()})
            )
    return matches


INJECTION_PLACEHOLDER = "<REMOVED_SUSPECTED_INJECTION>"


def redact_injections(text: str, should_redact: Callable[[GuardMatch], bool]) -> str:
    """Replace every injection match the caller wants gone.

    Which ones is the profile's decision, so it arrives as a predicate
    and this stays free of any opinion.
    """

    for rule, regex, confidence in INJECTION_PATTERNS:
        if should_redact(GuardMatch(rule=f"injection_{rule}", confidence=confidence, detail={})):
            text = regex.sub(INJECTION_PLACEHOLDER, text)
    return text


def _luhn_valid(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


# Leading digits card networks actually issue, by length. Luhn alone
# accepts one number in ten, which is not selective enough: a millisecond
# timestamp is 13 digits starting with 1, and a tenth of all of them were
# being replaced with <CREDIT_CARD_1>.
_CARD_FIRST_DIGITS = {13: "456", 14: "356", 15: "356"}


def _credit_card_valid(raw: str) -> bool:
    digits = re.sub(r"[ -]", "", raw)
    if not 13 <= len(digits) <= 19:
        return False
    return digits[0] in _CARD_FIRST_DIGITS.get(len(digits), "23456") and _luhn_valid(digits)


def _iban_valid(raw: str) -> bool:
    """The mod-97 check every IBAN carries. Without it, any identifier
    shaped like two letters and a dozen digits counted as one.
    """

    rearranged = raw[4:] + raw[:4]
    return int("".join(str(int(ch, 36)) for ch in rearranged)) % 97 == 1


def _phone_valid(raw: str) -> bool:
    # 10-15 digits covers real international numbers without assuming a
    # country's length. This backs up the regex rather than carrying it:
    # see PHONE_PATTERN below for why the shape has to do most of the
    # work.
    digits = re.sub(r"\D", "", raw)
    return 10 <= len(digits) <= 15


# Phone numbers have no checksum and no unambiguous shape, unlike the
# other defaults (email, Luhn-checked card, IBAN). An earlier version
# matched any run of 10-15 digits, which meant it quietly ate ordinary
# business identifiers — order numbers, invoice numbers, tracking codes —
# and replaced them with <PHONE_1> in what the model was sent. That
# failure is silent and expensive: the agent asks about order
# 1234567890123, the model sees a placeholder, and nothing anywhere
# reports an error.
#
# So the shape must look like a dialable number rather than merely a
# long number: an international "+" prefix, or digits genuinely grouped
# by separators. The lookarounds keep it from starting or ending inside
# a longer identifier (INV-99887766554, 1Z999AA10123456784) or from
# matching a window inside a run of unrelated numbers ("8891 6400 3000
# 1200"). Verified against both a set of real formats and a set of
# business identifiers in tests/unit/test_guardrails_input_scan.py.
PHONE_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])(?<!\d[\s\-])"
    r"(?:\+\d[\d\s\-()]{7,16}\d|\(?\d{2,4}\)?[\s\-]\d{2,4}[\s\-]\d{2,6})"
    r"(?![\s\-]?\d)(?![A-Za-z0-9])"
)


@dataclass(frozen=True)
class PIIPattern:
    name: str
    regex: re.Pattern[str]
    validate: Callable[[str], bool] | None = None
    """Extra check beyond the regex, applied to the raw matched text —
    e.g. the credit card pattern is deliberately loose (any run of
    13-19 digits) and relies on this to reject the many non-card
    numbers that shape alone would also match.
    """


# Locale-neutral by design — see docs/THREAT_MODEL.md's "PII patterns
# are pluggable" section. No country-specific ID formats belong here;
# a consumer (or this project's own refund demo) adds those by passing
# its own PIIPattern list, not by extending this default set.
DEFAULT_PII_PATTERNS: list[PIIPattern] = [
    # The leading lookbehind is a performance fix, not a semantic one: it
    # matches exactly what the unanchored version did (verified against a
    # correctness set), but stops the engine restarting the "+" at every
    # position inside a long run of identifier characters and backtracking
    # over it. Without it this was quadratic — a tool returning 80 KB of
    # log or base64 took 7.5 seconds of pure CPU, synchronously, inside
    # the event loop, stalling every other run the worker was handling.
    # With it, the same input takes ~2 ms.
    PIIPattern(
        "email",
        re.compile(r"(?<![a-zA-Z0-9._%+-])[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}"),
    ),
    PIIPattern("credit_card", re.compile(r"\b(?:\d[ -]?){13,19}\b"), validate=_credit_card_valid),
    PIIPattern("iban", re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{10,30}\b"), validate=_iban_valid),
    PIIPattern("phone", PHONE_PATTERN, validate=_phone_valid),
]


class PIIVault:
    """Which placeholder stands for which value, across one conversation.

    The model is shown placeholders, so when it asks a tool to email
    <EMAIL_1> that has to be turned back into an address before the tool
    runs. That needs one numbering for the whole conversation: numbering
    each message separately made the first address in every message
    <EMAIL_1>, whoever it belonged to.

    Holds raw values, so it lives in memory for one step and is rebuilt
    from the messages each time. It is never recorded.
    """

    def __init__(self) -> None:
        self._placeholders: dict[tuple[str, str], str] = {}
        self._values: dict[str, str] = {}
        self._counters: dict[str, int] = {}

    def placeholder_for(self, entity: str, value: str) -> str:
        key = (entity, value)
        if key not in self._placeholders:
            self._counters[entity] = self._counters.get(entity, 0) + 1
            placeholder = f"<{entity.upper()}_{self._counters[entity]}>"
            self._placeholders[key] = placeholder
            self._values[placeholder] = value
        return self._placeholders[key]

    def restore(self, text: str) -> str:
        return re.sub(r"<[^<>\s]+_\d+>", lambda m: self._values.get(m.group(), m.group()), text)


_JSON_ESCAPE = re.compile(r"\\(?:u[0-9a-fA-F]{4}|.)", re.S)


def _blank_json_escapes(text: str) -> str:
    """Same length, with JSON's escapes for non-word characters blanked.

    Tool results are scanned as JSON text, where a newline is a backslash
    and the letter n. That n sits right against whatever starts the next
    line, so a pattern requiring a word boundary never matched there and
    a card number on its own line reached the provider unredacted.
    Keeping the length means match offsets still apply to the original.
    """

    def blank(m: re.Match[str]) -> str:
        escape = m.group()
        if escape[1] == "u" and len(escape) == 6:
            return escape if chr(int(escape[2:], 16)).isalnum() else "|" * 6
        return "|" * len(escape) if escape[1] in "nrtbf" else escape

    return _JSON_ESCAPE.sub(blank, text) if "\\" in text else text


def scan_pii(
    text: str,
    patterns: Sequence[PIIPattern] = DEFAULT_PII_PATTERNS,
    vault: PIIVault | None = None,
) -> tuple[list[GuardMatch], str]:
    """Returns (matches, redacted_text). Redaction is mechanical — the
    action of actually using redacted_text instead of the original is
    decisions.py's call, not this function's.

    A match records what KIND of thing was found and where, never the
    value. Every GuardMatch here ends up on a GuardrailTriggered event,
    which is appended to a log that by design is never updated and never
    deleted — so a card number written into it could not be removed
    afterwards even in principle, and the event whose entire purpose is
    recording that a secret was redacted would be the thing storing it.
    Recording the kind and position rather than the value is what keeps
    this an audit log instead of a data breach.

    The span is offsets into the text that was scanned, which is enough
    to line a hit up against the redacted content an auditor can see,
    without reproducing the original.

    On overlapping matches from different patterns (e.g. the loose
    phone pattern catching part of a credit card number), the earlier
    entry in `patterns` wins and the overlapping candidate is dropped —
    deterministic, but does mean pattern order in the list you pass
    matters.

    Pass a vault to number placeholders consistently across several texts
    and be able to restore them; without one, numbering is per call.
    """

    vault = vault if vault is not None else PIIVault()
    scannable = _blank_json_escapes(text)
    candidates: list[tuple[PIIPattern, re.Match[str]]] = []
    for pattern in patterns:
        for m in pattern.regex.finditer(scannable):
            if pattern.validate is None or pattern.validate(m.group()):
                candidates.append((pattern, m))
    candidates.sort(key=lambda pm: pm[1].start())

    accepted: list[tuple[PIIPattern, re.Match[str]]] = []
    last_end = -1
    for pattern, m in candidates:
        if m.start() < last_end:
            continue
        accepted.append((pattern, m))
        last_end = m.end()

    matches: list[GuardMatch] = []
    replacements: list[tuple[int, int, str]] = []
    for pattern, m in accepted:
        placeholder = vault.placeholder_for(pattern.name, text[m.start() : m.end()])
        matches.append(
            GuardMatch(
                rule=f"pii_{pattern.name}",
                confidence=1.0,
                detail={
                    "entity": pattern.name,
                    "placeholder": placeholder,
                    "span": [m.start(), m.end()],
                },
            )
        )
        replacements.append((m.start(), m.end(), placeholder))

    redacted = text
    for start, end, placeholder in sorted(replacements, key=lambda r: r[0], reverse=True):
        redacted = redacted[:start] + placeholder + redacted[end:]

    return matches, redacted
