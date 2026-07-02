"""Keyless log-RCA proxy — hold the Nebius key server-side so testers don't need one.

KubePilot's tier-two ``remote`` provider ([kubepilot/loganalysis/remote.py]) POSTs a *scrubbed*
log chunk to ``/v1/k8s/diagnose-logs``. This proxy holds **your** OpenAI-compatible key
(Nebius AI Studio, or later a model you host on AWS), calls the model, and returns the strict
``{reason, confidence, culprit_process}``. Testers set:

    KUBEPILOT_LOG_PROVIDER=remote
    KUBEPILOT_CLOUD_URL=https://<this-proxy>

…and get AI diagnosis with no key of their own — billed to you.

Because it bills your account, it is guarded:
  * **server-side re-scrub + line cap** — defense-in-depth; never trust the client scrubbed.
  * **per-tenant rate limit + a global daily cap** — a hard spend ceiling.

Stateless + 12-factor (all config from env), so the same image runs on a Nebius container
today and AWS App Runner / ECS / Lambda tomorrow, unchanged.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import defaultdict, deque

import httpx
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

SYSTEM = (
    "You are a Kubernetes/application crash-log analyst. Given recent container log lines, "
    "identify the single root cause. Respond ONLY with JSON of the form "
    '{"reason": str, "confidence": int 0-100, "culprit_process": str}.'
)

app = FastAPI(title="KubePilot log-RCA proxy", version="0.1.0")


# ── config (read at call time → 12-factor + test-friendly) ───────────────────────
def _cfg(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _base_url() -> str:
    return _cfg("LLM_BASE_URL", "https://api.studio.nebius.ai/v1").rstrip("/")


def _model() -> str:
    return _cfg("LLM_MODEL", "Qwen/Qwen2.5-Coder-7B-Instruct")


# ── schemas (match remote.py's contract) ─────────────────────────────────────────
class DiagnoseIn(BaseModel):
    reason: str = ""
    namespace: str = ""
    workload: str = ""
    container: str = ""
    logs: list[str] = Field(default_factory=list)


class Diagnosis(BaseModel):
    reason: str
    confidence: int
    culprit_process: str


# ── spend guards: per-tenant rate limit + global daily cap (in-memory) ────────────
_lock = threading.Lock()
_hits: dict[str, deque] = defaultdict(deque)
_day = {"date": "", "count": 0}


def _allow(tenant: str) -> bool:
    now = time.time()
    per_min = int(_cfg("RATE_PER_MIN", "20"))
    daily_cap = int(_cfg("DAILY_CAP", "5000"))
    with _lock:
        today = time.strftime("%Y-%m-%d")
        if _day["date"] != today:
            _day["date"], _day["count"] = today, 0
        if _day["count"] >= daily_cap:
            return False
        q = _hits[tenant]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= per_min:
            return False
        q.append(now)
        _day["count"] += 1
        return True


# ── server-side scrub (defense-in-depth) ─────────────────────────────────────────
_NOISE = re.compile(r"\b(INFO|DEBUG|TRACE)\b")
_REDACT = [
    (re.compile(r"eyJ[\w-]{5,}\.[\w-]{5,}\.[\w-]{5,}"), "<redacted:jwt>"),
    (re.compile(r"(?i)\b(password|passwd|token|api[_-]?key|secret|authorization)\b\s*[=:]\s*\S+"),
     r"\1=<redacted>"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "<redacted:ip>"),
]


def _scrub(lines: list[str]) -> list[str]:
    out: list[str] = []
    for ln in lines[-int(_cfg("MAX_LOG_LINES", "100")):]:
        if not ln.strip() or _NOISE.search(ln):
            continue
        for pat, repl in _REDACT:
            ln = pat.sub(repl, ln)
        out.append(ln)
    return out


# ── model call (module-level so tests can monkeypatch it) ─────────────────────────
async def _call_model(user: str) -> str:
    key = _cfg("LLM_API_KEY", "")
    body = {
        "model": _model(),
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}],
    }
    timeout = float(_cfg("LLM_TIMEOUT", "20"))
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(f"{_base_url()}/chat/completions", json=body,
                                 headers={"Authorization": f"Bearer {key}"})
    resp.raise_for_status()
    return resp.json()["choices"][0]["message"]["content"]


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True, "model": _model(), "configured": bool(_cfg("LLM_API_KEY", ""))}


@app.post("/v1/k8s/diagnose-logs", response_model=Diagnosis)
async def diagnose_logs(payload: DiagnoseIn, request: Request) -> Diagnosis:
    if not _cfg("LLM_API_KEY", ""):
        raise HTTPException(status_code=503, detail="proxy has no LLM_API_KEY configured")
    ip = request.client.host if request.client else "?"
    tenant = f"{request.headers.get('X-Tenant-Id', 'anon')}:{ip}"
    if not _allow(tenant):
        raise HTTPException(status_code=429, detail="rate limit / daily cap reached")
    lines = _scrub(payload.logs)
    if not lines:
        raise HTTPException(status_code=422, detail="no log lines after scrub")

    user = (f"Incident: {payload.reason} on {payload.namespace}/{payload.workload}\n"
            "Recent (scrubbed) container log lines:\n" + "\n".join(lines))
    try:
        content = await _call_model(user)
        data = _extract_json(content)
        return Diagnosis(
            reason=str(data["reason"]),
            confidence=_clamp(data.get("confidence", 50)),
            culprit_process=str(data.get("culprit_process", "")),
        )
    except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=502, detail=f"model call failed: {exc}") from exc


def _extract_json(content: str) -> dict:
    s = (content or "").strip()
    if s.startswith("```"):
        s = s.strip("`")
        if s[:4].lower() == "json":
            s = s[4:]
    start, end = s.find("{"), s.rfind("}")
    if start != -1 and end != -1 and end > start:
        s = s[start:end + 1]
    return json.loads(s)


def _clamp(v: object) -> int:
    try:
        return max(0, min(100, int(v)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 50
