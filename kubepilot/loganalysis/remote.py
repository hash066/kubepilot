"""Keyless provider: a log-analysis proxy that you host (see ``proxy/``).

The proxy holds the model key, so the people running KubePilot need none. There is no default
address on purpose: naming a host nobody has verified would send logs to whoever owns it.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from .base import LogAnalyzer
from .schema import LogDiagnosis


class RemoteSLMProvider(LogAnalyzer):
    name = "remote"

    def __init__(self, api_url: str, *, api_key: str = "",
                 tenant: str = "default", timeout: int = 20) -> None:
        self.api_url = api_url.rstrip("/")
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
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 (https)
            data = json.loads(resp.read().decode())
        return LogDiagnosis(**_unwrap(data))


def _unwrap(data: Any) -> dict[str, Any]:
    """Accept either the bare object or a {"diagnosis": {...}} envelope."""
    if isinstance(data, dict) and isinstance(data.get("diagnosis"), dict):
        return data["diagnosis"]
    return data if isinstance(data, dict) else {}
