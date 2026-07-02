"""Evaluate the log-RCA model on the framework-holdout set — the release gate.

Produces the number that turns HN stars into design-partner trust: *reason accuracy on
frameworks the model never trained on*, vs a regex baseline it must beat.

    python -m dataset.eval --predictor baseline                     # no deps, instant
    python -m dataset.eval --predictor openai  --holdout go,redis   # your Nebius model
    python -m dataset.eval --predictor ollama  --file data/out/eval.jsonl

The model predictors **reuse KubePilot's own providers** (``kubepilot.loganalysis``), so the
eval measures exactly what the CLI does at inference — same prompt, same parsing. A tuned model
emits taxonomy reasons directly; a stock model won't, and the gap is the point of fine-tuning.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable

from .common import OUT, read_jsonl
from .taxonomy import REASON_NAMES

# ── regex baseline — the bar the model must clear ────────────────────────────────
# Ordered specific → generic; first hit wins. Deliberately simple: this is the "could a
# few greps do it?" control.
_BASELINE_RULES: list[tuple[str, str]] = [
    (r"eaddrinuse|address already in use|bind.*in use", "port_already_in_use"),
    (r"outofmemory|java heap space|heap out of memory|fatal.*allocation failed", "out_of_memory_app"),
    (r"hikaripool|pool exhausted|timeout.*acquir|too many connections", "db_pool_exhausted"),
    (r"econnrefused|connection refused|could not connect to (server|database)|"
     r"no route to host", "db_connection_failed"),
    (r"nullpointerexception|nil pointer|undefined is not|cannot read propert", "null_pointer_or_undefined"),
    (r"sigsegv|segmentation fault|sigabrt|goroutine\b.*panic|panic:", "panic_segfault"),
    (r"x509|tls handshake|certificate (has expired|verify failed|is not trusted)", "tls_cert_error"),
    (r"eacces|permission denied|forbidden.*rbac|operation not permitted", "permission_denied"),
    (r"no such file|not found: command|exec format error|executable file not found",
     "bad_entrypoint_or_command"),
    (r"migration (failed|error)|alembic|flyway|liquibase.*error", "migration_failed"),
    (r"nosuchmethod|classnotfound|unsupported class version|abi|incompatible version",
     "version_incompatibility"),
    (r"json.*(parse|decode)|unmarshal|deserializ|unexpected token", "serialization_error"),
    (r"too many open files|no space left|disk (full|quota)|rate limit", "resource_limit_hit"),
    (r"deadlock|livelock|stuck waiting", "deadlock_or_livelock"),
    (r"thread pool|libuv|event loop|worker.*exhaust", "thread_pool_exhaustion"),
    (r"missing (env|environment|config)|is not set|required.*variable", "missing_env_or_config"),
    (r"unavailable|502 bad gateway|503|upstream", "dependency_unavailable"),
    (r"traceback|exception|error:", "unhandled_exception"),
]
_BASELINE = [(re.compile(p, re.IGNORECASE), r) for p, r in _BASELINE_RULES]


def baseline_predict(lines: list[str]) -> str:
    text = "\n".join(lines)
    for pat, reason in _BASELINE:
        if pat.search(text):
            return reason
    return "other"


# ── model predictors (reuse the CLI's providers) ─────────────────────────────────
def _model_predict(provider: Any) -> Callable[[list[str]], str]:
    stub = {"reason": "", "namespace": "", "workload": "", "name": "", "container": ""}

    def predict(lines: list[str]) -> str:
        try:
            diag = provider.analyze(lines, stub)
        except Exception:
            return "__error__"
        return (diag.reason or "").strip()

    return predict


def _build_predictor(name: str) -> tuple[Callable[[list[str]], str], str]:
    if name == "baseline":
        return baseline_predict, "baseline"
    if name == "openai":
        import os

        from kubepilot.loganalysis.openai_provider import OpenAICompatProvider
        base = os.environ.get("KUBEPILOT_LLM_BASE_URL", "")
        model = os.environ.get("KUBEPILOT_LLM_MODEL", "")
        key = os.environ.get("KUBEPILOT_LLM_KEY", "")
        if not (base and model and key):
            raise SystemExit("openai predictor needs KUBEPILOT_LLM_BASE_URL / _MODEL / _KEY")
        return _model_predict(OpenAICompatProvider(base, api_key=key, model=model)), model
    if name == "ollama":
        import os

        from kubepilot.loganalysis.ollama import OllamaLocalProvider
        host = os.environ.get("KUBEPILOT_OLLAMA_HOST", "http://localhost:11434")
        model = os.environ.get("KUBEPILOT_OLLAMA_MODEL", "qwen2.5-coder:1.5b")
        return _model_predict(OllamaLocalProvider(host, model=model)), model
    raise SystemExit(f"unknown predictor '{name}'")


# ── scoring ──────────────────────────────────────────────────────────────────────
def _norm(reason: str) -> str:
    return reason.strip().lower().replace(" ", "_")


def score(rows: list[dict[str, Any]], predict: Callable[[list[str]], str]) -> dict[str, Any]:
    per_fw: dict[str, list[int]] = {}
    correct = errors = 0
    confusion: dict[tuple[str, str], int] = {}
    for row in rows:
        gold = _norm(str(row.get("reason", "")))
        pred = predict(list(row.get("input", [])))
        if pred == "__error__":
            errors += 1
            hit = 0
        else:
            hit = int(_norm(pred) == gold)
        correct += hit
        if not hit and pred != "__error__":
            confusion[(gold, _norm(pred))] = confusion.get((gold, _norm(pred)), 0) + 1
        per_fw.setdefault(str(row.get("framework", "unknown")), []).append(hit)
    n = len(rows)
    return {
        "n": n,
        "accuracy": correct / n if n else 0.0,
        "errors": errors,
        "by_framework": {fw: sum(h) / len(h) for fw, h in sorted(per_fw.items())},
        "framework_n": {fw: len(h) for fw, h in per_fw.items()},
        "top_confusions": sorted(confusion.items(), key=lambda kv: -kv[1])[:8],
    }


def _report(name: str, model: str, base: dict, res: dict, holdout: set[str]) -> str:
    pp = (res["accuracy"] - base["accuracy"]) * 100
    out = [
        f"## Log-RCA eval — predictor: {name}" + (f"  (model: {model})" if model != name else ""),
        "",
        f"N={res['n']}  ·  reason accuracy **{res['accuracy']:.1%}**  "
        f"(baseline {base['accuracy']:.1%}, {pp:+.1f}pp)"
        + (f"  ·  {res['errors']} provider errors" if res["errors"] else ""),
        "",
        f"By framework{' (holdout marked *)' if holdout else ''}:",
        "",
        "| framework | n | accuracy | baseline |",
        "|---|---|---|---|",
    ]
    for fw, acc in res["by_framework"].items():
        star = "*" if fw in holdout else ""
        out.append(f"| {fw}{star} | {res['framework_n'][fw]} | {acc:.1%} | "
                   f"{base['by_framework'].get(fw, 0.0):.1%} |")
    if res["top_confusions"]:
        out += ["", "Top confusions (gold -> predicted):",
                *[f"- {g} -> {p}  x{c}" for (g, p), c in res["top_confusions"]]]
    return "\n".join(out) + "\n"


def main() -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows cp1252 can't encode the report glyphs
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="Evaluate log-RCA on the framework-holdout set.")
    ap.add_argument("--predictor", choices=["baseline", "openai", "ollama"], default="baseline")
    ap.add_argument("--file", type=Path, default=OUT / "eval.jsonl")
    ap.add_argument("--holdout", default="", help="comma-list to mark as held-out in the table")
    ap.add_argument("--json", type=Path, default=None, help="also write the raw report JSON here")
    args = ap.parse_args()

    rows = list(read_jsonl(args.file))
    if not rows:
        raise SystemExit(f"no eval rows at {args.file} — run `python -m dataset.build` first "
                         "(or pass --file dataset/eval_sample.jsonl to smoke-test).")
    bad = {_norm(r.get("reason", "")) for r in rows} - set(REASON_NAMES)
    if bad:
        print(f"[warn] eval rows contain non-taxonomy reasons (ignored in scoring): {sorted(bad)}")

    holdout = {f.strip() for f in args.holdout.split(",") if f.strip()}
    predict, model = _build_predictor(args.predictor)
    base = score(rows, baseline_predict)
    res = base if args.predictor == "baseline" else score(rows, predict)

    print(_report(args.predictor, model, base, res, holdout))
    if args.json:
        args.json.write_text(json.dumps({"predictor": args.predictor, "model": model,
                                         "result": res, "baseline": base}, indent=2, default=list),
                             encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
