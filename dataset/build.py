"""Assemble the final training/eval set from labeled crashes.

The pipeline, per labeled sample:

    real log ──► tier3.augment (inject noise, N variants) ──► scrub.prepare_logs ──► input

The **scrub** step is the load-bearing one: it is the *exact* same
``kubepilot.loganalysis.scrub.prepare_logs`` the CLI runs in production (cap to ~100 lines,
drop INFO/DEBUG, redact JWT/password/token/IP). Training on the post-scrub distribution is
what makes the model robust to the real, noisy, redacted input it will actually see — and
the Tier-3 noise that scrub *doesn't* strip (WARN / unrelated ERROR) is exactly the hard
distractor we want it to learn to ignore.

Then: dedup on the scrubbed input, and split holding out whole frameworks for eval so we
measure generalization, not memorization.

    python -m dataset.build --variants 3 --holdout go,redis
"""

from __future__ import annotations

import argparse
import json
from collections import Counter

from . import tier3_trash
from .common import LABELED, OUT, TrainPair, dedup, holdout_split, read_jsonl, write_jsonl


def _scrub(text: str) -> list[str]:
    # Imported here so the rest of the pipeline doesn't require the kubepilot package.
    from kubepilot.loganalysis import scrub
    return scrub.prepare_logs(text)


def build(variants: int, holdout: set[str]) -> tuple[list[dict], list[dict]]:
    labeled = list(read_jsonl(LABELED / "labeled.jsonl"))
    if not labeled:
        raise SystemExit("no labeled data — run `python -m dataset.label` first.")

    pairs: list[dict] = []
    for rec in labeled:
        for variant in tier3_trash.augment(rec["log"], variants=variants):
            lines = _scrub(variant)
            if len(lines) < 2:  # nothing useful survived scrubbing
                continue
            pairs.append(TrainPair(
                input=lines,
                reason=rec["reason"],
                confidence=int(rec["confidence"]),
                culprit_process=rec["culprit_process"],
                source=rec["source"],
                framework=rec.get("framework", "unknown"),
                url=rec.get("url", ""),
            ).to_dict())

    pairs = dedup(pairs, key="input")  # fingerprint over the joined scrubbed lines
    return holdout_split(pairs, holdout)


def _card(train: list[dict], eval_: list[dict]) -> str:
    def dist(rows: list[dict], field: str) -> dict:
        return dict(Counter(r[field] for r in rows).most_common())
    return json.dumps({
        "train": len(train), "eval": len(eval_),
        "train_reasons": dist(train, "reason"),
        "eval_reasons": dist(eval_, "reason"),
        "train_frameworks": dist(train, "framework"),
        "eval_frameworks": dist(eval_, "framework"),
    }, indent=2)


def main() -> int:
    ap = argparse.ArgumentParser(description="Build train/eval JSONL from labeled crashes.")
    ap.add_argument("--variants", type=int, default=3, help="noisy variants per real log")
    ap.add_argument("--holdout", default="go,redis",
                    help="comma-separated frameworks reserved entirely for eval")
    args = ap.parse_args()

    holdout = {f.strip() for f in args.holdout.split(",") if f.strip()}
    train, eval_ = build(args.variants, holdout)

    n_train = write_jsonl(OUT / "train.jsonl", train)
    n_eval = write_jsonl(OUT / "eval.jsonl", eval_)
    card = _card(train, eval_)
    (OUT / "dataset_card.json").write_text(card, encoding="utf-8")

    print(f"train: {n_train} -> {OUT / 'train.jsonl'}")
    print(f"eval:  {n_eval} -> {OUT / 'eval.jsonl'}  (holdout frameworks: {sorted(holdout)})")
    print(card)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
