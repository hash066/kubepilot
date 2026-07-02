"""Outbound event notifications — Slack + a generic webhook.

Metrics ([`metrics.py`](metrics.py)) are for *state* you scrape; this is for *events* worth a
ping: a fix was applied, a PR was opened, a remediation failed. Integration-first — it lands in
the channel your team already watches instead of a KubePilot-only inbox.

Stdlib ``urllib`` (same defensive pattern as :mod:`gitops` / :mod:`uplink`): every send swallows
its errors and returns a bool, so a flaky webhook can never slow or break the remediation loop.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any


class Notifier:
    """Fan an event out to whichever webhooks are configured (any subset)."""

    def __init__(self, *, slack_webhook: str = "", webhook_url: str = "",
                 cluster_id: str = "", timeout: int = 10) -> None:
        self.slack_webhook = slack_webhook
        self.webhook_url = webhook_url
        self.cluster_id = cluster_id or "kubepilot"
        self.timeout = timeout

    def notify(self, event: str, text: str, **data: Any) -> bool:
        """Send one event. Returns True if at least one webhook accepted it."""
        ok = False
        if self.slack_webhook:
            ok = self._post(self.slack_webhook, {"text": f"[{self.cluster_id}] {text}"}) or ok
        if self.webhook_url:
            payload = {"event": event, "cluster": self.cluster_id, "text": text, **data}
            ok = self._post(self.webhook_url, payload) or ok
        return ok

    def _post(self, url: str, payload: dict[str, Any]) -> bool:
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode(), method="POST",
            headers={"Content-Type": "application/json", "User-Agent": "kubepilot"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout):  # noqa: S310 (operator URL)
                return True
        except (urllib.error.URLError, OSError, ValueError):
            return False


def from_config(cfg: Any) -> Notifier | None:
    """Build a :class:`Notifier` from config, or ``None`` when no webhook is set."""
    slack = getattr(cfg, "slack_webhook", "")
    generic = getattr(cfg, "webhook_url", "")
    if not (slack or generic):
        return None
    return Notifier(slack_webhook=slack, webhook_url=generic,
                    cluster_id=getattr(cfg, "cluster_id", ""))
