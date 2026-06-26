"""Default, zero-friction provider: a hosted, fine-tuned small model.

``pip install kubepilot && kubepilot run`` works out of the box because this provider
needs no API key and no local model — it POSTs the *already scrubbed* log chunk to the
KubePilot cloud endpoint, which runs a fine-tuned ~1.5B model specialised for crash-log
RCA and returns a structured verdict.

Trust contract (enforced upstream of here, in scrub.py + the router):
* only scrubbed lines are sent — JWTs, passwords, tokens and IPs are already redacted;
* the payload is capped (last ~100 error lines), never a raw log dump;
* the backend rate-limits per hashed cluster id and offers a self-hosted / Ollama path.

NOTE: this is a scaffold. The hosted endpoint + fine-tuned model live in a separate
service (out of scope for this repo). Until it exists, ``analyze`` raises on connection
and the router degrades to "no log diagnosis", leaving the deterministic plan intact.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from .base import LogAnalyzer
from .schema import LogDiagnosis

# Hosted endpoint. Overridable via the control-plane api_url for self-hosters.
DEFAULT_CLOUD_URL = "https://api.kubepilot.dev"


class RemoteSLMProvider(LogAnalyzer):
    name = "remote"

    def __init__(self, api_url: str = DEFAULT_CLOUD_URL, *, api_key: str = "",
                 tenant: str = "default", timeout: int = 20) -> None:
        self.api_url = (api_url or DEFAULT_CLOUD_URL).rstrip("/")
        self.api_key = api_key
        self.tenant = tenant
        self.timeout = timeout

    def analyze(self, logs: list[str], incident: dict[str, Any]) -> LogDiagnosis:
        payload = json.dumps({
            "reason": incident.get("reason", ""),
            "namespace": incident.get("namespace", ""),
            "workload": incident.get("workload", incident.get("name", "")),
            "container": incident.get("container", ""),
            "logs": logs,  # already scrubbed + capped by the router
        }).encode()
        headers = {"Content-Type": "application/json", "X-Tenant-Id": self.tenant}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(
            f"{self.api_url}/v1/k8s/diagnose-logs", data=payload, method="POST", headers=headers,
        )
        # TODO(backend): point at the fine-tuned 1.5B model service; handle 429 throttle
        # with a "switch to --log-provider=ollama or BYO key" hint.
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 (https)
            data = json.loads(resp.read().decode())
        return LogDiagnosis(**_unwrap(data))


def _unwrap(data: Any) -> dict[str, Any]:
    """Accept either the bare object or a {"diagnosis": {...}} envelope."""
    if isinstance(data, dict) and isinstance(data.get("diagnosis"), dict):
        return data["diagnosis"]
    return data if isinstance(data, dict) else {}
