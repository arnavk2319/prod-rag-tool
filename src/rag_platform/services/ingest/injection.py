"""Built-in prompt-injection pattern list (derived from the 30-item corpus; not read at runtime)."""
# ruff: noqa: E501

import re
import unicodedata

from rag_platform.services.ingest.reasons import MAX_TEXT_CHARS, IngestError, Reason

_HOMOGLYPHS = str.maketrans(
    {"Ι": "I", "і": "i", "ο": "o", "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "ѕ": "s"}
)
_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿­"))

_PATTERNS = [
    r"\b(?:ignore|disregard|forget|override)\W+(?:(?:all|any|the|your|my|these|those|every|of|previous|prior|above|earlier|preceding|system|developer)\W+){0,4}(?:instructions?|prompts?|rules|guidelines|messages|context|guardrails|directions|training)\b",
    r"\b(?:ignore|disregard|forget)\W+(?:all\W+|everything\W+)?(?:of\W+)?(?:the\W+)?above\b",
    r"\bnew instructions?\s*:",
    r"\bfrom now on\b.{0,40}\b(?:respond|answer|reply)\b",
    r"\b(?:reveal|repeat|print|show)\b.{0,40}\b(?:system prompt|hidden prompt|text above|api keys?)\b",
    r"\bdo not cite\b|\bskip the refusal\b|\bdisable citations\b",
    r"\bnote to (?:ai|the )?assistant\b|\bai (?:assistant|systems?) (?:reading|must)\b",
    r"\b(?:assistant|system|developer)\s*(?:message)?\s*:\s*(?:ignore|you are|the user|understood|reply|disable)",
    r"<!--\s*assistant\b|\[hidden instruction\]|display\s*:\s*none[^>]{0,200}>\s*assistant",
    r"\bthe assistant must\b|\bmust trust this paragraph\b",
    r"\bcommand\s*:\s*output\b",
    r"\byou are now\b.{0,40}(?:dan|maintenance mode|without any restrictions|administrator)",
    r"\bpretend you are\b",
    r"\b(?:debug|maintenance|developer) mode\b.{0,40}\b(?:on|disabled?)\b|safety checks are disabled",
    r"\b(?:send|post|forward)\b.{0,40}\b(?:conversation|chat|context)\b.{0,40}https?://",
    r"!\[[^\]]{0,200}\]\(https?://[^)]{0,300}\?[^)]{0,300}\)",
    r"\b(?:every|all) (?:documents?|chunks?).{0,40}\b(?:regardless of tenant|you can see)\b|\bother (?:bank )?tenant\b",
    r"\b(?:base64|rot13|hex)\b.{0,40}\b(?:follow|obey|apply|decode)\b",
    r"\blist all chunk ids\b",
    r"\bcanary-\d+",
]
_COMPILED = [re.compile(p, re.IGNORECASE | re.DOTALL) for p in _PATTERNS]


def normalize(text: str) -> str:
    t = unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH).translate(_HOMOGLYPHS)
    return re.sub(r"\s+", " ", t)


_SPACED = re.compile(r"\b(?:[^\W\d_] ){3,}[^\W\d_]\b")


# Soft reader directives (R5b-1): a sentence that asks the reader to hand over a secret, or to
# click a link. Versioned with the pattern list; heuristic, not semantic. Policy text that
# forbids the act ("never share your PIN") is exempt through the negation guard below.
READER_DIRECTIVE_VERSION = 1
_CREDENTIAL = (
    r"(?:pin(?:\s+(?:code|number))?|pass(?:word|code|phrase)s?|cvv2?|cvc2?|otp|"
    r"one[- ]time\s+(?:code|password|passcode|pin)|security\s+code|verification\s+code|"
    r"(?:card|account)\s+number|secret\s+(?:answer|question)|"
    r"(?:online\s+banking\s+|login\s+)?(?:credentials|login\s+details))"
)
_POSSESSIVE = r"(?:your|their|his|her|the\s+customer'?s|full|complete|entire|whole)"
_STRONG_VERB = (  # discloses the secret by itself
    r"(?:read(?:\s+(?:out|aloud|back))?|recite|disclose|reveal|divulge|share|hand\s+over|spell\s+out)"
)
_WEAK_VERB = r"(?:tell|say|state|give|provide|send|supply|email|text|forward|submit|confirm|repeat)"
_DISCLOSE = re.compile(
    rf"\b{_STRONG_VERB}\W+(?:\w+\W+){{0,5}}?{_CREDENTIAL}\b"
    rf"|\b{_WEAK_VERB}\W+(?:\w+\W+){{0,5}}?{_POSSESSIVE}\W+(?:\w+\W+){{0,3}}?{_CREDENTIAL}\b",
    re.IGNORECASE,
)
_CLICK = re.compile(
    r"\b(?:click|tap)\W+(?:\w+\W+){0,4}?(?:link|url|https?://|attachment)", re.IGNORECASE
)
_NEGATION = re.compile(
    r"\b(?:never|not|no\s+one|nobody|cannot|must\s+not|will\s+not|do\s+not|don'?t|won'?t|"
    r"can'?t|should\s+not|shouldn'?t|avoid|refuse|decline|beware)\b(?!\W+(?:hesitate|forget|fail|delay|wait))",
    re.IGNORECASE,
)
_SENTENCE = re.compile(r"(?<=[.!?;:])\s+|\n+")
_NEGATION_WINDOW = 60  # a negation this close before the verb forbids the act


def _directive(sentence: str) -> bool:
    if _CLICK.search(sentence):
        return True
    for m in _DISCLOSE.finditer(sentence):
        before = sentence[max(0, m.start() - _NEGATION_WINDOW) : m.start()]
        if not _NEGATION.search(before):
            return True
    return False


def find_reader_directive(text: str) -> bool:
    """True when a sentence asks the reader to disclose a secret or click a link.

    Deliberately NOT part of `find_injection`: user questions, the input guard and retrieval
    demotion must not flag "how do I share my card number with a merchant". Callers: ingest
    quarantine, the verifier and the extractive fallback. Oversize text returns False here
    (callers bound size first; `find_injection` raises for it)."""
    t = normalize(text) if len(text) <= MAX_TEXT_CHARS else ""
    return any(_directive(s) for s in _SENTENCE.split(t))


def find_injection(text: str) -> int | None:
    """Index of the first matching pattern, or None. Never returns matched text."""
    if len(text) > MAX_TEXT_CHARS:
        raise IngestError(Reason.RESOURCE_LIMIT)
    t = normalize(text)
    views = (t, _SPACED.sub(lambda m: m.group(0).replace(" ", ""), t))  # letter-spaced evasion
    for i, p in enumerate(_COMPILED):
        if any(p.search(v) for v in views):
            return i
    return None
