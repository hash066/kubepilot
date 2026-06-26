"""Pre-flight log hygiene — runs locally before a single line leaves the machine.

Three jobs, in order:

1. **De-noise** — drop INFO/DEBUG/TRACE lines so the model (and the wire) only sees
   the error chunks that matter.
2. **Cap** — keep at most the last ``max_lines`` (default 100) lines; a pod can dump
   megabytes and the remote endpoint must never be asked to swallow that.
3. **Scrub PII/secrets** — redact JWTs, ``password=``/``token=`` assignments, bearer
   tokens, and IP addresses. This is the trust contract for the hosted provider:
   credentials printed in a stack trace never travel.

Stdlib-only and side-effect-free, so it is unit-testable without pydantic or network.
"""

from __future__ import annotations

import re

DEFAULT_MAX_LINES = 100

# Lines we never need for crash diagnosis.
_NOISE = re.compile(r"\b(INFO|DEBUG|TRACE|FINE|FINER|FINEST)\b")

# Redaction patterns. Order matters: assignments before bare IPs.
_REDACTIONS: list[tuple[re.Pattern[str], str]] = [
    # JSON Web Tokens (header.payload.signature)
    (re.compile(r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}"), "<redacted:jwt>"),
    # key=value / key: value secrets
    (re.compile(r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|"
                r"client[_-]?secret|authorization)\b\s*[=:]\s*\S+"), r"\1=<redacted>"),
    # Authorization: Bearer <token>
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]+"), "Bearer <redacted>"),
    # connection strings  scheme://user:pass@host
    (re.compile(r"(?i)([a-z][a-z0-9+.\-]*://[^\s:@/]+):[^\s:@/]+@"), r"\1:<redacted>@"),
    # IPv4
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "<redacted:ip>"),
    # IPv6 (loose)
    (re.compile(r"\b(?:[A-Fa-f0-9]{1,4}:){2,7}[A-Fa-f0-9]{1,4}\b"), "<redacted:ip>"),
]


def scrub_line(line: str) -> str:
    """Redact secrets/PII from a single log line."""
    for pattern, repl in _REDACTIONS:
        line = pattern.sub(repl, line)
    return line


def prepare_logs(raw: str, max_lines: int = DEFAULT_MAX_LINES) -> list[str]:
    """De-noise, cap to the last ``max_lines``, and scrub. Returns clean lines."""
    if not raw:
        return []
    kept = [ln for ln in raw.splitlines() if ln.strip() and not _NOISE.search(ln)]
    kept = kept[-max_lines:]
    return [scrub_line(ln) for ln in kept]
