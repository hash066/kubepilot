"""The closed label taxonomy — the single biggest quality lever in the dataset.

If labels are free text, the model learns noise: ``thread_pool_exhaustion`` vs
``ThreadPoolExhausted`` vs ``thread pool exhausted`` become three classes. We pin a
canonical set of ``reason`` values and force every labeler (and the structured-output
schema) to choose from it, with ``other`` as the explicit escape hatch.

These are *application-level* crash reasons — the opaque tier-two cases the deterministic
engine cannot name from the pod status object. Structured infra faults (OOMKilled,
ImagePullBackOff, …) are handled deterministically and are deliberately NOT in this set.
"""

from __future__ import annotations

# reason -> one-line definition (the definition is fed to the labeler as guidance)
REASONS: dict[str, str] = {
    "missing_env_or_config": "Required env var, config key, or mounted file absent/empty at boot.",
    "db_connection_failed": "Cannot connect to a database (refused, DNS, auth, TLS, wrong DSN).",
    "db_pool_exhausted": "Connection/thread pool drained; requests block then time out.",
    "dependency_unavailable": "A downstream service/cache/queue is unreachable or erroring.",
    "port_already_in_use": "Bind failed because the port/address is taken (EADDRINUSE).",
    "unhandled_exception": "Uncaught exception/panic on startup or first request path.",
    "null_pointer_or_undefined": "Null/nil dereference or undefined access crashes the process.",
    "out_of_memory_app": "App-level OOM/heap exhaustion (not the cgroup OOM-killer).",
    "thread_pool_exhaustion": "Worker/event-loop threads exhausted (e.g. libuv, Tomcat).",
    "migration_failed": "DB schema migration errored or left the schema half-applied.",
    "permission_denied": "Filesystem / API / RBAC permission error stops the process.",
    "tls_cert_error": "TLS handshake/verification failure (expired, untrusted, SNI mismatch).",
    "serialization_error": "Failed to parse/serialize a payload (JSON/proto/yaml) on a hot path.",
    "version_incompatibility": "Library/runtime/API version mismatch (NoSuchMethod, ABI, schema).",
    "resource_limit_hit": "A non-memory limit hit: file descriptors, disk full, quota, rate cap.",
    "deadlock_or_livelock": "Threads/coroutines stuck waiting on each other; no forward progress.",
    "bad_entrypoint_or_command": "Wrong command/entrypoint/args; binary not found or exits immediately.",
    "panic_segfault": "Native crash — segfault, SIGABRT, Go panic with stack unwind.",
    "other": "A real crash whose cause does not fit any category above.",
}

REASON_NAMES: list[str] = list(REASONS)

# Frameworks/runtimes we tag samples with — also the axis we hold out on for the eval set,
# so we measure generalization to a stack the model didn't train on.
FRAMEWORKS: list[str] = [
    "spring", "nodejs", "django", "flask", "rails", "go", "dotnet",
    "postgres", "redis", "nginx", "jvm", "python", "kubernetes", "unknown",
]


def is_valid_reason(reason: str) -> bool:
    return reason in REASONS


def guidance_block() -> str:
    """Render the taxonomy as instruction text for the labeler prompt."""
    return "\n".join(f"- {name}: {desc}" for name, desc in REASONS.items())
