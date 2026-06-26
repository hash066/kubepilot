"""Air-gapped provider: a local Ollama model. Nothing leaves the machine.

For clusters where even scrubbed logs may not transit the network, point KubePilot at a
local Ollama daemon (``KUBEPILOT_LOG_PROVIDER=ollama``). A small coder-grade model
(Qwen2.5-Coder-1.5B, Phi-3-mini, Llama-3-8B) is more than capable of classifying a
stack trace into a structured reason.

We ask Ollama for JSON output (``format: "json"``) and validate it through the same
strict :class:`LogDiagnosis` as the remote path, so both providers are interchangeable.

NOTE: scaffold. The prompt and model are placeholders to be tuned against the eval set.
"""

from __future__ import annotations

import json
import urllib.request
from typing import Any

from .base import LogAnalyzer
from .schema import LogDiagnosis

DEFAULT_HOST = "http://localhost:11434"
DEFAULT_MODEL = "qwen2.5-coder:1.5b"

_SYSTEM = (
    "You are a Kubernetes crash-log analyst. Given recent container log lines, identify "
    "the single root cause. Respond ONLY with JSON: "
    '{"reason": str, "confidence": int 0-100, "culprit_process": str}.'
)


class OllamaLocalProvider(LogAnalyzer):
    name = "ollama"

    def __init__(self, host: str = DEFAULT_HOST, *, model: str = DEFAULT_MODEL,
                 timeout: int = 60) -> None:
        self.host = host.rstrip("/")
        self.model = model
        self.timeout = timeout

    def analyze(self, logs: list[str], incident: dict[str, Any]) -> LogDiagnosis:
        prompt = self._build_prompt(logs, incident)
        body = json.dumps({
            "model": self.model,
            "prompt": prompt,
            "system": _SYSTEM,
            "format": "json",
            "stream": False,
        }).encode()
        req = urllib.request.Request(
            f"{self.host}/api/generate", data=body, method="POST",
            headers={"Content-Type": "application/json"},
        )
        # TODO(model): tune prompt + pick the production model against the held-out eval set.
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 (localhost)
            outer = json.loads(resp.read().decode())
        inner = json.loads(outer.get("response", "{}"))
        return LogDiagnosis(**inner)

    @staticmethod
    def _build_prompt(logs: list[str], incident: dict[str, Any]) -> str:
        head = (f"Incident: {incident.get('reason', '?')} on "
                f"{incident.get('namespace', '?')}/{incident.get('workload', '?')}\n"
                "Recent (scrubbed) log lines:\n")
        return head + "\n".join(logs)
