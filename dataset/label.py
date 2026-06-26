"""Label raw crash logs into the strict schema, using Claude.

This is the only place a large model is used in the pipeline — and it labels the *real*
(clean) log, so the label reflects the genuine crash, not the injected noise. The model is
constrained two ways: the ``reason`` must be one of the taxonomy enum values (enforced by
structured outputs), and ``confidence`` is clamped to 0–100 client-side (structured
outputs don't support numeric range constraints).

Uses the official Anthropic Python SDK with structured outputs (``output_config.format``)
and adaptive thinking. Default model ``claude-opus-4-8`` — for a cheaper bulk run, set
``KUBEPILOT_LABEL_MODEL`` (e.g. ``claude-haiku-4-5``) and/or ``KUBEPILOT_LABEL_EFFORT=low``.

    export ANTHROPIC_API_KEY=...
    python -m dataset.label                 # labels every data/raw/*.jsonl
    python -m dataset.label --limit 50      # smoke test
"""

from __future__ import annotations

import argparse
import json
import os

from .common import LABELED, RAW, append_jsonl, read_jsonl
from .taxonomy import REASON_NAMES, guidance_block, is_valid_reason

MODEL = os.environ.get("KUBEPILOT_LABEL_MODEL", "claude-opus-4-8")
EFFORT = os.environ.get("KUBEPILOT_LABEL_EFFORT", "high")

_SYSTEM = f"""You are a Kubernetes/application crash-log analyst building a training dataset.
Given recent container log lines, identify the single root cause of the crash.

Choose `reason` from EXACTLY this closed taxonomy (pick `other` only if none truly fit):
{guidance_block()}

`culprit_process` is the component/process/class at fault, as it appears in the logs —
e.g. "spring:HikariCP", "node:libuv", "pid 1: python", "django.db.backends".
`confidence` is your 0-100 certainty. If the log is ambiguous or truncated, say so with a
lower confidence rather than guessing a specific reason.
Base your answer ONLY on the log; the title/hint is weak and may be wrong."""

_SCHEMA = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "reason": {"type": "string", "enum": REASON_NAMES},
            "confidence": {"type": "integer"},
            "culprit_process": {"type": "string"},
        },
        "required": ["reason", "confidence", "culprit_process"],
        "additionalProperties": False,
    },
}


def _build_client():
    import anthropic  # lazy import — only needed when actually labeling
    return anthropic.Anthropic()


def _user_prompt(sample: dict) -> str:
    hint = sample.get("reason_hint", "")
    answer = (sample.get("meta") or {}).get("accepted_answer", "")
    parts = [f"Framework hint: {sample.get('framework', 'unknown')}"]
    if hint:
        parts.append(f"Title/hint (weak signal): {hint}")
    if answer:
        parts.append(f"Accepted answer excerpt (weak signal): {answer[:800]}")
    parts.append("Log:\n" + sample.get("log", ""))
    return "\n".join(parts)


def label_one(client, sample: dict) -> dict | None:
    resp = client.messages.create(
        model=MODEL,
        max_tokens=1024,
        thinking={"type": "adaptive"},
        output_config={"effort": EFFORT, "format": _SCHEMA},
        system=_SYSTEM,
        messages=[{"role": "user", "content": _user_prompt(sample)}],
    )
    if resp.stop_reason == "refusal":
        return None
    text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
    if not text:
        return None
    try:
        out = json.loads(text)
    except ValueError:
        return None
    reason = str(out.get("reason", ""))
    if not is_valid_reason(reason):
        return None
    return {
        "log": sample.get("log", ""),
        "source": sample.get("source", ""),
        "framework": sample.get("framework", "unknown"),
        "url": sample.get("url", ""),
        "reason": reason,
        "confidence": max(0, min(100, int(out.get("confidence", 0)))),
        "culprit_process": str(out.get("culprit_process", "") or "unknown")[:120],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Label raw crash logs with Claude.")
    ap.add_argument("--limit", type=int, default=0, help="cap total samples (0 = all)")
    ap.add_argument("--out", default=str(LABELED / "labeled.jsonl"))
    args = ap.parse_args()

    raw = [r for f in sorted(RAW.glob("*.jsonl")) for r in read_jsonl(f)]
    if args.limit:
        raw = raw[: args.limit]
    if not raw:
        print("no raw samples found — run a tier1/tier2 collector first.")
        return 1

    client = _build_client()
    out_path = LABELED / "labeled.jsonl"
    out_path.unlink(missing_ok=True)
    ok = skipped = 0
    for i, sample in enumerate(raw, 1):
        try:
            rec = label_one(client, sample)
        except Exception as exc:  # noqa: BLE001 — keep the run going; report at the end
            print(f"  [{i}/{len(raw)}] error: {exc}")
            rec = None
        if rec:
            append_jsonl(out_path, rec)
            ok += 1
        else:
            skipped += 1
        if i % 25 == 0:
            print(f"  {i}/{len(raw)} — {ok} labeled, {skipped} skipped")
    print(f"done: {ok} labeled, {skipped} skipped -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
