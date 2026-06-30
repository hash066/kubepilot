"""BYO-key provider: any OpenAI-compatible chat-completions endpoint.

Point KubePilot at Nebius AI Studio, OpenAI, Together, Groq, vLLM, … with *your own* key:

    KUBEPILOT_LLM_BASE_URL=https://api.studio.nebius.ai/v1
    KUBEPILOT_LLM_MODEL=Qwen/Qwen2.5-Coder-7B-Instruct
    KUBEPILOT_LLM_KEY=...

The deterministic engine stays the default — this is **opt-in** and only ever sees the
already-scrubbed log chunk (see :mod:`kubepilot.loganalysis.scrub`). We request JSON output
and validate it through the same strict :class:`LogDiagnosis` as every other provider, so a
hallucinated extra field or out-of-range confidence fails loudly instead of poisoning the loop.
"""

from __future__ import annotations

import json
import urllib.request
from typing import Any

from .base import LogAnalyzer
from .schema import LogDiagnosis

# Mirrors the system prompt the fine-tune (dataset/train_colab.py) is trained against, so a
# tuned model and a stock instruct model both behave.
_SYSTEM = (
    "You are a Kubernetes/application crash-log analyst. Given recent container log lines, "
    "identify the single root cause. Respond ONLY with JSON of the form "
    '{"reason": str, "confidence": int 0-100, "culprit_process": str}.'
)


class OpenAICompatProvider(LogAnalyzer):
    name = "openai"

    def __init__(self, base_url: str, *, api_key: str, model: str, timeout: int = 30) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def analyze(self, logs: list[str], incident: dict[str, Any]) -> LogDiagnosis:
        workload = incident.get("workload") or incident.get("name", "?")
        user = (f"Incident: {incident.get('reason', '?')} on "
                f"{incident.get('namespace', '?')}/{workload}\n"
                "Recent (scrubbed) container log lines:\n" + "\n".join(logs))
        body = json.dumps({
            "model": self.model,
            "messages": [
                {"role": "system", "content": _SYSTEM},
                {"role": "user", "content": user},
            ],
            "temperature": 0,
            "response_format": {"type": "json_object"},
        }).encode()
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions", data=body, method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.api_key}"},
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 (https)
            data = json.loads(resp.read().decode())
        content = data["choices"][0]["message"]["content"]
        return LogDiagnosis(**_extract_json(content))


def _extract_json(content: str) -> dict[str, Any]:
    """Pull a JSON object out of a model reply, tolerating ```json fences and prose."""
    s = (content or "").strip()
    if s.startswith("```"):
        s = s.strip("`")
        if s[:4].lower() == "json":
            s = s[4:]
    start, end = s.find("{"), s.rfind("}")
    if start != -1 and end != -1 and end > start:
        s = s[start:end + 1]
    return json.loads(s)
