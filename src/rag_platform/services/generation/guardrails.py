"""Input guard (length, control characters, injection heuristics) and output filter.

The output filter strips secrets and PII and neutralises every URL (markdown, HTML, bare): a
model that obeys an injection must not be able to smuggle data out through a fetched link.

The injection heuristics are the ingest list (`find_injection`); a hit is counted in
`rag_injection_flagged_total` and returned as a flag. Matched text is never logged or returned.
"""

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field

from rag_platform.guardrail_settings import GuardrailSettings, get_guardrail_settings
from rag_platform.metrics import INJECTION_FLAGGED
from rag_platform.services.ingest.injection import find_injection
from rag_platform.services.ingest.reasons import MAX_TEXT_CHARS
from rag_platform.services.ingest.redaction import redact

SECRET = "[SECRET]"  # noqa: S105 - placeholder text, not a credential
_SECRETS = [
    re.compile(p)
    for p in (
        r"-----BEGIN [A-Z ]{0,30}PRIVATE KEY-----"
        r"(?:[\s\S]*?-----END [A-Z ]{0,30}PRIVATE KEY-----|[\s\S]*)",  # unterminated: to the end
        r"\bsk-[A-Za-z0-9_-]{16,}",
        r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
        r"\bgh[pousr]_[A-Za-z0-9]{20,}",
        r"\bxox[abprs]-[A-Za-z0-9-]{10,}",
        r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{20,}",
        r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}",
        r"(?i)\b(?:api[_-]?key|secret|token|passw(?:or)?d)\b\s*[:=]\s*[^\s,;]{8,}",
    )
]


@dataclass(frozen=True)
class InputVerdict:
    ok: bool
    reason: str | None = None  # too_long | control_chars | injection_blocked | empty
    flagged: bool = False


def _has_control_chars(text: str) -> bool:
    return any(unicodedata.category(c) == "Cc" and c not in "\n\t\r" for c in text)


def _flag(text: str, stage: str) -> bool:
    if find_injection(text) is None:
        return False
    INJECTION_FLAGGED.labels(stage=stage).inc()
    return True


def check_input(
    text: str, *, stage: str = "input", settings: GuardrailSettings | None = None
) -> InputVerdict:
    s = settings or get_guardrail_settings()
    if not text.strip():
        return InputVerdict(False, "empty")
    if len(text) > s.guard_max_input_chars:
        return InputVerdict(False, "too_long")
    if _has_control_chars(text):
        return InputVerdict(False, "control_chars")
    flagged = _flag(text, stage)
    if flagged and s.guard_block_on_injection:
        return InputVerdict(False, "injection_blocked", True)
    return InputVerdict(True, None, flagged)


def scan_context(texts: Iterable[str]) -> int:
    """Count (and meter) retrieved passages that look like injections; they are still data."""
    cap = MAX_TEXT_CHARS
    return sum(_flag(t[:cap], "context") for t in texts)


_PCT = re.compile(r"%([0-7][0-9A-Fa-f])")


def _scan_copy(text: str) -> tuple[str, list[tuple[int, int]]]:
    """Text with format chars (Cf) dropped and ASCII %XX decoded, plus each char's original span."""
    chars: list[str] = []
    spans: list[tuple[int, int]] = []
    i = 0
    while i < len(text):
        m = _PCT.match(text, i)
        if m:
            chars.append(chr(int(m.group(1), 16)))
            spans.append((i, i + 3))
            i += 3
            continue
        if unicodedata.category(text[i]) != "Cf":
            chars.append(text[i])
            spans.append((i, i + 1))
        i += 1
    return "".join(chars), spans


def _strip_secrets(text: str) -> tuple[str, int]:
    """Match on the scan copy, redact the matching spans of the original text."""
    scan, spans = _scan_copy(text)
    found: list[tuple[int, int]] = []
    for p in _SECRETS:
        for m in p.finditer(scan):
            if m.end() > m.start():
                found.append((spans[m.start()][0], spans[m.end() - 1][1]))
    merged: list[list[int]] = []
    for a, b in sorted(found):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    out, pos = [], 0
    for a, b in merged:
        out += [text[pos:a], SECRET]
        pos = b
    out.append(text[pos:])
    return "".join(out), len(merged)


LINK = "[LINK]"
_TLDS = r"(?:com|net|org|io|co|dev|app|xyz|info|biz|ru|cn|test|example|local|internal|onion)"
# Bounded host: at most 10 labels of 63 chars, starting at a label boundary and never after an @,
# so matching stays linear on dotted or hyphenated input.
_HOST = r"(?<![a-z0-9.@-])(?:[a-z0-9-]{1,63}\.){1,10}"
_MD_INLINE = re.compile(
    r"!?\[((?:[^\[\]]|\[[^\[\]]*\])*)\]\((?:[^()]|\([^()]*\))*\)",
)
_MD_REF = re.compile(r"!?\[((?:[^\[\]]|\[[^\[\]]*\])*)\]\[[^\]]*\]")
_MD_DEF = re.compile(r"(?m)^[ \t]*\[[^\]]+\]:[ \t]*\S+")
_AUTOLINK = re.compile(r"<\s*(?:[A-Za-z][A-Za-z0-9+.-]*:|//|www\.)[^<>]*>")
_HTML = re.compile(
    r"</?\s*(?:img|a|iframe|script|link|source|embed|object|svg|video|audio|form|meta|style|base"
    r"|area|picture|image)\b[^>]*(?:>|$)",
    re.IGNORECASE,
)
_BARE = re.compile(
    r"(?i)(?:\b[a-z][a-z0-9+.-]{1,20}\s{0,4}:\s{0,4}//[^\s)\]>]*|\bwww\.[^\s)\]>]+|(?<![\w/:.])//[\w.-]+[^\s)\]>]*"
    rf"|{_HOST}[a-z]{{2,24}}(?::\d+)?[/?#][^\s)\]>]*|{_HOST}{_TLDS}\b)"
    r"|\b(?:javascript|data|vbscript)\s*:[^\s)\]>]*"
)


def _unlink_once(text: str) -> str:
    text = _MD_INLINE.sub(r"\1", text)
    text = _MD_REF.sub(r"\1", text)
    text = _MD_DEF.sub("", text)
    text = _AUTOLINK.sub("", text)
    return _HTML.sub("", text)


def _peel(text: str) -> tuple[str, int]:
    cur, n = text, 0
    for _ in range(4):  # nested constructs peel one layer per pass
        nxt = _unlink_once(cur)
        if nxt == cur:
            break
        cur, n = nxt, n + 1
    bare = _BARE.sub(LINK, cur)  # last: markdown layers above must peel off first
    return bare, n + (bare != cur)


def neutralise_links(text: str) -> tuple[str, int]:
    """Keep visible link text, drop every URL: markdown, reference, autolink, HTML, bare.

    Matching runs on a folded copy (format chars dropped, %XX decoded, NFKC so full-width and
    look-alike brackets fold); the folded copy replaces the text only when it held a link.
    """
    out, n = _peel(unicodedata.normalize("NFKC", _scan_copy(text)[0]))
    return (out, n) if n else _peel(text)


@dataclass(frozen=True)
class FilteredOutput:
    text: str
    counts: dict[str, int] = field(default_factory=dict)


def filter_output(text: str, *, settings: GuardrailSettings | None = None) -> FilteredOutput:
    s = settings or get_guardrail_settings()
    if not s.guard_output_filter:
        return FilteredOutput(text)
    text = text[:MAX_TEXT_CHARS]
    counts: dict[str, int] = {}
    text, n = _strip_secrets(text)
    if n:
        counts[SECRET] = n
    red = redact(text)  # before links: an email's domain must not be eaten as a bare URL
    for k, v in red.counts.items():
        counts[k] = counts.get(k, 0) + v
    text, links = neutralise_links(red.text)
    if links:
        counts[LINK] = links
    return FilteredOutput(text, counts)
