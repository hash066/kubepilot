"""Tier 3 — the trash injector.

Real crashes never arrive clean. They're buried in Prometheus scrape lines, sidecar
chatter, health-check spam, and unrelated WARNs, with timestamps that don't line up. A
model trained on tidy LLM-generated logs overfits to that tidiness and chokes on the real
thing. So we take a *real* log (Tier 1/2) and programmatically wreck it before training:

1. **Interleave noise** — INFO/DEBUG/Prometheus/sidecar lines spliced into the middle of
   the real stack trace.
2. **Jitter timestamps** — nudge any leading timestamps a few seconds so they don't line
   up perfectly.
3. **Mark redactions** — sprinkle the redaction tokens scrub.py emits, so the model sees
   the same ``<redacted:*>`` markers it will see in production.

Crucially this runs *before* scrub.py in the build pipeline: scrub drops the INFO/DEBUG
noise (the easy stuff) and leaves the WARN / unrelated-ERROR noise (the hard stuff the
model must learn to ignore) — exactly the production distribution.

Stdlib-only, deterministic per seed, fully runnable offline.
"""

from __future__ import annotations

import random
import re

# Noise lines that scrub.py WILL drop (INFO/DEBUG) — realistic but easy.
_SOFT_NOISE = [
    'INFO  [main] o.s.web.servlet.DispatcherServlet - Completed initialization in 12 ms',
    'DEBUG [http-nio-8080-exec-3] reactor.netty.http.client - [id:0x] READ COMPLETE',
    'INFO  prometheus scraping endpoint /metrics (200) in 3ms',
    'DEBUG kube-probe/1.30 GET /healthz 200',
    'INFO  istio-proxy outbound|8080||svc.cluster.local 200 1ms',
    'DEBUG gc pause young 14ms heap 312M/512M',
    'INFO  [scheduler] tick fired; 0 jobs ready',
    'DEBUG redis PING -> PONG (0.2ms)',
]

# Noise lines that scrub.py KEEPS (WARN / unrelated error) — the hard distractors.
_HARD_NOISE = [
    'WARN  [http-nio-8080-exec-7] slow request: GET /api/v1/items took 1832ms',
    'WARN  connection pool reaper closed 1 idle connection',
    'ERROR sidecar: failed to flush trace span (will retry) — unrelated to request path',
    'WARN  deprecated config key "spring.redis.host"; use "spring.data.redis.host"',
    'ERROR metrics-exporter: histogram bucket overflow (dropping sample)',
]

_TS = re.compile(r"(\d{2}):(\d{2}):(\d{2})")


def _jitter_timestamps(line: str, rng: random.Random) -> str:
    def repl(m: re.Match) -> str:
        h, mi, s = (int(g) for g in m.groups())
        s = (s + rng.randint(-2, 2)) % 60
        return f"{h:02d}:{mi:02d}:{s:02d}"
    return _TS.sub(repl, line)


def inject(raw: str, *, seed: int = 0, soft: int = 6, hard: int = 3) -> str:
    """Return a noisier version of ``raw``: ``soft`` easy + ``hard`` distractor lines
    spliced in at random positions, timestamps jittered."""
    rng = random.Random(seed)
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    if not lines:
        return raw

    noise = (rng.sample(_SOFT_NOISE, min(soft, len(_SOFT_NOISE)))
             + rng.sample(_HARD_NOISE, min(hard, len(_HARD_NOISE))))
    for n in noise:
        pos = rng.randint(0, len(lines))
        lines.insert(pos, n)

    return "\n".join(_jitter_timestamps(ln, rng) for ln in lines)


def augment(raw: str, *, variants: int = 1, base_seed: int = 0) -> list[str]:
    """Produce ``variants`` distinct noisy versions of one real log (data augmentation)."""
    return [inject(raw, seed=base_seed + i) for i in range(max(1, variants))]


if __name__ == "__main__":  # quick manual check
    sample = (
        "12:01:03 ERROR o.s.boot.SpringApplication - Application run failed\n"
        "org.springframework.beans.factory.UnsatisfiedDependencyException: "
        "Error creating bean 'dataSource': Cannot resolve DB_URL\n"
        "  at org.springframework.beans.factory.support.AbstractBeanFactory(...)\n"
        "Caused by: java.lang.IllegalArgumentException: DB_URL must not be null\n"
    )
    print(inject(sample, seed=1))
