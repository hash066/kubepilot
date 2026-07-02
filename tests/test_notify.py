"""Webhook notifier — Slack + generic payloads, fan-out, and the degrade guard."""

from __future__ import annotations

import json
import urllib.error
from types import SimpleNamespace

from kubepilot import notify


class _CM:
    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def _capture(monkeypatch) -> list[dict]:
    calls: list[dict] = []

    def fake_urlopen(req, timeout=10):
        calls.append({"url": req.full_url, "body": json.loads(req.data.decode())})
        return _CM()

    monkeypatch.setattr(notify.urllib.request, "urlopen", fake_urlopen)
    return calls


def test_fans_out_to_slack_and_generic(monkeypatch):
    calls = _capture(monkeypatch)
    n = notify.Notifier(slack_webhook="https://hooks.slack/x",
                        webhook_url="https://hook/y", cluster_id="prod-eu-1")
    assert n.notify("remediation_applied", "healed cart", incident="abc") is True

    by_url = {c["url"]: c["body"] for c in calls}
    assert set(by_url) == {"https://hooks.slack/x", "https://hook/y"}
    # Slack gets a human string, cluster-prefixed
    assert by_url["https://hooks.slack/x"]["text"].startswith("[prod-eu-1] ")
    # generic gets the structured event
    g = by_url["https://hook/y"]
    assert g["event"] == "remediation_applied" and g["cluster"] == "prod-eu-1"
    assert g["incident"] == "abc"


def test_degrades_on_error(monkeypatch):
    def boom(_req, timeout=10):
        raise urllib.error.URLError("webhook down")

    monkeypatch.setattr(notify.urllib.request, "urlopen", boom)
    assert notify.Notifier(slack_webhook="https://x").notify("e", "t") is False


def test_from_config_gating():
    off = SimpleNamespace(slack_webhook="", webhook_url="", cluster_id="")
    assert notify.from_config(off) is None
    on = SimpleNamespace(slack_webhook="https://x", webhook_url="", cluster_id="c1")
    n = notify.from_config(on)
    assert isinstance(n, notify.Notifier) and n.cluster_id == "c1"
