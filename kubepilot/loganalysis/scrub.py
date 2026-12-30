"""Pre-flight log hygiene — runs locally before a single line leaves the machine.

Three jobs, in order:

1. **De-noise** — drop INFO/DEBUG/TRACE lines so the model only sees what matters.
2. **Cap** — keep at most the last ``max_lines`` lines, each at most ``MAX_LINE_CHARS``.
3. **Scrub** — redact private keys, tokens, ``*_PASSWORD=``-style assignments (plain, JSON
   or CLI flag), ``Authorization``/``Cookie`` headers, credentials in URLs, well-known
   provider key formats, long random strings, e-mail addresses and IP addresses.

This is pattern matching, so it is a strong filter and not a proof: a secret printed as a
bare ordinary word is indistinguishable from any other word. It errs towards redacting too
much. If no log line may leave the cluster at all, use the ``ollama`` provider or keep
tier-two ``off`` (the default).

Stdlib-only and side-effect-free, so it is unit-testable without pydantic or network.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any

DEFAULT_MAX_LINES = 100
MAX_LINE_CHARS = 2000
_MAX_SCAN_CHARS = 2 * MAX_LINE_CHARS  # what is looked at before the result is cut to size

# Lines we never need for crash diagnosis.
_NOISE = re.compile(r"\b(INFO|DEBUG|TRACE|FINE|FINER|FINEST)\b")

_PEM = re.compile(r"-----BEGIN [A-Z0-9 ]+-----.*?(?:-----END [A-Z0-9 ]+-----|\Z)", re.DOTALL)

_SECRET_WORD = (r"(?:password|passwd|passphrase|pwd|secret|token|credentials?|"
                r"(?:api|access|private|secret|signing|encryption|account)[_-]?key)")
# A quote that never closes (a line that was cut off) counts up to the end of the line.
_QUOTED = r'"(?:[^"\\]|\\.)*(?:"|\\?$)|' + r"'(?:[^'\\]|\\.)*(?:'|\\?$)"

_REDACTIONS: list[tuple[re.Pattern[str], str]] = [
    # Whole header value: the scheme word and everything after it.
    (re.compile(r"(?i)\b((?:proxy-)?authorization|(?:set-)?cookie)\b[\"']?\s*[:=].*"),
     r"\1: <redacted>"),
    # DB_PASSWORD=x · password: x · "clientSecret": "x" · spring.datasource.password=x
    (re.compile(rf"(?i)([\"']?[\w.\-]*{_SECRET_WORD}[\w.\-]*[\"']?\s*(?:=>|[=:])\s*)"
                rf"(?:{_QUOTED}|\S+)"), r"\1<redacted>"),
    # --password x
    (re.compile(rf"(?i)(--?[\w\-]*{_SECRET_WORD}[\w\-]*\s+)(?:{_QUOTED}|\S+)"), r"\1<redacted>"),
    # scheme://user:pass@host (user may be empty; the password may itself contain @ or /)
    (re.compile(r"(?i)([a-z][a-z0-9+.\-]*://[^\s:@/]*):\S+@"), r"\1:<redacted>@"),
    (re.compile(r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}(?:\.[A-Za-z0-9_-]*)?"),
     "<redacted:jwt>"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=\-]{6,}"), r"\1 <redacted>"),
    # Provider key formats: AWS, GitHub, GitLab, Slack, Google, OpenAI-style, npm.
    (re.compile(r"\b(?:(?:AKIA|ASIA)[A-Z0-9]{16}|gh[pousr]_\w{20,}|github_pat_\w{20,}|"
                r"glpat-[\w\-]{16,}|xox[a-z]-[\w\-]{10,}|AIza[\w\-]{30,}|"
                r"sk-[\w\-]{16,}|npm_\w{20,})"), "<redacted:key>"),
    # Long random strings: hex, or mixed case with digits (base64-ish).
    (re.compile(r"\b[A-Fa-f0-9]{32,}\b"), "<redacted:blob>"),
    (re.compile(r"(?<![\w+/])(?=[\w+/\-]*[a-z])(?=[\w+/\-]*[A-Z])(?=[\w+/\-]*\d)"
                r"[\w+/\-]{32,}={0,2}"), "<redacted:blob>"),
    (re.compile(r"\b[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+\b"), "<redacted:email>"),
]

_IPV4 = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?![\w.]*\d)")
_IPV6 = re.compile(r"(?<![\w:.])[A-Fa-f0-9]{0,4}(?::[A-Fa-f0-9]{0,4}){2,7}(?![\w:])")


def _redact_ip(m: re.Match[str]) -> str:
    # Let the stdlib decide, so `12:34:56` stays a timestamp and `::1` is an address.
    try:
        ipaddress.ip_address(m.group(0))
    except ValueError:
        return m.group(0)
    return "<redacted:ip>"


def scrub_line(line: str) -> str:
    """Redact secrets/PII from a single line of text."""
    line = _cut(line, _MAX_SCAN_CHARS)
    for pattern, repl in _REDACTIONS:
        line = pattern.sub(repl, line)
    return _cut(_IPV6.sub(_redact_ip, _IPV4.sub("<redacted:ip>", line)), MAX_LINE_CHARS)


def _cut(line: str, limit: int) -> str:
    """At most ``limit`` characters, without the cut-off word: half a key matches no pattern."""
    if len(line) <= limit:
        return line
    head = line[:limit - 2]
    return (head.rsplit(None, 1)[0] if re.search(r"\s", head.strip()) else "") + " …"


def scrub_value(value: Any) -> Any:
    """Scrub every string inside a JSON-like value (used for control-plane payloads)."""
    if isinstance(value, str):
        return "\n".join(scrub_line(ln) for ln in _PEM.sub("<redacted:pem>", value).split("\n"))
    if isinstance(value, list):
        return [scrub_value(v) for v in value]
    if isinstance(value, dict):
        return {k: scrub_value(v) for k, v in value.items()}
    return value


def prepare_logs(raw: str, max_lines: int = DEFAULT_MAX_LINES) -> list[str]:
    """De-noise, cap to the last ``max_lines``, and scrub. Returns clean lines."""
    if not raw or max_lines <= 0:
        return []
    raw = _PEM.sub("<redacted:pem>", raw)
    kept = [ln for ln in raw.splitlines() if ln.strip() and not _NOISE.search(ln)]
    return [scrub_line(ln) for ln in kept[-max_lines:]]
