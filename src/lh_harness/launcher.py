"""Background launcher that promotes queue entries into supervised runs.

The launcher is an asyncio task started with the Web API. It polls the
``QueueStore``, evaluates capacity from ``[queue.capacity]``, counts active runs
per trio, skips workspaces that already have an active run, and launches the
highest-priority eligible entry through the same ``supervisor.create_run`` path
used by ``POST /api/runs``.

Capacity is enforced at TWO levels: the per-trio caps in ``[queue.capacity]``
(one lane each, whose sum can exceed the node's own maximum) and the node-wide
ceiling in ``[queue] node_max_runs`` — the value this node advertises to the
fleet registry as ``maxConcurrentRuns``.  The tighter of the two wins.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .safe_subprocess import child_env, git_argv
from .config import DEFAULT_NODE_MAX_RUNS, PROJECT_CONFIG_PATH, load_run_defaults
from .contention import ContentionGroup, detect_contention, groups_to_json
from .queue import (
    DEFAULT_QUOTA_BACKOFF_MINUTES,
    QueueEntry,
    QueueStore,
    acquire_lease,
    default_queue_config,
    normalize_quota_backoff_minutes,
    queue_config_from_config,
    read_lease,
)
from .restart_recovery import (
    INTERRUPTED_BY_RESTART,
    ServiceEpoch,
    begin_service_epoch,
    classify_worker_death,
    death_took_a_shutdown_signal,
    probe_open_pr_gh_strict,
    reconcile_interrupted_run,
    workspace_worker_is_alive,
)
from .settings_store import SettingsStore, active_runtime, open_from_environment, trio_role_overrides
from .supervisor.lifecycle import ACTIVE_STATUSES, TERMINAL_STATUSES, canonical_lifecycle_status
from .supervisor.service import _ROLE_KEYS, auditor_read_only_violation
from .workspace_guard import (
    WorkspaceBaseError,
    prepare_workspace_base,
    probe_open_pr_gh,
    require_git_checkout,
    resolve_run_base,
)
from .workspace_identity import resolve_many

# ``httpx`` is already a transitive dependency of FastAPI/TestClient, but the
# launcher must not fail to import when it is absent.
try:
    import httpx
except ImportError:  # pragma: no cover
    httpx = None  # type: ignore


_MAX_REASON_LEN = 4_000

logger = logging.getLogger(__name__)

# Maintenance manifest (fc-H4a): POST /api/maintenance/suspend stops every
# active run and records it here so a later /api/maintenance/resume can put
# the same runs back with mode="continue".  The file lives beside the drain
# flag (``runs_root/queue/``); the launcher consults it so a maintenance-
# stopped run is never reconciled to a failed queue entry while it waits for
# its resume.
#
# LHH-SUSPEND-TIMEOUT (2026-10-08 incident, deploy-ct110 run 37737427710):
# manifests are now written per suspend id
# (``maintenance_manifest_<suspend_id>.json``) and resume may only consume the
# manifest of the suspend id it was given (or of the suspend this process
# currently has open).  The incident mechanism was a resume step consuming a
# stale manifest from an older suspend and reviving run
# 20261008T054411Z_4c9cce84 a day later; keying the manifest to the suspend id
# makes that revival path structurally impossible.  The bare legacy name is
# still honoured for reconciliation protection and tolerant reads so a
# pre-upgrade manifest keeps protecting its parked runs, but nothing new is
# ever written to it.
MAINTENANCE_MANIFEST_NAME = "maintenance_manifest.json"


def maintenance_manifest_path(
    runs_root: str | Path, suspend_id: str | None = None
) -> Path:
    """Path of a maintenance manifest inside the queue directory.

    With ``suspend_id`` the path is keyed to that one suspend; without it the
    legacy (pre-suspend-id) path is returned for tolerant readers.
    """

    if suspend_id:
        return Path(runs_root) / "queue" / f"maintenance_manifest_{suspend_id}.json"
    return Path(runs_root) / "queue" / MAINTENANCE_MANIFEST_NAME


def read_maintenance_manifest(
    runs_root: str | Path, suspend_id: str | None = None
) -> dict[str, Any]:
    """Read a maintenance manifest, tolerating absence and corruption.

    A missing or unreadable manifest maps to the empty shape so consumers
    (launcher reconciliation, /api/maintenance GET) never crash on a file a
    half-finished deploy left behind.
    """

    try:
        data = json.loads(
            maintenance_manifest_path(runs_root, suspend_id).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return {"runs": []}
    if not isinstance(data, dict) or not isinstance(data.get("runs"), list):
        return {"runs": []}
    return data


def maintenance_manifest_run_ids(runs_root: str | Path) -> set[str]:
    """Run ids currently parked by any maintenance suspend for this root.

    Reconciliation protection deliberately ignores suspend-id provenance: a
    parked run must not be reconciled to failed no matter which suspend parked
    it.  (Revival, by contrast, is id-keyed in ``/api/maintenance/resume``.)
    """

    paths = [maintenance_manifest_path(runs_root)]
    try:
        paths.extend(sorted((Path(runs_root) / "queue").glob("maintenance_manifest_*.json")))
    except OSError:
        pass
    run_ids: set[str] = set()
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not isinstance(data.get("runs"), list):
            continue
        run_ids.update(
            str(item["run_id"])
            for item in data["runs"]
            if isinstance(item, dict) and item.get("run_id")
        )
    return run_ids


# Maintenance launch pause (LHH-SUSPEND-TIMEOUT): a flag distinct from the
# operator drain (task 242), set synchronously by POST
# /api/maintenance/suspend BEFORE any run is paused so nothing new can launch
# inside the suspend window even for an instant.  It is deliberately NOT the
# drain flag: the drain is operator-owned state with its own reason and is
# cleared by deploy steps independently of the suspend outcome (the 2026-10-08
# incident had the drain cleared while the timed-out suspend window was still
# unresolved, letting the launcher start POOL-256K in the gap).  Owning a
# separate flag lets the suspend/resume paths set and clear it idempotently
# without ever mutating the operator's drain state.
MAINTENANCE_LAUNCH_PAUSE_NAME = "maintenance_launch_pause.json"


def maintenance_launch_pause_path(runs_root: str | Path) -> Path:
    """Path of the maintenance launch-pause flag inside the queue directory."""

    return Path(runs_root) / "queue" / MAINTENANCE_LAUNCH_PAUSE_NAME


def read_maintenance_launch_pause(runs_root: str | Path) -> dict[str, Any]:
    """Read the launch-pause flag; absence or corruption reads as not paused.

    The launch gate must fail open here: an unreadable flag file must not
    freeze every launch forever.  ``set_maintenance_launch_pause`` rewrites
    the file wholesale, so a torn or corrupt flag is repaired by the next
    suspend.
    """

    try:
        data = json.loads(
            maintenance_launch_pause_path(runs_root).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return {"enabled": False}
    if not isinstance(data, dict):
        return {"enabled": False}
    return {
        "enabled": bool(data.get("enabled")),
        "reason": data.get("reason"),
        "suspend_id": data.get("suspend_id"),
        "set_at": data.get("set_at"),
    }


def set_maintenance_launch_pause(
    runs_root: str | Path, *, reason: str | None, suspend_id: str
) -> dict[str, Any]:
    """Enable the maintenance launch pause (idempotent rewrite).

    Raises OSError on persist failure: the suspend handler fails closed rather
    than pausing runs with the launch gate open.
    """

    state = {
        "enabled": True,
        "reason": reason,
        "suspend_id": suspend_id,
        "set_at": time.time(),
    }
    path = maintenance_launch_pause_path(runs_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, ensure_ascii=False, sort_keys=True).encode("utf-8")
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(payload)
    os.replace(tmp, path)
    return state


def clear_maintenance_launch_pause(
    runs_root: str | Path, *, if_suspend_id: str | None = None
) -> None:
    """Clear the maintenance launch pause; safe to call when already clear.

    With ``if_suspend_id`` the flag is removed only while it still names that
    suspend: once a failed suspend's window closes, a NEWER suspend stamps the
    flag with its own id, and the older window's late cleanup (or an operator
    retry resume of its leftover manifest) must never tear the newer flag
    down mid-window.  Callers that need the check-and-unlink to be race-free
    against POST /api/maintenance/suspend (which stamps the flag under the
    server's suspend lock) hold that same lock around this call.
    """

    if if_suspend_id is not None:
        if read_maintenance_launch_pause(runs_root).get("suspend_id") != if_suspend_id:
            return
    maintenance_launch_pause_path(runs_root).unlink(missing_ok=True)


# Stall detector (task 230): when eligible queue entries exist but no launch
# succeeds for this many consecutive cycles, the launcher stops being silent
# about it (the 2026-09-24 cutover-168 incident ran ~4.5h with a refused head
# entry, zero launches, and nothing surfaced it).  LH_HARNESS_LAUNCHER_STALL_CYCLES
# is the only configuration surface and only its NAME is documented here, never
# a deployment value; unset or unparseable falls back to the default.
_ENV_STALL_CYCLES = "LH_HARNESS_LAUNCHER_STALL_CYCLES"
_DEFAULT_STALL_CYCLES = 3


def _stall_threshold_from_env() -> int:
    """Resolve the stall-detector threshold from ``LH_HARNESS_LAUNCHER_STALL_CYCLES``.

    The env var NAME is the only configuration surface (task 230); a blank,
    unset, or unparseable value keeps every deployment on the default.
    """

    raw = (os.environ.get(_ENV_STALL_CYCLES) or "").strip()
    if not raw:
        return _DEFAULT_STALL_CYCLES
    try:
        return max(1, int(raw))
    except ValueError:
        return _DEFAULT_STALL_CYCLES

# Failure causes that must never trigger a requeue.  Matched against the
# launch-failure exception text and the terminal run report's
# abort_reason/failure_reason.  Checked BEFORE the retryable patterns: a
# message that contains both (e.g. a transport error wrapping a validation
# sentence) stays non-retryable because the task itself is broken.
_NON_RETRYABLE_CAUSE_SIGNATURES = (
    # invalid task
    "task must be a string",
    "task is required",
    "task is too large",
    "contains a nul byte",
    # workspace missing / outside the boundary
    "invalid workspace path",
    "workspace must be inside",
    "workspace does not exist",
    # structural create_run rejections
    "agent must be",
    "max_rounds must be",
    "prompt_language must be",
    "model must be",
    "does not accept a reasoning effort",
    "run already exists",
    "cannot create runs",
    "idempotency-key",
    "request is already being created",
    # exhausted / human stop
    "max_retries",
    "exceeded max_retries",
    "max_rounds_exhausted",
    "needs_human_input",
    "user_cancelled",
    "manager_blocked",
    "worker_cancelled",
    # per-task wall-clock limit (fc-H2): the run was stopped on purpose
    "time_limit",
    # pre-spawn agent refusal (easybutt0n-238 B): a role's agent has no
    # worker installed on this node.  A successor entry would hit the exact
    # same refusal on the same node, so the entry stays failed instead of
    # burning attempts on a retry that cannot succeed.
    "launch_refused:",
)

# Failure cause recorded on a launched entry whose run the launcher stopped for
# exceeding its wall-clock limit (task fc-H2).  Never requeued.
TIME_LIMIT_CAUSE = "time_limit"

# Provider quota / spend-limit exhaustion (provider_errors.py's "quota" kind
# reports abort_reason=provider_quota).  Retryable, but only after a backoff:
# see ``_quota_backoff``.  Tried before the generic retryable signatures so a
# 429 that says "insufficient_quota" is labelled as quota, not rate limit.
_QUOTA_CAUSE_SIGNATURES = (
    "provider_quota",
    "insufficient_quota",
    "insufficient quota",
    "quota exceeded",
    "usage limit",
)

# Causes whose retry waits out the provider window instead of launching at
# once (task: provider-quota retry backoff).
_BACKOFF_CAUSES = frozenset({"provider_quota", "provider_rate_limit"})

# Retryable causes, in the order they are tried: provider rate limiting,
# episode timeouts (executor/auditor), stalled-episode detection, and
# transport-class launch failures.
_RETRYABLE_CAUSE_SIGNATURES = (
    "provider_rate_limit",
    "429",
    "rate limit",
    "rate_limit",
    "too many requests",
    "provider_timeout",
    "timed out",
    "timeout",
    "provider_stall",
    "stalled_execution",
    "no_output_stall",
    "stalled episode",
)


def _classify_failure_cause(text: str) -> str | None:
    """Return a canonical retryable cause label for a failure, or None.

    ``None`` means the cause is explicitly non-retryable (invalid task,
    workspace missing, max_retries exhausted, human stop) or unclassifiable;
    the launcher must then let the entry stay failed instead of requeueing.
    """

    lowered = (text or "").lower()
    if not lowered:
        return None
    if any(sig in lowered for sig in _NON_RETRYABLE_CAUSE_SIGNATURES):
        return None
    if any(sig in lowered for sig in _QUOTA_CAUSE_SIGNATURES):
        return "provider_quota"
    for sig in _RETRYABLE_CAUSE_SIGNATURES:
        if sig in lowered:
            return "provider_rate_limit" if "rate" in sig or sig == "429" else (
                "provider_stall" if "stall" in sig or "no_output" in sig else "episode_timeout"
            )
    return None


# Provider reset hints inside a failure text.  Providers and gateways word it
# differently; these are the shapes seen in practice: an HTTP-style
# ``Retry-After: 120`` / ``retry-after-ms: 1500``, OpenAI-style "Please try
# again in 1m30s", an explicit reset timestamp (``resets at
# 2026-10-04T12:00:00Z`` / ``reset_at=1759579200``), and Claude Code's
# ``usage limit reached|1759579200``.
_DURATION_PART = re.compile(
    r"(\d+(?:\.\d+)?)\s*(ms|milliseconds?|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)(?![a-z])",
    re.I,
)
_RETRY_AFTER = re.compile(
    r"retry[-_ ]?after(?P<ms>[-_ ]?ms)?[\"']?\s*[:=]?\s*(?P<value>\d+(?:\.\d+)?)"
    r"\s*(?P<unit>ms|milliseconds?|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)?(?![a-z])",
    re.I,
)
_TRY_AGAIN_IN = re.compile(
    r"try again in\s+(?P<spec>(?:\d+(?:\.\d+)?\s*(?:ms|milliseconds?|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)(?![a-z])[\s,]*(?:and\s+)?)+)",
    re.I,
)
_RESET_ISO = re.compile(
    r"reset(?:s|_at|s_at|s at| at)?[\"']?\s*[:=]?\s*[\"']?"
    r"(?P<ts>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)",
    re.I,
)
_RESET_EPOCH = re.compile(
    r"(?:reset(?:s|_at|s_at|s at| at)?[\"']?\s*[:=]?\s*[\"']?|usage limit reached\s*\|\s*)"
    r"(?P<epoch>\d{10})(?:\.\d+)?\b",
    re.I,
)
# A parsed reset further out than this is treated as garbage, not a wait.
_MAX_RESET_HORIZON_SECONDS = 7 * 24 * 3600


def _duration_seconds(value: float, unit: str | None) -> float:
    unit = (unit or "s").lower()
    if unit.startswith("ms") or unit.startswith("milli"):
        return value / 1000.0
    if unit.startswith("h"):
        return value * 3600.0
    if unit.startswith("m"):
        return value * 60.0
    return value


def _parse_provider_reset(text: str, now: float) -> float | None:
    """Return the latest provider reset time (epoch seconds) named in ``text``.

    ``None`` when the text carries no usable hint.  Times in the past or more
    than a week out are ignored.
    """

    if not text:
        return None
    candidates: list[float] = []
    for match in _RETRY_AFTER.finditer(text):
        value = float(match.group("value"))
        unit = "ms" if match.group("ms") else match.group("unit")
        candidates.append(now + _duration_seconds(value, unit))
    for match in _TRY_AGAIN_IN.finditer(text):
        total = sum(
            _duration_seconds(float(part.group(1)), part.group(2))
            for part in _DURATION_PART.finditer(match.group("spec"))
        )
        if total > 0:
            candidates.append(now + total)
    for match in _RESET_ISO.finditer(text):
        raw = match.group("ts").replace(" ", "T")
        if raw.endswith(("Z", "z")):
            raw = raw[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        candidates.append(parsed.timestamp())
    for match in _RESET_EPOCH.finditer(text):
        candidates.append(float(match.group("epoch")))
    valid = [ts for ts in candidates if now < ts <= now + _MAX_RESET_HORIZON_SECONDS]
    return max(valid) if valid else None


def _format_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _launch_role_keys() -> tuple[str, ...]:
    """The queue's public role set, read from the supervisor's own constant.

    Genuine reuse: ``supervisor.service._ROLE_KEYS`` is the single place that
    names the three public queue roles (``manager``, ``executor``,
    ``auditor``).  The launcher used to spell that tuple out again in three
    places, so a role added there could silently be missing here -- and a
    caller-supplied pin for it would be dropped instead of applied.  Reading
    the constant keeps "which roles exist" one fact.

    The import is at module level, not inside this function: the launcher
    already imports ``supervisor.service`` at module level (for
    ``auditor_read_only_violation``), and the supervisor stack does not import
    the launcher, so there is no import cycle to dodge.  A function-local
    "lazy" import would only defer a name lookup the interpreter caches
    anyway, while making the reader believe the cost is avoided when it is
    not.
    """

    return tuple(_ROLE_KEYS)


def _trio_role_overrides(trio: dict[str, Any]) -> dict[str, dict[str, str]]:
    """``<role>_agent`` / ``<role>_model`` keys of a trio, grouped per role.

    A mixed trio (``zaiq``: manager and auditor on z.ai, executor on the local
    qwen lane) sets ``executor_model = "qwen3.8"`` next to the trio-wide
    ``model``; roles without an override keep the trio-wide values.
    """

    overrides: dict[str, dict[str, str]] = {}
    for role in _launch_role_keys():
        spec: dict[str, str] = {}
        for key in ("agent", "model"):
            value = trio.get(f"{role}_{key}")
            if value and str(value).strip():
                spec[key] = str(value).strip()
        if spec:
            overrides[role] = spec
    return overrides


def _role_configs(
    agent: str,
    model: str | None,
    mcp_profile: str | None = None,
    auditor_mcp_profile: str | None = None,
    role_overrides: dict[str, dict[str, str]] | None = None,
) -> dict[str, dict[str, str]]:
    """Role specs for a queue launch: agent, plus model only when set.

    A None model must be omitted, not stringified: the worker command would
    render ``--<role>-model=None`` and the run dies on its reservation check
    (cutover 168, 2026-09-23). MCP profiles are deliberately NOT put in role
    specs: the worker rebuilds its roles from agent/model/reasoning_effort
    only (cli._public_role_configs_from_args), so a spec carrying
    mcp_profile can never equal its reservation and every run dies at
    start. Runs therefore take the service's per-role default profiles, as
    POST /api/runs launches always have. The profile arguments are accepted
    and ignored until the worker round-trips them.
    """
    del mcp_profile, auditor_mcp_profile
    overrides = role_overrides or {}
    configs: dict[str, dict[str, str]] = {}
    for role in _launch_role_keys():
        role_override = overrides.get(role, {})
        spec: dict[str, str] = {"agent": role_override.get("agent") or agent}
        role_model = role_override.get("model") or model
        if role_model:
            spec["model"] = role_model
        configs[role] = spec
    return configs


def _entry_model_override(entry: QueueEntry) -> str | None:
    """The entry's per-task model override, or None when it carries none.

    LHH-QUEUE-HOTRELOAD (R6/R8): the enqueue and pending-edit surfaces
    persist a validated, trimmed model id on the entry; legacy/old entries
    load ``model`` as None.  The only caller-side work here is the defensive
    shape+blank guard a hand-written or older store file could still carry.
    """

    value = getattr(entry, "model", None)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _launch_role_configs(
    entry: QueueEntry,
    agent: str,
    model: str | None,
    mcp_profile: str | None,
    auditor_mcp_profile: str | None = None,
    role_overrides: dict[str, dict[str, str]] | None = None,
) -> dict[str, dict[str, str]]:
    """Role specs for THIS launch, resolving a dict-form ``entry.roles`` pin set.

    LHH-QUEUE-HOTRELOAD R8: a dict-form ``roles`` on the entry (stored by the
    R6 enqueue / R7 pending-edit surfaces as the caller's pins, deliberately
    UNRESOLVED so trio/default edits keep flowing into every unpinned field
    until launch) is applied on top of the legacy trio specs HERE, at launch:
    the base specs come from this pass's hot-reloaded trio exactly as before,
    and each pinned role then carries just its pins so inheritance still
    resolves inside ``create_run``'s existing ``_normalise_role_configs``
    call (unpinned agent/model fall to this launch's agent/model and the
    per-agent defaults, exactly like ``POST /api/runs`` pins inherit the
    request's agent/model).  The fully resolved per-role configs are what
    ``create_run`` writes into the reservation ``control/owner.json`` -- the
    run record -- which nothing rewrites after launch, so the launch is also
    the lock: a running run keeps exactly the model/roles it started with.
    ``mcp_profile`` pins are dropped for the same reason ``_role_configs``
    never emits the trio's profile: the worker rebuilds its roles from
    agent/model/reasoning_effort only
    (``cli._public_role_configs_from_args``), so a spec carrying mcp_profile
    can never equal its reservation and the run would die at start.  The
    auditor read-only rule on the pins was already enforced at enqueue/edit
    through the same normalizer, and queue runs take the service's per-role
    default profiles exactly like the legacy trio path.
    """

    configs = _role_configs(agent, model, mcp_profile, auditor_mcp_profile, role_overrides=role_overrides)
    pins = getattr(entry, "roles", None)
    if not isinstance(pins, dict) or not pins:
        return configs
    for role, raw in pins.items():
        # ``configs`` keys are exactly the three role keys; anything else
        # (rejected at enqueue/edit, but a hand-written store file could
        # still carry it) is ignored rather than crashing the pass.
        if role not in configs or not isinstance(raw, dict):
            continue
        spec: dict[str, str] = {}
        for key in ("agent", "model", "reasoning_effort"):
            item = raw.get(key)
            if isinstance(item, str) and item.strip():
                spec[key] = item.strip()
        if spec:
            # Pins OVERLAY the resolved spec (trio-wide + per-role trio
            # overrides) instead of replacing it: a model-only pin must keep
            # the trio's per-role agent (zaiq mixed trios), and an explicit
            # pin still wins key-by-key.
            merged = dict(configs[role])
            merged.update(spec)
            configs[role] = merged
    return configs


def _now() -> float:
    return time.time()


def _normalize_workspace(value: str) -> str:
    """Return a stable absolute form for workspace-path comparison."""

    return os.path.normcase(os.path.normpath(os.path.abspath(str(value or ""))))


def _owner_pid_for_log(owner: dict[str, Any]) -> Any:
    """Return the service pid a run's owner record names, for logging."""

    for key in ("supervisor_pid", "service_pid"):
        value = owner.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            continue
        if value > 0:
            return value
    return None


def _read_report_json(path: Path) -> dict[str, Any]:
    """Load a report.json if it exists and is valid JSON."""

    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


# Occupancy probes (task 173, scope 4 / migration doc workspace-collision
# finding, 2026-09-14): an active run is not the only reason a workspace is
# unsafe to launch into.  A dirty tree means another task's uncommitted work
# sits in it, and a local branch carrying commits that never reached
# origin/main means another task's committed work does.  Both are OCCUPIED.
_GIT_OCCUPANCY_TIMEOUT = 30


def _git_occupancy(repo: Path, *args: str) -> str | None:
    """Run one read-only git probe in ``repo``; None on any failure."""

    try:
        # The workspace's .git/config belongs to the run: neutralise
        # fsmonitor/hooks and pass no secrets (task A3d review H-B).
        proc = subprocess.run(
            git_argv("-C", str(repo), *args),
            capture_output=True,
            text=True,
            timeout=_GIT_OCCUPANCY_TIMEOUT,
            env=child_env(),
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _dirty_workspace_occupied(workspace: str) -> bool:
    """True when ``git status --porcelain`` in the workspace is non-empty.

    Any failure (not a repo, git unavailable, timeout) reads as clean — the
    active-run rule and the workspace guard still protect the launch; this
    probe only ever adds a skip, never manufactures one out of an error.
    """

    repo = Path(workspace)
    if not repo.is_dir():
        return False
    status = _git_occupancy(repo, "status", "--porcelain")
    return bool(status)


def _unpushed_branch_occupied(workspace: str) -> bool:
    """True when the checked-out branch has no upstream AND carries commits
    not on origin's default branch (origin/main in the task's wording).

    The 2026-09-14 collisions were all "a run started on top of another task's
    unpushed branch work".  A branch with an upstream is not occupied by this
    rule even when it is ahead of that upstream — the open-PR probe and the
    ahead-of-upstream relocation in ``prepare_workspace_base`` cover those at
    launch time.  Anything unreadable reads as clean: this probe only ever
    adds a skip, never manufactures one out of an error.
    """

    repo = Path(workspace)
    if not repo.is_dir():
        return False
    if _git_occupancy(repo, "rev-parse", "--is-inside-work-tree") != "true":
        return False
    branch = _git_occupancy(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if not branch or branch == "HEAD":
        # Detached HEAD: no branch work to protect beyond the dirty-tree rule.
        return False
    upstream = _git_occupancy(repo, "rev-parse", "--abbrev-ref", f"{branch}@{{upstream}}")
    if upstream:
        return False
    origin_main = _git_occupancy(
        repo, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/main"
    )
    if not origin_main:
        # No origin/main ref: commits-not-on-origin/main is undecidable here
        # (no remote, or an unusual remote layout); the launch-time guard still
        # runs, so this stays fail-open rather than blocking every workspace.
        return False
    count = _git_occupancy(repo, "rev-list", "--count", f"refs/remotes/origin/main..{branch}")
    return bool(count and count != "0")


def _open_settings_store() -> SettingsStore | None:
    """Open the embedded settings store from its bootstrap environment.

    ``None`` when the store is not configured (no ``LH_HARNESS_SETTINGS_KEY``)
    or cannot be opened: a deployment without the settings DB keeps the pure
    config.toml behaviour, and the launcher must never fail on the store.
    """

    # ``lh-harness web`` opens the store in apply_startup_settings() and then
    # REMOVES the key from the environment so no child inherits it.  Reading
    # the environment here therefore found nothing in the real service and the
    # launcher silently stayed file-only (CT110, 2026-10-12: queue tables
    # empty after a restart, hot reload inert).  Use the already-open store.
    try:
        active = active_runtime().store
    except Exception:  # noqa: BLE001
        active = None
    if active is not None:
        return active
    try:
        return open_from_environment()
    except Exception as exc:  # noqa: BLE001 - a broken store must not stop the launcher
        logger.warning("settings store unavailable (%s); queue config stays file-only", exc)
        return None


class Launcher:
    """Poll the queue and launch eligible entries through the supervisor."""

    def __init__(
        self,
        supervisor: Any,
        queue_store: QueueStore,
        *,
        poll_seconds: float = 15.0,
        queue_config: dict[str, Any] | None = None,
        probe_open_pr: "Callable[[Path, str], str | None] | None" = probe_open_pr_gh,
        min_emit_severity: str = "same_repo",
    ) -> None:
        self.supervisor = supervisor
        self.queue_store = queue_store
        self._config = queue_config or self._load_project_queue_config()
        # Pristine bootstrap config (queue_config argument or config.toml).
        # ``_refresh_queue_config`` rebuilds ``self._config`` from THIS at the
        # start of every pass, so a settings-DB row that is later deleted falls
        # back to the file value rather than a stale per-pass snapshot.
        self._base_config = self._config
        self._settings_store = _open_settings_store()
        if self._settings_store is not None:
            # One-time seed (LHH-QUEUE-HOTRELOAD): empty queue_trio /
            # queue_capacity tables are populated from config.toml once; the
            # file is read-only bootstrap here and operator-edited rows are
            # never overwritten by a later start.
            try:
                seed_report = self._settings_store.seed_queue_from_config(PROJECT_CONFIG_PATH)
                logger.info(
                    "queue settings store %s: seed report %s (None = table already had rows)",
                    getattr(self._settings_store, "path", "?"),
                    seed_report,
                )
            except Exception as exc:  # noqa: BLE001 - a seed failure must never stop the launcher
                logger.warning("queue seeding failed; continuing with bootstrap config: %s", exc)
        else:
            logger.info("queue settings store not configured; trios and capacity stay config.toml-only")
        # Observe (shadow) mode — task 173 / migration §5 Step 2: when true the
        # launcher computes the full launch decision but starts NOTHING; it
        # appends one shadow record per decision to
        # runs_root/queue/shadow.jsonl and leaves every entry pending. The PC
        # launcher stays the sole authoritative launcher while this is on.
        self._observe = bool(self._config.get("observe", False))
        self._poll_seconds = float(
            self._config.get("capacity", {}).get("poll_seconds", poll_seconds)
        )
        self._task: asyncio.Task | None = None
        self._stopping = False
        # Workspace branch guard hook: returns a description of an OPEN PR on
        # the given branch, or None.  DEFAULT-ON: production launches probe
        # origin for a colliding OPEN PR with no flag or config (deliverable 3
        # must hold in the default configuration).  Pass ``probe_open_pr=None``
        # only to disable the probe explicitly (tests and offline runs).
        self.probe_open_pr = probe_open_pr
        # One launcher instance must never launch two runs into the same
        # workspace across concurrent ticks.  This lock serializes the critical
        # section from eligibility check through store mark_launched.
        self._launch_lock = threading.Lock()
        self._contentions: dict[str, ContentionGroup] = {}
        self._min_emit_severity = min_emit_severity
        # Cross-process lease (task 173, scope 5 / migration §4.2): the file
        # store's floor for the single-orchestrator guarantee.  Taken/refreshed
        # at the start of every pass; a second launcher process on the same
        # runs_root sees the live lease held elsewhere, logs, and idles for the
        # pass.  ``None`` once we hold it, re-acquired each pass.
        self._lease: dict[str, Any] | None = None
        self._lease_logged = False
        self._lease_unavailable_logged = False
        # Stall detector (task 230): counts consecutive cycles that had at
        # least one eligible pending entry but launched nothing.  It resets
        # whenever a launch succeeds.  ``_stall_fired`` is the flag surfaced
        # through /api/meta so the stall is visible outside the event stream.
        self._stall_threshold = _stall_threshold_from_env()
        self._stall_cycles = 0
        self._stall_fired = False
        # Restart-interrupted run recovery (task easybutt0n-17).  The service
        # epoch records "this service instance started at <t> as pid <p>".
        # A run whose worker was launched by an EARLIER service instance was
        # live across a restart, so its "worker disappeared" death is a
        # restart interruption rather than a spontaneous crash -- and it gets
        # one fenced second chance (a single ``-r1`` successor) instead of a
        # silent terminal failure.  See ``restart_recovery``.
        self._service_epoch: ServiceEpoch | None = self._begin_service_epoch()

    def _restart_probe_pr(self) -> "Callable[[Path, str], str | None] | None":
        """The open-PR probe the RESTART RECOVERY path uses.

        The launch guard's default probe (``workspace_guard.probe_open_pr_gh``)
        returns ``None`` both for "no open PR" and for "gh could not answer".
        That collapse is fine for a launch guard, which must fail open, but
        it is wrong for effect detection: an undetectable PR would be read
        as an absent one and the successor would cut a fresh base, silently
        dropping the interrupted run's published work (review finding 2).

        So the recovery path gets the strict probe, which reports "unknown"
        separately and leaves the effects undecided (-> ``needs_review``, no
        successor).  An explicitly injected seam is the caller's own probe
        and is honoured as-is; ``None`` keeps the probe disabled.
        """

        if self.probe_open_pr is None:
            return None
        if self.probe_open_pr is probe_open_pr_gh:
            return probe_open_pr_gh_strict
        return self.probe_open_pr

    def _begin_service_epoch(self) -> ServiceEpoch | None:
        """Record this service instance's epoch; ``None`` when unavailable.

        A service that cannot persist its epoch still starts and runs
        normally; it simply cannot recognise a restart-interrupted death
        afterwards.  A failure here must never abort the launcher.
        """

        runs_root = getattr(self.supervisor, "runs_root", None)
        if runs_root is None:
            return None
        try:
            epoch = begin_service_epoch(runs_root)
        except OSError:
            logger.warning("could not persist the service epoch; restart recovery is off")
            return None
        logger.info(
            "service epoch started: pid=%s started_at=%.0f previous_pid=%s",
            epoch.pid,
            epoch.started_at,
            epoch.previous_pid,
        )
        return epoch

    @staticmethod
    def _load_project_queue_config() -> dict[str, Any]:
        try:
            project = load_run_defaults(PROJECT_CONFIG_PATH)
            if isinstance(project.get("queue"), dict):
                return queue_config_from_config(project)
        except Exception:
            pass
        return default_queue_config()

    @staticmethod
    def _in_capacity_peak_window(now: float | None = None) -> bool:
        """Mon-Fri 06:00-10:00 UTC — z.ai peak billing hours (2026-10-11).

        Peak is when credit multipliers are full AND the provider's dynamic
        concurrency is tightest, so lanes carry an optional lower ``*_max_peak``
        cap alongside the all-day ``*_max``.
        """
        import datetime as _dt

        moment = _dt.datetime.fromtimestamp(now if now is not None else time.time(), _dt.timezone.utc)
        if moment.weekday() >= 5:  # Sat/Sun are fully off-peak
            return False
        return 6 <= moment.hour < 10

    @classmethod
    def _effective_cap(cls, base: int, peak: int | None, now: float | None = None) -> int:
        if peak is None:
            return base
        return max(0, min(base, peak)) if cls._in_capacity_peak_window(now) else base

    def _refresh_queue_config(self) -> None:
        """Overlay settings-DB queue trios/capacity onto the bootstrap config.

        Runs at the START of every scheduling pass (LHH-QUEUE-HOTRELOAD) so a
        trio or capacity change an admin writes to the settings DB takes effect
        on the very next pass — no caching, no TTL, no restart. The merge
        always starts from the pristine ``self._base_config``; a DB row that is
        later deleted therefore falls back to the config.toml-derived value
        instead of a stale per-pass snapshot (bootstrap/fallback semantics).
        A row with ``enabled = false`` REMOVES that trio from scheduling: once
        the database holds a row for a name it is authoritative. Only trios and
        per-trio ``<name>_max`` capacity keys are overlaid; everything else
        (observe, poll_seconds, key-health, occupancy flags, time limits, and
        the node-wide ``node_max_runs`` ceiling) stays config-file-owned. A run
        keeps the trio resolved at its launch; this merge never reaches into a
        running run. A store read failure is logged and the pass keeps the
        bootstrap config.
        """

        if self._settings_store is None:
            return
        try:
            trio_rows = self._settings_store.queue_trios()
            capacity_rows = self._settings_store.queue_capacity_rows()
        except Exception as exc:  # noqa: BLE001 - a broken store must not stop the launcher
            logger.warning("settings queue read failed; keeping bootstrap config: %s", exc)
            return
        merged = dict(self._base_config)
        trios = {
            name: dict(spec)
            for name, spec in (merged.get("trios") or {}).items()
            if isinstance(spec, dict)
        }
        for row in trio_rows:
            name = row.get("name") if isinstance(row, dict) else None
            if not isinstance(name, str) or not name.strip():
                continue
            name = name.strip()
            if not row.get("enabled", True):
                trios.pop(name, None)
                continue
            agent = str(row.get("agent") or "").strip()
            if not agent:
                continue
            base_spec = trios.get(name) or {}
            trios[name] = {
                "agent": agent,
                "model": str(row.get("model") or "").strip() or None,
                "mcp_profile": str(row.get("mcp_profile") or "").strip() or None,
                # queue_trio has no auditor column; keep the file binding.
                "auditor_mcp_profile": base_spec.get("auditor_mcp_profile"),
            }
            # Per-role overrides (zai: flash manager/auditor; zaiq: local qwen
            # executor).  A row that carries its own set is authoritative; a
            # row written before the column existed keeps the file's keys, so
            # a mixed trio can never silently collapse to one model.
            role_source = row if row.get("role_models_set") else base_spec
            trios[name].update(trio_role_overrides(role_source))
        merged["trios"] = trios
        capacity = dict(merged.get("capacity") or {})
        for trio_name, row in capacity_rows.items():
            if not isinstance(trio_name, str) or not trio_name.strip() or not isinstance(row, dict):
                continue
            try:
                base = max(0, int(row.get("max", 0)))
                raw_peak = row.get("max_peak")
                peak = None if raw_peak is None else max(0, int(raw_peak))
            except (TypeError, ValueError):
                continue
            capacity[f"{trio_name.strip()}_max"] = self._effective_cap(base, peak)
        merged["capacity"] = capacity
        self._config = merged

    @staticmethod
    def _project_role_mcp_profile(role: str) -> str | None:
        """Return ``[run.roles.<role>] mcp_profile`` from the project config.

        The same cwd-relative path ``_load_project_queue_config`` already
        resolves; unreadable/missing config reads as unset.  Task 234: the
        pre-burn auditor check honours this binding so a deployment can fix
        the auditor's profile in config without touching the trio profiles.
        """

        try:
            project = load_run_defaults(PROJECT_CONFIG_PATH)
        except Exception:
            return None
        value = project.get(f"{role}_mcp_profile")
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    @property
    def stall_fired(self) -> bool:
        """True once the stall detector has fired (task 230, /api/meta flag)."""

        return self._stall_fired

    @property
    def stall_cycles(self) -> int:
        """Consecutive eligible-but-zero-launch cycles counted so far."""

        return self._stall_cycles

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stopping = False
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stopping = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            finally:
                self._task = None

    async def _loop(self) -> None:
        while not self._stopping:
            await self.tick()
            await asyncio.sleep(self._poll_seconds)

    async def tick(self) -> None:
        """Run one poll/launch pass, moving blocking work off the event loop."""

        await asyncio.to_thread(self._tick_sync)

    def _tick_sync(self) -> None:
        try:
            with self._launch_lock:
                if not self._acquire_lease():
                    return
                self._run_pass()
        except Exception as exc:
            self._emit_service_event("queue.error", {"error": str(exc)[:200]})

    # ------------------------------------------------------------------
    # Cross-process lease — task 173, scope 5 / migration doc §4.2.
    #
    # Taken at the top of every pass, before any queue read: the holder
    # refreshes it, everyone else logs once and idles.  Liveness: the lease
    # record itself (and the heartbeat's ``launcher_tick_at`` /
    # ``lease_holder``) is what the fleet window reads to see the launcher
    # working.
    # ------------------------------------------------------------------

    def _lease_interval(self) -> float:
        return float(
            self._config.get("capacity", {}).get("poll_seconds", self._poll_seconds)
        )

    def _acquire_lease(self) -> bool:
        """Take/refresh the lease; False (log + idle) when another holder has it."""

        runs_root = getattr(self.queue_store, "runs_root", None)
        if runs_root is None:
            # No file root (the PG backend, task 134's row lock): the file
            # lease has nothing to attach to; the pass proceeds unchanged.
            return True
        try:
            record = acquire_lease(runs_root, interval_seconds=self._lease_interval())
        except OSError as exc:
            # The lease MECHANISM is unavailable (e.g. the secure control-bus
            # write needs O_NOFOLLOW/O_DIRECTORY, which no Windows host has).
            # That is not "someone else holds it": failing closed here would
            # abort every pass, so the launcher would silently stop launching
            # anything.  Fail open onto the pre-lease behaviour instead — one
            # warning, then run the pass without a lease.
            if not self._lease_unavailable_logged:
                logger.warning(
                    "launcher lease unavailable on this platform (%s); "
                    "running passes without the cross-process lease",
                    exc,
                )
                self._lease_unavailable_logged = True
            self._lease = None
            return True
        if record is None:
            holder = read_lease(runs_root)
            if not self._lease_logged:
                logger.warning(
                    "launcher lease held elsewhere (pid=%s host=%s); idling this pass",
                    (holder or {}).get("pid"),
                    (holder or {}).get("host"),
                )
                self._lease_logged = True
            self._lease = None
            return False
        self._lease = record
        self._lease_logged = False
        return True

    def _run_pass(self) -> None:
        # Hot-reload (LHH-QUEUE-HOTRELOAD): re-resolve trios/capacity from the
        # settings DB for THIS pass so admin changes apply with no restart.
        self._refresh_queue_config()
        entries = self.queue_store.list()
        active = self._active_runs()
        self._update_launched_entries(active)
        # Contention visibility is warn-only.  A git failure must never abort
        # the launch pass, so the bare except is deliberate.
        try:
            self._check_contention(active)
        except Exception as exc:
            self._emit_service_event("queue.error", {"error": f"contention check failed: {exc}"[:200]})
        capacities = self._remaining_capacity(active)
        # NODE-level ceiling: the per-trio caps above each bound one lane, and
        # their SUM can exceed the maximum this node advertises to the fleet
        # (ct110, 2026-10-22: 11 active against maxConcurrentRuns 5).  Both
        # checks run on the same ``active`` set; the tighter one refuses.
        node_active = len(active)
        launched = False
        # Stall detector (task 230): an entry is ELIGIBLE this cycle when it is
        # pending and the eligibility gate (capacity, workspace occupancy,
        # active-run collision) does not refuse it — i.e. an entry the pass
        # actually attempted to launch (or would have in shadow mode).  A cycle
        # with eligible entries but zero successful launches is the stall
        # symptom; a cycle with no eligible entry at all is simply idle and
        # must not count toward it.
        eligible_seen = False
        for entry in entries:
            if entry.status != "pending":
                continue
            if launched:
                # Once one entry has LAUNCHED this pass, any later pending
                # entry in the same trio must be skipped with an up-to-date
                # capacity reason.
                skip_reason = (
                    self._waiting_skip_reason(entry)
                    or self._capacity_reason(entry, capacities)
                    or self._node_capacity_reason(node_active)
                )
                if skip_reason is None:
                    skip_reason = "launch batch already consumed capacity"
                if self._observe:
                    self._shadow_skip(entry, skip_reason)
                    continue
                self._skip(entry, skip_reason)
                continue
            skip_reason = self._check_eligibility(entry, active, capacities, node_active)
            if skip_reason is None:
                eligible_seen = True
                if self._observe:
                    # Observe (shadow) mode, task 173 / migration §5 Step 2:
                    # the full decision (eligibility, capacity, key health and
                    # now the trio resolve) is computed, then — immediately
                    # before the launch point, never inside the eligibility
                    # gate — the pass short-circuits and records what WOULD
                    # have happened.  The entry stays pending; create_run is
                    # never called.  The batch bookkeeping still runs so later
                    # entries see exactly the skip reasons a real launch would
                    # have produced.
                    self._shadow_launch_decision(entry)
                    launched = True
                    capacities[entry.trio] = capacities.get(entry.trio, 0) - 1
                    node_active += 1
                    continue
                if self._launch(entry):
                    launched = True
                    capacities[entry.trio] = capacities.get(entry.trio, 0) - 1
                    node_active += 1
            elif self._observe:
                self._shadow_skip(entry, skip_reason)
            else:
                self._skip(entry, skip_reason)
        # Stall evaluation runs at the END of the pass, after the launch
        # outcome is known, so a successful launch always resets the counter
        # in the same pass and a refused head entry (task 230's fix 1: it no
        # longer consumes capacity) still counts as an eligible-but-unlaunched
        # cycle only when NOTHING in the pass launched.
        self._update_stall_detector(eligible_seen, launched)
        # easybutt0n-17: terminal-run clone-workspace retention.  A no-op
        # unless LH_HARNESS_DISK_WORKSPACE_RETENTION_ENABLED is set; runs
        # after the launch loop so a removal can never race this pass's own
        # launch.  The method fails open on its own.
        self._sweep_terminal_workspaces()

    def _update_stall_detector(self, eligible_seen: bool, launched: bool) -> None:
        """Task 230 stall detector: N consecutive stalled cycles go loud.

        A cycle counts toward the stall when at least one pending entry was
        eligible (the pass attempted — or, in shadow mode, decided — a launch
        for it) yet nothing launched.  A cycle with no eligible entry is idle,
        not stalled, and leaves the counter alone.  Any successful launch
        resets the counter and clears the fired flag.

        On reaching the threshold (``LH_HARNESS_LAUNCHER_STALL_CYCLES``, env
        var NAME only) three signals fire, mirroring the fleet-reporter's
        fail-open style: a loud ``launcher.stalled`` service event in the
        queue's event stream, a WARNING-level Seq log line through the
        standard logging facility (shipped by ``seq_logging`` when it is
        installed), and the ``launcher_stalled`` flag surfaced through
        /api/meta.  The event is emitted once per stall episode; the flag
        stays up until the next successful launch clears it.
        """

        if launched:
            self._stall_cycles = 0
            self._stall_fired = False
            return
        if not eligible_seen:
            return
        self._stall_cycles += 1
        if self._stall_cycles < self._stall_threshold:
            return
        if not self._stall_fired:
            self._stall_fired = True
            self._emit_stall_signals()

    def _emit_stall_signals(self) -> None:
        """Emit the three stall signals: event, Seq log line, meta flag."""

        payload = {
            "stall_cycles": self._stall_cycles,
            "threshold": self._stall_threshold,
            "message": (
                "launcher stalled: {cycles} consecutive cycles had eligible "
                "queue entries but zero launches".format(
                    cycles=self._stall_cycles
                )
            ),
        }
        # Signal 1 — loud service event, same stream as queue.skipped.
        self._emit_service_event("launcher.stalled", payload)
        # Signal 2 — Seq log line.  The standard logging facility is what
        # seq_logging ships to Seq (fail-open: without SEQ_URL the line only
        # reaches local logs, exactly like every other logger warning here).
        logger.warning(
            "%s (threshold=%s); inspect queue skip reasons and the "
            "workspace-base guard",
            payload["message"],
            payload["threshold"],
        )
        # Signal 3 — the launcher_stalled flag read by /api/meta; no code
        # needed here beyond the state flip above (stall_fired property).

    def _entry_is_launched(self, queue_id: str) -> bool:
        """Return True if the entry was promoted to launched by _launch."""

        entry = self.queue_store.get(queue_id)
        return entry is not None and entry.status == "launched"

    def _update_launched_entries(
        self, active: dict[str, dict[str, Any]]
    ) -> None:
        """Promote launched entries to done/failed once their run is terminal."""

        for entry in self.queue_store.list():
            if entry.status != "launched" or not entry.run_id:
                continue
            run_id = entry.run_id
            if run_id in active:
                self._enforce_time_limit(entry)
                continue
            status = self.supervisor.status(run_id)
            lifecycle = canonical_lifecycle_status(status.get("status"))
            if lifecycle in ACTIVE_STATUSES:
                continue
            # Maintenance (fc-H4a): a suspend parks the run in the manifest
            # for /api/maintenance/resume.  Leave its entry launched — marking
            # it failed here would destroy the resume bookkeeping the deploy
            # relies on.  Once the run is active again the checks above resume
            # normal handling.
            if run_id in self._maintenance_run_ids():
                continue
            run_status = status.get("status") or "unknown"
            # The supervisor exposes owner/status but not the manager report.
            # Read the durable audit result directly from the run directory.
            report = self._read_run_report(run_id)
            # A cancelled worker can still carry a successful manager audit.
            # Treat the queue entry as done when the run report is satisfied,
            # even if the operator stopped the process.
            completion_satisfied = report.get("completion_satisfied") is True
            if run_status == "completed" or completion_satisfied:
                reason = "run completed"
                if run_status != "completed":
                    reason = f"run {run_status} with completion satisfied"
                updated = self.queue_store.mark_done(
                    entry.queue_id, reason=reason
                )
                self._emit_run_event(
                    run_id,
                    "queue.done",
                    {
                        "queue_id": entry.queue_id,
                        "run_id": run_id,
                        "trio": entry.trio,
                        "workspace": entry.workspace,
                    },
                )
            else:
                cause = self._reconcile_failure_cause(run_id, f"run {run_status}")
                if entry.failure_cause == TIME_LIMIT_CAUSE:
                    # Stopped by _enforce_time_limit: the cause is the limit,
                    # whatever the report says about the interrupted round.
                    cause = f"{TIME_LIMIT_CAUSE} | {cause}"
                # Restart-interrupted run recovery (task easybutt0n-17).  A
                # worker that vanished because the SERVICE stopped (its
                # owner proves it belonged to an EARLIER service instance,
                # so it was live at this instance's start-up) is not an
                # ordinary crash: it gets ONE fenced second chance -- a
                # single ``-r1`` successor -- instead of a silent terminal
                # failure.  A shutdown signal alone is not enough: a single
                # worker killed out of band dies on the same signal while
                # the service keeps running, and stays an ordinary failure.
                # The classification is read from the same supervisor status
                # the "worker disappeared" reason was written to, and the
                # retry itself is the ordinary ``requeue`` path with
                # ``retry_of`` set, so this extends the existing retry
                # machinery instead of adding a parallel one.
                interrupted = self._classify_interrupted_by_restart(run_id, status)
                if interrupted is not None:
                    cause = interrupted
                updated = self.queue_store.mark_failed(
                    entry.queue_id, reason=cause[:_MAX_REASON_LEN]
                )
                if interrupted is not None and updated is not None:
                    # Record the interruption as the entry's own failure cause
                    # so the classification is durable on the queue row (and
                    # so the reconcile can recognise a restart retry that is
                    # itself interrupted).
                    updated.failure_cause = interrupted
                    updated = self.queue_store.update(updated)
                self._emit_run_event(
                    run_id,
                    "queue.failed",
                    {
                        "queue_id": entry.queue_id,
                        "run_id": run_id,
                        "trio": entry.trio,
                        "workspace": entry.workspace,
                        "run_status": run_status,
                        "interrupted_by_restart": interrupted is not None,
                    },
                )
                if interrupted is not None:
                    # The interrupted run's workspace is cleaned (stashed, and
                    # the stash kept) BEFORE the successor is created, and the
                    # successor is created exactly once.
                    self._recover_interrupted_run(entry, updated, status)
                # Retry only genuinely retryable backend faults; human stops,
                # max_rounds and invalid tasks stay failed with no successor.
                elif updated is not None and self._is_retryable_cause(cause):
                    self._handle_retry(updated, cause)
            if updated is not None:
                updated.last_checked_at = _now()
                self.queue_store.update(updated)

    # ------------------------------------------------------------------
    # Restart-interrupted run recovery (task easybutt0n-17).
    #
    # A worker that vanished because the SERVICE stopped (not because it
    # crashed on its own) used to end in a silent terminal failure: the queue
    # entry went to ``failed`` with no successor, and the interrupted run's
    # untracked leftovers made the next pending entry on that workspace skip
    # as a "dirty tree".  Here the death is classified as
    # ``interrupted_by_restart`` and the entry gets ONE fenced second chance:
    # a single ``-r1`` successor whose workspace is stashed (and the stash
    # kept) before the successor can launch.
    #
    # The successor is an ordinary queue entry created through the ordinary
    # ``requeue`` path, so it carries ``retry_of`` and is launched by the
    # ordinary launch pass.  There is no parallel retry mechanism here.
    # ------------------------------------------------------------------

    def _classify_interrupted_by_restart(
        self,
        run_id: str,
        status: dict[str, Any],
    ) -> str | None:
        """Return the ``interrupted_by_restart`` cause, or ``None``.

        ``None`` means the death is an ordinary one (a crash, a memory kill,
        a human stop) and keeps its current behaviour.  The classification
        needs the run's owner record: a run whose owner names an EARLIER
        service instance's pid was live across this service's start-up, which
        is what proves the service stopped.  A shutdown signal on its own is
        NOT enough -- a worker killed out of band dies on the same signal
        while the service keeps running.
        """

        epoch = self._service_epoch
        if epoch is None:
            return None
        owner: dict[str, Any] = {}
        try:
            owner = self.supervisor.owner(run_id) or {}
        except Exception:  # noqa: BLE001 - a missing owner must not break the pass
            owner = {}
        failure_reason = status.get("failure_reason")
        if classify_worker_death(
            failure_reason=failure_reason,
            status=status,
            owner=owner,
            epoch=epoch,
        ) != INTERRUPTED_BY_RESTART:
            return None
        # The classification is driven by the EPOCH (the worker belonged to an
        # earlier service instance); a shutdown signal only corroborates it.
        # Both are logged so the evidence behind a restart successor is
        # readable.
        logger.info(
            "restart interruption for run %s: owner pid %s is not this epoch's "
            "pid %s (shutdown signal: %s)",
            run_id,
            _owner_pid_for_log(owner),
            epoch.pid,
            death_took_a_shutdown_signal(status, owner),
        )
        return INTERRUPTED_BY_RESTART

    def _recover_interrupted_run(
        self,
        entry: QueueEntry,
        failed_entry: QueueEntry | None,
        status: dict[str, Any],
    ) -> QueueEntry | None:
        """Create the one ``-r1`` successor for a restart-interrupted entry.

        The reconcile is idempotent: it looks the successor up by
        ``retry_of`` first, so a second pass (or a racing launcher) creates
        nothing.  The interrupted run's workspace is stashed BEFORE the
        successor exists, and the stash is kept (never ``git clean``, never
        ``git reset --hard``).
        """

        if failed_entry is None:
            return None
        runs_root = getattr(self.supervisor, "runs_root", None)
        if runs_root is None:
            return None
        owner: dict[str, Any] = {}
        try:
            owner = self.supervisor.owner(str(entry.run_id or "")) or {}
        except Exception:  # noqa: BLE001 - a missing owner must not break the pass
            owner = {}
        try:
            successor = reconcile_interrupted_run(
                self.queue_store,
                failed_entry,
                runs_root=runs_root,
                epoch=self._service_epoch,
                status=status,
                owner=owner,
                # The recovery path's OWN open-PR probe (review finding 2):
                # it distinguishes "gh could not answer" from "there is no
                # open PR", so an undetectable PR leaves the effects
                # undecided instead of being read as absent.  The launch
                # guard's default probe stays fail-open and is NOT reused
                # here -- the two paths need opposite semantics.  An
                # explicitly injected seam is honoured as-is (it is the
                # caller's own probe), and ``probe_open_pr=None`` still
                # disables the probe entirely.
                probe_pr=self._restart_probe_pr(),
            )
        except ValueError as exc:
            # The requeue cap refused the successor: log it, never raise it
            # into the launcher tick (the same discipline as ``_handle_retry``).
            self._emit_service_event(
                "queue.requeue_error",
                {"queue_id": failed_entry.queue_id, "error": str(exc)[:200]},
            )
            return None
        if successor is None:
            return None
        self._emit_service_event(
            "queue.requeued",
            {
                "original": failed_entry.queue_id,
                "successor": successor.queue_id,
                "cause": INTERRUPTED_BY_RESTART,
                "attempt": successor.attempt,
                "run_id": str(entry.run_id or ""),
                "name": successor.name,
            },
        )
        return successor

    def _interrupted_worker_alive_reason(self, entry: QueueEntry) -> str | None:
        """Return a skip reason while the interrupted run's worker lives.

        Only a restart successor is gated: it names the interrupted run in
        ``interrupted_run``, and that run's worker is checked for liveness.
        Every other entry is untouched, so the ordinary launch path is
        unchanged.

        The check is by RUN ID (the worker's command line carries
        ``--run-id=<id>``), not by pid: a recycled pid must not be mistaken
        for the interrupted run's worker, and a re-parented worker must not
        be missed.
        """

        interrupted_run = str(getattr(entry, "interrupted_run", "") or "")
        if not interrupted_run:
            return None
        if workspace_worker_is_alive(entry.workspace, interrupted_run):
            return (
                f"interrupted run {interrupted_run} still has a live worker; "
                "waiting before the restart successor launches"
            )
        return None

    def _time_limit_minutes(self, entry: QueueEntry) -> int | None:
        """The entry's own limit, else ``[queue] default_time_limit_minutes``."""

        value = getattr(entry, "time_limit_minutes", None)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
        default = self._config.get("default_time_limit_minutes")
        if isinstance(default, int) and not isinstance(default, bool) and default > 0:
            return default
        return None

    def _enforce_time_limit(self, entry: QueueEntry, now: float | None = None) -> bool:
        """Stop an active run that has outlived its wall-clock limit (fc-H2).

        Elapsed time is wall clock since ``launched_at``.  Once the limit is
        passed the launcher stops the run, emits ``run.time_limit_exceeded``
        and records ``failure_cause = "time_limit"`` on the still-launched
        entry; the normal terminal pass then marks it failed with that cause,
        which is never requeued.  Returns True when it stopped the run.
        """

        if entry.failure_cause == TIME_LIMIT_CAUSE:
            return False  # already stopped; waiting for the run to go terminal
        limit = self._time_limit_minutes(entry)
        launched_at = entry.launched_at
        if limit is None or not isinstance(launched_at, (int, float)) or not launched_at:
            return False
        current = _now() if now is None else now
        elapsed = current - float(launched_at)
        if elapsed <= limit * 60:
            return False
        run_id = str(entry.run_id)
        stop_error: str | None = None
        try:
            self.supervisor.stop(run_id)
        except Exception as exc:  # the run may have exited between checks
            stop_error = str(exc)[:200]
        elapsed_minutes = round(elapsed / 60.0, 1)
        payload: dict[str, Any] = {
            "queue_id": entry.queue_id,
            "run_id": run_id,
            "limit_minutes": limit,
            "elapsed_minutes": elapsed_minutes,
        }
        if stop_error is not None:
            payload["stop_error"] = stop_error
        self._emit_run_event(run_id, "run.time_limit_exceeded", payload)
        entry.failure_cause = TIME_LIMIT_CAUSE
        entry.reason = f"time limit {limit} min exceeded after {elapsed_minutes} min; run stopped"
        self.queue_store.update(entry)
        return True

    def _read_run_report(self, run_id: str) -> dict[str, Any]:
        """Read the manager audit report for a run from durable storage."""

        runs_root = getattr(self.supervisor, "runs_root", None)
        if runs_root is None:
            return {}
        report_path = Path(runs_root) / run_id / "lh_harness" / "report.json"
        return _read_report_json(report_path)

    def _maintenance_run_ids(self) -> set[str]:
        """Run ids parked by POST /api/maintenance/suspend for this root."""

        runs_root = getattr(self.supervisor, "runs_root", None)
        if runs_root is None:
            return set()
        return maintenance_manifest_run_ids(runs_root)

    def _waiting_skip_reason(self, entry: QueueEntry, now: float | None = None) -> str | None:
        """Skip reason while a backoff retry waits out its provider window.

        A retry of a quota / rate-limit failure carries ``not_before``; until
        then the entry stays pending and is skipped with this reason.  The
        skip is not an attempt: ``attempt`` only changes in ``requeue``.
        """

        not_before = getattr(entry, "not_before", None)
        if not isinstance(not_before, (int, float)) or isinstance(not_before, bool):
            return None
        current = _now() if now is None else now
        if not_before <= current:
            return None
        label = getattr(entry, "wait_reason", None) or "backoff"
        return f"waiting: {label} until {_format_utc(float(not_before))}"

    def _quota_backoff_minutes(self) -> list[float]:
        capacity = self._config.get("capacity", {}) if isinstance(self._config, dict) else {}
        configured = normalize_quota_backoff_minutes(
            capacity.get("quota_backoff_minutes") if isinstance(capacity, dict) else None
        )
        return configured or list(DEFAULT_QUOTA_BACKOFF_MINUTES)

    def _quota_backoff(
        self, failed_entry: QueueEntry, cause: str, now: float | None = None
    ) -> tuple[float, str] | None:
        """``(not_before, label)`` for a quota / rate-limit retry, else None.

        The wait is indexed by the failed attempt (attempt 1 failed -> the
        first value, 30 min by default; attempt 2 -> the second, 90 min; any
        later attempt reuses the last value).  When the provider error names a
        reset time later than that, the reset time wins.  Every other cause
        returns None and keeps today's immediate retry.
        """

        label = _classify_failure_cause(cause)
        if label not in _BACKOFF_CAUSES:
            return None
        current = _now() if now is None else now
        schedule = self._quota_backoff_minutes()
        index = max(0, int(getattr(failed_entry, "attempt", 1) or 1) - 1)
        minutes = schedule[min(index, len(schedule) - 1)]
        not_before = current + minutes * 60.0
        reset = _parse_provider_reset(cause, current)
        if reset is not None and reset > not_before:
            not_before = reset
        return not_before, label

    def _capacity_reason(self, entry: QueueEntry, capacities: dict[str, int]) -> str | None:
        if capacities.get(entry.trio, 0) <= 0:
            return f"{entry.trio} at capacity"
        return None

    def _node_max_runs(self) -> int:
        """The node-wide active-run ceiling from ``[queue] node_max_runs``.

        The ONE configuration value that decides how many runs this node may
        have active at once — the number the fleet registry advertises as
        ``maxConcurrentRuns``.  It is separate from the per-trio caps in
        ``[queue.capacity]``: those bound a single lane each, their sum can be
        larger than this, and the pass enforces both (the tighter wins).
        """

        raw = self._config.get("node_max_runs") if isinstance(self._config, dict) else None
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            return DEFAULT_NODE_MAX_RUNS
        return raw

    def _node_capacity_reason(self, node_active: int) -> str | None:
        """Refuse the pass once THIS node has its advertised maximum active.

        ``node_active`` is seeded in ``_run_pass`` from the very same
        ``_active_runs()`` set the per-trio counts come from, and grows by one
        for every launch this pass makes (exactly as ``capacities`` shrinks),
        so the node total and the per-trio counts can never disagree about
        what "active" means.  The reason has the same shape as the existing
        per-trio refusal (``f"{entry.trio} at capacity"``) so it flows through
        the identical skip/pending path: the entry stays pending and is
        retried later.
        """

        node_max = self._node_max_runs()
        if node_active >= node_max:
            return f"node at capacity: {node_active} active runs, node max {node_max}"
        return None

    def _drain_skip_reason(self) -> str | None:
        """Drain skip reason while the operator flag is set, else None.

        Task 242: the drain flag (POST /api/queue/drain) stops NEW launches so
        a deploy can find a zero-active window without deleting the backlog.
        Live runs are deliberately out of scope here — they are only ever
        reconciled by ``_update_launched_entries`` above, which the drain
        does not touch.  A store without drain support (the PG backend
        before it grows the method) reads as not drained: the flag is an
        explicit operator action, so a missing mechanism must fail open
        rather than freeze every launch.
        """

        get_drain = getattr(self.queue_store, "get_drain", None)
        if get_drain is None:
            return None
        try:
            drain = get_drain()
        except Exception:
            return None
        if not drain.get("enabled"):
            return None
        reason = drain.get("reason")
        if reason:
            return f"queue drained: {str(reason)[:200]}"
        return "queue drained"

    def _maintenance_pause_skip_reason(self) -> str | None:
        """Maintenance launch-pause skip reason while the flag is set, else None.

        LHH-SUSPEND-TIMEOUT: POST /api/maintenance/suspend sets this flag
        synchronously BEFORE pausing any run, so no new launch can start
        inside the suspend window.  It is a distinct flag from the operator
        drain (``_drain_skip_reason``) because deploy steps clear the drain on
        their own schedule regardless of the suspend outcome; overloading the
        drain would let that clear reopen launches mid-window.  Like the
        drain, an unreadable flag fails open rather than freezing launches.
        """

        runs_root = getattr(self.supervisor, "runs_root", None)
        if runs_root is None:
            return None
        state = read_maintenance_launch_pause(runs_root)
        if not state.get("enabled"):
            return None
        suspend_id = state.get("suspend_id")
        if suspend_id:
            return f"maintenance launch pause: suspend {suspend_id}"
        return "maintenance launch pause"

    def _disk_full_skip_reason(self) -> str | None:
        """LHH-CT110-DISK: pause new launches while the disk is at/over ``pause_pct``.

        The pause is sticky: once the launcher sees a disk-full reading, it
        keeps refusing until a fresh check sees usage below ``resume_pct``.
        This matches the documented hysteresis between
        :data:`disk_check.SKIP_REASON_DISK_FULL` and the resume threshold.
        A misconfigured retention subsystem (missing settings DB, no runs
        root) fails open — a transient disk-check error must never freeze
        the launcher.
        """

        runs_root = getattr(self.supervisor, "runs_root", None)
        if not runs_root:
            return None
        try:
            from .disk_retention import (
                DiskRetentionConfig,
                config_from_runtime,
                disk_skip_reason as _disk_skip_reason,
            )
            from .settings_store import active_runtime
        except Exception:  # noqa: BLE001 - retention package not importable: never freeze launches
            return None
        try:
            cfg = config_from_runtime(active_runtime())
        except Exception:  # noqa: BLE001
            return None
        sticky = bool(getattr(self, "_disk_full_sticky", False))
        try:
            reason = _disk_skip_reason(runs_root, config=cfg, sticky_pause=sticky)
        except Exception:  # noqa: BLE001
            return None
        if reason is not None:
            # Remember the sticky pause for the next pass; the resume is
            # only cleared by a fresh check returning None.
            self._disk_full_sticky = True
            return reason
        self._disk_full_sticky = False
        return None

    def _sweep_terminal_workspaces(self) -> None:
        """easybutt0n-17: retention of TERMINAL-run clone workspaces.

        Runs once per scheduling pass, after the launch loop, on the node's
        own work root (``supervisor.workspace_root`` — the same root
        ``_resolve_workspace`` creates clones under).  The references are
        the launcher's own view: ``supervisor.list_run_items()`` for runs
        (workspace, status, ``finished_at``) and ``queue_store.list()`` for
        entries still pending/launched/blocked, so a workspace a queue
        entry names is never removed.

        The pass is the enforcement path, so it only runs when
        ``LH_HARNESS_DISK_WORKSPACE_RETENTION_ENABLED`` is ``true`` in the
        settings DB (read fresh every pass: no restart to enable or
        disable).  With the flag off — the default — the launcher does not
        touch the work root at all; the operator lists candidates with
        ``lh-harness retention --work-root`` instead.  The sweep itself
        still gates every removal on the same flag, so the two checks are
        independent.  Fail-open like every other housekeeping call here: a
        broken sweep must never stop launches.
        """

        work_root = getattr(self.supervisor, "workspace_root", None)
        if not work_root:
            return
        try:
            from .disk_retention import RetainMode, config_from_runtime, sweep_workspaces_report
            from .settings_store import active_runtime

            cfg = config_from_runtime(active_runtime())
            if not cfg.workspace_retention_enabled:
                return
            payload = sweep_workspaces_report(
                work_root,
                run_items=self.supervisor.list_run_items(),
                queue_entries=self.queue_store.list(),
                config=cfg,
                mode=RetainMode.live(),
            )
        except Exception as exc:  # noqa: BLE001 - retention must never freeze the launcher
            logger.warning("terminal-workspace sweep failed; continuing: %s", exc)
            return
        removed = payload["totals"]["by_state"].get("removed", 0)
        if removed:
            self._emit_service_event(
                "workspace.retention",
                {
                    "removed": removed,
                    "work_root": payload["work_root"],
                    "max_age_hours": payload["max_age_hours"],
                },
            )
        errors = payload["totals"]["by_state"].get("error", 0)
        if errors:
            logger.warning(
                "terminal-workspace sweep: %d workspace(s) could not be removed; see report states",
                errors,
            )

    def _check_eligibility(
        self,
        entry: QueueEntry,
        active: dict[str, dict[str, Any]],
        capacities: dict[str, int],
        node_active: int | None = None,
    ) -> str | None:
        drain_reason = self._drain_skip_reason()
        if drain_reason is not None:
            return drain_reason
        pause_reason = self._maintenance_pause_skip_reason()
        if pause_reason is not None:
            return pause_reason
        disk_reason = self._disk_full_skip_reason()
        if disk_reason is not None:
            return disk_reason
        waiting_reason = self._waiting_skip_reason(entry)
        if waiting_reason is not None:
            return waiting_reason
        capacity = self._config.get("capacity", {})
        if entry.trio == "kimi" and capacity.get("key_health_url"):
            min_healthy = int(capacity.get("min_healthy_keys", 2))
            if not self._key_health_ok(capacity["key_health_url"], min_healthy):
                return "key health insufficient"
        if capacities.get(entry.trio, 0) <= 0:
            return f"{entry.trio} at capacity"
        # The node-wide ceiling sits right beside the per-trio one and is
        # checked AFTER it, so a trio that is itself full keeps reporting its
        # own reason ("<trio> at capacity") and the node reason appears only
        # once the trio has room.  ``node_active`` is None for callers that
        # have no pass-level count (the check is then skipped).
        if node_active is not None:
            node_reason = self._node_capacity_reason(node_active)
            if node_reason is not None:
                return node_reason
        # Restart second chance (task easybutt0n-17): a successor for a
        # restart-interrupted run must NOT launch while the interrupted run's
        # own worker is still alive -- two workers for one task is the thing
        # this gate exists to prevent.  The successor stays PENDING with the
        # reason recorded and is re-attempted on the next pass, so it waits
        # for the stale worker to go away instead of racing it.
        interrupted_reason = self._interrupted_worker_alive_reason(entry)
        if interrupted_reason is not None:
            return interrupted_reason
        entry_workspace = _normalize_workspace(entry.workspace)
        # Use the shared supervisor reservation primitive so queue launches
        # race-safely with POST /api/runs. A reservation takes priority over the
        # historical active-run scan because a worker may be in the brief
        # creating/starting reservation window before it appears in list_run_items.
        if getattr(self.supervisor, "workspace_is_reserved", None) is not None:
            try:
                if self.supervisor.workspace_is_reserved(entry.workspace):
                    return f"workspace {entry.workspace} is reserved for a launch"
            except Exception:
                pass
        for run_id, info in active.items():
            owner = info.get("owner", {})
            workspace = _normalize_workspace(owner.get("workspace", ""))
            if workspace and workspace == entry_workspace:
                return f"workspace {entry.workspace} has active run {run_id}"
        # Occupancy (task 173, scope 4): beyond an active run, a workspace is
        # OCCUPIED when another task's uncommitted work sits in it (dirty
        # tree) or when the checked-out branch carries unpushed work with no
        # upstream to push it to.  Each skip reason names which condition
        # fired.  ``occupancy_ignore_dirty`` (per-environment overseer
        # override) disables only these two probes; the active-run rule above
        # always applies.  A continuation entry (task 201 ``branch`` /
        # ``continue_branch``) explicitly owns the workspace it names, dirty
        # branch included, so the two dirty-work probes do not apply to it.
        if not bool(self._config.get("occupancy_ignore_dirty", False)) and not bool(
            getattr(entry, "branch", "") or getattr(entry, "continue_branch", False)
        ):
            if _dirty_workspace_occupied(entry.workspace):
                return (
                    f"workspace {entry.workspace} occupied: dirty tree "
                    "(git status --porcelain non-empty)"
                )
            if _unpushed_branch_occupied(entry.workspace):
                return (
                    f"workspace {entry.workspace} occupied: checked-out branch "
                    "has no upstream and carries commits not on origin/main"
                )
        return None

    def _key_health_ok(self, url: str, min_healthy: int) -> bool:
        if not url:
            return True
        try:
            if httpx is not None:
                response = httpx.get(url, timeout=10)
                response.raise_for_status()
                data = response.json()
            else:
                import urllib.request

                with urllib.request.urlopen(url, timeout=10) as resp:
                    data = json.loads(resp.read())
        except Exception:
            return False
        healthy = 0
        if isinstance(data, dict):
            keys = data.get("healthy_keys")
        else:
            keys = None
        if isinstance(keys, list):
            healthy = sum(
                1
                for key in keys
                if isinstance(key, dict) and key.get("healthy") is True
            )
        return healthy >= min_healthy

    def _check_contention(
        self,
        active: dict[str, dict[str, Any]],
    ) -> None:
        """Detect workspace overlap among active runs and emit change events."""

        participants = {
            run_id: str(info.get("owner", {}).get("workspace", ""))
            for run_id, info in active.items()
        }
        # Drop runs with no workspace; they cannot contend.
        workspaces = [
            workspace for workspace in participants.values() if workspace
        ]
        identities = resolve_many(workspaces, budget_seconds=3.0)
        active_identities: dict[str, Any] = {}
        for run_id, workspace in participants.items():
            if not workspace:
                continue
            identity = identities.get(workspace)
            if identity is None:
                identity = identities.get(os.path.abspath(workspace))
            if identity is not None:
                active_identities[run_id] = identity

        groups = detect_contention(
            active_identities,
            min_emit_severity=self._min_emit_severity,
        )
        next_contentions: dict[str, ContentionGroup] = {
            group.contention_id: group for group in groups
        }
        previous_ids = set(self._contentions)
        next_ids = set(next_contentions)
        cleared = previous_ids - next_ids
        detected = next_ids - previous_ids

        for contention_id in cleared:
            group = self._contentions[contention_id]
            self._emit_contention(group, "fleet.contention.cleared")
        for contention_id in detected:
            group = next_contentions[contention_id]
            self._emit_contention(group, "fleet.contention.detected")

        self._contentions = next_contentions
        self._persist_contention(groups)

    def _persist_contention(self, groups: list[ContentionGroup]) -> None:
        """Write the current contention picture atomically for the read path."""

        runs_root = getattr(self.supervisor, "runs_root", None)
        if runs_root is None:
            return
        path = Path(runs_root) / "queue" / "contention.json"
        payload = json.dumps(
            {
                "ok": True,
                "available": True,
                "contentions": groups_to_json(groups),
            },
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
        )
        self._atomic_write(path, payload.encode("utf-8"))

    def _emit_contention(self, group: ContentionGroup, event_type: str) -> None:
        """Emit one run event per member plus a service event."""

        for member in group.members:
            self._emit_run_event(
                member.run_id,
                event_type,
                {
                    "contention_id": group.contention_id,
                    "severity": group.severity,
                    "group_key": group.group_key,
                    "peers": [
                        {
                            "run_id": peer.run_id,
                            "workspace": peer.workspace,
                            "branch": peer.branch,
                        }
                        for peer in group.members
                        if peer.run_id != member.run_id
                    ],
                },
            )
        self._emit_service_event(
            event_type,
            {
                "contention_id": group.contention_id,
                "severity": group.severity,
                "group_key": group.group_key,
                "members": [
                    {"run_id": member.run_id, "workspace": member.workspace, "branch": member.branch}
                    for member in group.members
                ],
                "truncated": group.truncated,
            },
        )

    def _atomic_write(self, path: Path, payload: bytes) -> None:
        from .supervisor.control_bus import _atomic_bytes_write

        try:
            _atomic_bytes_write(path, payload)
        except OSError:
            pass

    def _remaining_capacity(self, active: dict[str, dict[str, Any]]) -> dict[str, int]:
        capacity = self._config.get("capacity", {})
        trios = self._config.get("trios", {})
        counts: dict[str, int] = {name: 0 for name in trios}
        for entry in self.queue_store.list():
            if entry.status == "launched" and entry.run_id and entry.run_id in active:
                counts[entry.trio] = counts.get(entry.trio, 0) + 1
        return {
            name: max(0, int(capacity.get(f"{name}_max", 0)) - counts[name])
            for name in trios
        }

    def _active_runs(self) -> dict[str, dict[str, Any]]:
        """Return active runs keyed by run_id with owner and status."""

        result: dict[str, dict[str, Any]] = {}
        for item in self.supervisor.list_run_items():
            run_id = str(item.get("id") or "")
            if not run_id:
                continue
            status = self.supervisor.status(run_id)
            lifecycle = canonical_lifecycle_status(status.get("status"))
            if lifecycle in ACTIVE_STATUSES:
                result[run_id] = {"status": status, "owner": self.supervisor.owner(run_id)}
        return result

    def _launch(self, entry: QueueEntry) -> bool:
        """Attempt to launch ``entry``; report whether a run was created.

        Task 230: a False return (guard refusal, create_run failure, or a
        missing run id) does NOT consume the pass's batch capacity — the pass
        falls through to the next eligible entry instead of starving the whole
        queue behind one refused head entry.  Refusals and skips are recorded
        here exactly as before; only their capacity side effect changed.
        """
        trio = self._config.get("trios", {}).get(entry.trio)
        if trio is None:
            self._skip(entry, f"unknown trio {entry.trio}")
            return False
        agent = trio.get("agent", "codex")
        # LHH-QUEUE-HOTRELOAD (R8): the launch-time resolution and lock.
        # ``model`` resolves HERE -- the entry's per-task override (editable
        # only while pending, validated at enqueue/edit against the live
        # model list) wins over THIS pass's hot-reloaded trio default -- and
        # together with the entry's pin set it flows straight into
        # ``create_run`` below, whose reservation record persists the model
        # and the fully resolved role configs verbatim.  Nothing rewrites
        # that record after launch: a later trio default change lands only
        # on the next launch's resolution, and a later edit of this entry is
        # already refused (409) once it has launched -- so the run keeps
        # exactly the model/roles it started with.
        model = _entry_model_override(entry) or trio.get("model")
        mcp_profile = trio.get("mcp_profile")
        role_configs = _launch_role_configs(
            entry, agent, model, mcp_profile, trio.get("auditor_mcp_profile"),
            role_overrides=_trio_role_overrides(trio),
        )
        run_id: str | None = None
        # Eligibility guard, pre-burn (task 234): a role/profile combination
        # the supervisor would reject (auditor with a non-read-only MCP
        # profile) must be refused BEFORE any attempt is consumed.  Measured
        # 2026-09-23: the refusal escaped ``create_run`` and reached
        # ``mark_failed``, so the entry died on a burned attempt with no
        # chance to fix its configuration.  The trio profile is checked as the
        # auditor's role override — the shape ``_normalise_role_configs``
        # rejects — while the launch itself keeps the stripped specs that pass
        # the reservation check (cutover 168).  An explicit read-only
        # ``[run.roles.auditor] mcp_profile`` in the project config takes
        # precedence over the run-wide profile (worker-side precedence, step 3
        # over 4/5), which is how deployments bind the auditor to a read-only
        # profile without changing the executor's profile.  Like the
        # workspace-base refusal below, this keeps the entry pending and
        # appends the clear refusal to skip_reasons; ``mark_failed`` is never
        # reached.
        auditor_spec: dict[str, str] = dict(role_configs["auditor"])
        auditor_mcp_profile = trio.get("auditor_mcp_profile") or mcp_profile
        config_auditor_profile = self._project_role_mcp_profile("auditor")
        if config_auditor_profile:
            auditor_spec["mcp_profile"] = config_auditor_profile
        elif auditor_mcp_profile:
            auditor_spec["mcp_profile"] = str(auditor_mcp_profile).strip()
        refusal = auditor_read_only_violation(
            {"auditor": auditor_spec},
            agent=agent,
            model=model,
            mcp_profile=None,
        )
        if refusal is not None:
            reason = refusal[:_MAX_REASON_LEN]
            updated = self.queue_store.record_skip(entry.queue_id, f"launch refused: {reason}")
            self._emit_service_event(
                "queue.skipped",
                {
                    "queue_id": entry.queue_id,
                    "trio": entry.trio,
                    "workspace": entry.workspace,
                    "reason": f"launch refused: {reason}",
                },
            )
            if updated is not None:
                updated.last_checked_at = _now()
                self.queue_store.update(updated)
            return
        # Workspace branch guard: never launch onto another task's branch
        # (measured defect, 2026-09-16: runs 7784478f under PR #108 and
        # 96563c4c under PR #154).  A non-default checked-out branch must not
        # be used as-is; the run gets a base cut fresh from origin's default,
        # and another task's uncommitted/unpushed work is never destroyed.
        # The same guard helper serves POST /api/runs, so every create-run
        # call site resolves the launch base identically.
        #
        # Continuation opt-in (task 201): an entry with ``branch`` or
        # ``continue_branch`` set is a continuation task that owns the branch
        # it names or finds checked out; the guard honours that with mode
        # "continuation" — no relocation, no stash, no open-PR refusal.  The
        # default (neither set) keeps the guard's full protection.
        continuation = bool(getattr(entry, "branch", "") or getattr(entry, "continue_branch", False))
        try:
            base, workspace = resolve_run_base(
                entry.workspace,
                run_label=f"{entry.trio}-{uuid.uuid4().hex[:8]}",
                base_root=getattr(self.supervisor, "workspace_root", None),
                probe_open_pr=self.probe_open_pr,
                continuation=continuation,
                requested_branch=getattr(entry, "branch", "") or "",
            )
        except WorkspaceBaseError as exc:
            reason = str(exc)[:_MAX_REASON_LEN]
            # A guard refusal is retryable, not terminal (task 201): a dirty
            # tree or an OPEN PR on the branch is often transient (the other
            # task merges, the tree is cleaned), so the entry stays pending
            # with the reason recorded in skip_reasons and is re-attempted on
            # the next poll instead of becoming a dead row needing hand
            # requeue.  The same choice as the other skip paths in this
            # launcher; nothing else about the entry changes.
            updated = self.queue_store.record_skip(entry.queue_id, f"workspace base refused: {reason}")
            self._emit_service_event(
                "queue.skipped",
                {
                    "queue_id": entry.queue_id,
                    "trio": entry.trio,
                    "workspace": entry.workspace,
                    "reason": f"workspace base refused: {reason}",
                },
            )
            if updated is not None:
                updated.last_checked_at = _now()
                self.queue_store.update(updated)
            return False
        workspace = str(workspace)
        # Workspace preflight (easybutt0n-238, operator item 2): the resolved
        # workspace must be a git checkout of the requested repo.  A launch
        # onto a plain directory used to reach the worker and die there with
        # no explanation; the guard's OWN resolution already classifies such a
        # workspace as the "not-a-repo" mode, so this reads that mode instead
        # of probing ``.git`` a second time.  The refusal is named
        # ("workspace_not_a_repo") and lands on the queue entry, so an
        # operator learns WHICH preflight refused the launch.
        #
        # The refusal keeps the entry PENDING, exactly like the other guard
        # refusals above: a plain directory is a configuration the operator
        # can fix (point the entry at the repo), and the entry must be
        # re-attempted afterwards.  Nothing is spawned and no capacity slot
        # is consumed.
        #
        # The named reason lands in BOTH places the agent refusal puts it:
        # ``entry.reason`` and ``entry.skip_reasons``, with the SAME text.
        # An operator reading the queue entry's ``reason`` field must see
        # this refusal too -- otherwise the two refusals disagree about
        # where the reason lives and the workspace one is invisible to
        # anyone who reads only ``reason``.  The STATUS is untouched: the
        # entry stays PENDING (re-attemptable), exactly as before.
        not_a_repo = require_git_checkout(base, workspace)
        if not_a_repo is not None:
            reason = not_a_repo[:_MAX_REASON_LEN]
            updated = self.queue_store.record_skip(entry.queue_id, reason)
            self._emit_service_event(
                "queue.skipped",
                {
                    "queue_id": entry.queue_id,
                    "trio": entry.trio,
                    "workspace": entry.workspace,
                    "reason": reason,
                },
            )
            if updated is not None:
                # ``record_skip`` returns the freshest entry; writing the
                # reason onto it (and saving) is what puts the same text in
                # ``entry.reason`` as in ``entry.skip_reasons``.
                updated.reason = reason
                updated.last_checked_at = _now()
                self.queue_store.update(updated)
            return False
        try:
            created = self.supervisor.create_run(
                task=entry.task,
                agent=agent,
                model=model,
                role_configs=role_configs,
                workspace=workspace,
                max_rounds=entry.max_rounds,
                prompt_language="en",
                # Per-role profiles live in role_configs; a run-wide profile
                # would also land on the auditor, which must stay read-only.
                mcp_profile=None,
                base_check=entry.base_check or None,
                workspace_base_mode=base.mode,
                workspace_base_summary=base.summary(),
                # Reporting slice B: queue provenance stamped onto every LLM
                # request the worker makes, so Langfuse-side usage can be
                # grouped by queue entry and trio.
                queue_id=entry.queue_id,
                trio=entry.trio,
                # easybutt0n-17: the record-only work-origin block is copied
                # from the queue entry onto the run, so the run says where
                # its work came from.  RECORD-ONLY: nothing reads it to
                # decide whether the run may proceed.
                work_origin=entry.work_origin,
            )
            run_id = str(created.get("id") or "")
            # Pre-spawn agent refusal (easybutt0n-238 B): the supervisor
            # resolved every role's agent against the workers installed on
            # THIS node and refused the launch when one of them has none --
            # before spawning anything.  The run record already carries the
            # reason; the queue entry must carry it too, with the same exact
            # wording, so an operator reading either side learns which agent
            # is missing instead of finding a run that died with status 2.
            #
            # The refusal is detected INSIDE ``supervisor.create_run``, so a
            # run record AND a run directory already exist by the time it is
            # decided; the refusal FAILS that run record (status ``failed``,
            # ``failure_reason`` set) and leaves the run directory behind on
            # purpose, so the refusal is visible there too.  NOTHING is
            # launched (no worker process, no agent CLI) and no capacity slot
            # is reserved.  The disk-retention sweep reclaims the refused run
            # directory like any other terminal (``failed``) run once it is
            # older than the configured ``run_max_age_days``.
            #
            # The entry FAILS rather than staying pending (the other guard
            # refusals keep the entry pending because a dirty tree or an open
            # PR is transient): a successor entry would be launched on this
            # same node and hit the identical refusal, so the entry is not
            # requeued -- ``launch_refused:`` is in the launcher's
            # non-retryable signature list for exactly that reason.
            refusal_reason = str(created.get("failure_reason") or "").strip()
            if created.get("launch_refused") and refusal_reason:
                self.queue_store.mark_failed(entry.queue_id, refusal_reason)
                # ``record_skip`` re-reads the entry, so ITS return value is
                # the freshest one -- it carries both the failure reason and
                # the appended skip reason.  Writing back an older copy would
                # drop the skip reason.
                updated = self.queue_store.record_skip(entry.queue_id, refusal_reason)
                self._emit_service_event(
                    "queue.skipped",
                    {
                        "queue_id": entry.queue_id,
                        "trio": entry.trio,
                        "workspace": entry.workspace,
                        "reason": refusal_reason,
                    },
                )
                if updated is not None:
                    updated.last_checked_at = _now()
                    self.queue_store.update(updated)
                return False
        except Exception as exc:
            failure_reason = f"launch failed: {exc}"
            updated = self.queue_store.mark_failed(entry.queue_id, failure_reason)
            self._emit_service_event(
                "queue.skipped",
                {
                    "queue_id": entry.queue_id,
                    "reason": failure_reason,
                },
            )
            # Only transport-class launch failures requeue; a create_run
            # validation error (invalid task, workspace outside the root)
            # would reproduce identically on a successor, so it stays failed.
            if updated is not None and self._is_retryable_cause(failure_reason):
                self._handle_retry(updated, failure_reason)
            return False
        if not run_id:
            failure_reason = "launch returned no run id"
            updated = self.queue_store.mark_failed(entry.queue_id, failure_reason)
            # Handle retry for retryable causes
            if updated is not None and self._is_retryable_cause(failure_reason):
                self._handle_retry(updated, failure_reason)
            return False
        launched = self.queue_store.mark_launched(entry.queue_id, run_id)
        # Confirm the worker is durable before consuming capacity. A create_run
        # that raised after the idempotency write but before a pid is promoted
        # should not be treated as a successful launch.
        if launched is not None:
            status = self.supervisor.status(run_id)
            lifecycle = canonical_lifecycle_status(status.get("status"))
            if lifecycle not in ACTIVE_STATUSES and lifecycle != "starting":
                # Roll back to pending so a later tick can retry after the
                # failure reason is surfaced.
                self.queue_store.record_skip(
                    entry.queue_id,
                    f"worker exited before launch confirmed: {status.get('status') or 'unknown'}",
                )
                # record_skip only appends a reason while status is pending.
                # If the mark_launched already changed status, force it back.
                reverted = self.queue_store.get(entry.queue_id)
                if reverted is not None and reverted.status != "pending":
                    reverted.status = "pending"
                    reverted.run_id = None
                    reverted.launched_at = None
                    self.queue_store.update(reverted)
                return False
        self._emit_run_event(
            run_id,
            "queue.launched",
            {
                "queue_id": entry.queue_id,
                "run_id": run_id,
                "trio": entry.trio,
                "workspace": workspace,
                "requested_by": entry.requested_by,
                "workspace_base": base.summary(),
                # Task 300: the structured requester identity block, or null when
                # the entry predates the requirement / was synthesized in legacy
                # mode.  Carried as-is (a plain dict or None); never stamped.
                "requester": entry.requester,
            },
        )
        if launched is not None:
            launched.last_checked_at = _now()
            self.queue_store.update(launched)
        return True

    def _skip(self, entry: QueueEntry, reason: str) -> None:
        updated = self.queue_store.record_skip(entry.queue_id, reason)
        self._emit_service_event(
            "queue.skipped",
            {
                "queue_id": entry.queue_id,
                "trio": entry.trio,
                "workspace": entry.workspace,
                "reason": reason,
            },
        )
        if updated is not None:
            updated.last_checked_at = _now()
            self.queue_store.update(updated)

    # ------------------------------------------------------------------
    # Observe (shadow) mode — task 173 / migration §5 Step 2.
    #
    # Shadow decisions are recorded BOTH as durable service events (the fleet
    # event stream) AND as one JSON line each in runs_root/queue/shadow.jsonl
    # (the comparison stream scripts/compare_shadow.py reads).  The entry
    # stays pending in every path; no run is created and no capacity is
    # permanently consumed beyond the in-pass batch bookkeeping.
    # ------------------------------------------------------------------

    def _shadow_launch_decision(self, entry: QueueEntry) -> None:
        """Record a would-launch decision without calling create_run.

        Resolves the trio exactly as ``_launch`` would (so an unknown trio is
        a shadow skip, not a crash), then emits ``queue.shadow_launch`` with
        the would-be launch fields.  The entry is left pending.
        """

        trio = self._config.get("trios", {}).get(entry.trio)
        if trio is None:
            self._shadow_skip(entry, f"unknown trio {entry.trio}")
            return
        agent = trio.get("agent", "codex")
        # Same launch-time resolution as ``_launch`` (LHH-QUEUE-HOTRELOAD
        # R8): the entry's per-task model override wins over the trio
        # default, so a would-launch record names the model the real launch
        # would lock in.
        model = _entry_model_override(entry) or trio.get("model")
        mcp_profile = trio.get("mcp_profile")
        overrides = _trio_role_overrides(trio)
        roles = {
            role: {
                "agent": overrides.get(role, {}).get("agent") or agent,
                "model": overrides.get(role, {}).get("model") or model,
                "mcp_profile": mcp_profile,
            }
            for role in ("manager", "executor", "auditor")
        }
        self._shadow_record(
            entry,
            "queue.shadow_launch",
            trio=entry.trio,
            roles=roles,
            would_run_at=_now(),
        )

    def _shadow_skip(self, entry: QueueEntry, reason: str) -> None:
        self._shadow_record(entry, "queue.shadow_skip", reason=reason)

    def _shadow_record(
        self,
        entry: QueueEntry,
        event_type: str,
        *,
        reason: str | None = None,
        trio: str | None = None,
        roles: dict[str, Any] | None = None,
        would_run_at: float | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "queue_id": entry.queue_id,
            "trio": trio if trio is not None else entry.trio,
            "workspace": entry.workspace,
        }
        if roles is not None:
            payload["roles"] = roles
        if reason is not None:
            payload["reason"] = reason
        if would_run_at is not None:
            payload["would_run_at"] = would_run_at
        self._emit_service_event(event_type, payload)
        self._append_shadow_log(event_type, payload)

    def _append_shadow_log(self, event_type: str, payload: dict[str, Any]) -> None:
        """Append one shadow decision line to runs_root/queue/shadow.jsonl."""

        append = getattr(self.queue_store, "append_shadow_record", None)
        if append is None:
            # A store without the shadow log (e.g. the PG backend before its
            # mirror lands) still emits the service event; nothing is lost
            # from the fleet event stream.
            return
        append(
            {
                "schema_version": 2,
                "type": event_type,
                "ts": _now(),
                "payload": payload,
            }
        )

    def _run_role_dir(self, run_id: str) -> Path | None:
        try:
            logs = self.supervisor._run_logs_dir(run_id)
        except Exception:
            return None
        return logs / "role_orchestration"

    def _emit_run_event(self, run_id: str, event_type: str, payload: dict[str, Any]) -> None:
        role_dir = self._run_role_dir(run_id)
        if role_dir is None:
            return
        record = {
            "schema_version": 2,
            "event_id": f"{run_id}:queue-{_now():.6f}",
            "type": event_type,
            "ts": _now(),
            "run_id": run_id,
            "payload": payload,
        }
        self._append_jsonl(role_dir / "events.jsonl", record)
        # Push the same record to fleet-admin when configured.  The local
        # ledger is already durable; any fleet failure must remain a side-car
        # concern and never propagate into the launcher tick.
        try:
            from .fleet.reporter import post_event_record

            post_event_record(record)
        except Exception:
            logger.exception("fleet event hook failed; dropping telemetry")

    def _emit_service_event(self, event_type: str, payload: dict[str, Any]) -> None:
        # A store without a file root (the PG backend) has no service event
        # log to append to; the launcher stays read-only there rather than
        # aborting the pass.
        root = getattr(self.queue_store, "_root", None)
        if root is None:
            return
        record = {
            "schema_version": 2,
            "event_id": f"queue-{_now():.6f}",
            "type": event_type,
            "ts": _now(),
            "payload": payload,
        }
        # ``_root`` is the file store's queue directory; PgQueueStore has no
        # on-disk queue directory, so its service events have no file home.
        queue_root = getattr(self.queue_store, "_root", None)
        if queue_root is None:
            return
        self._append_jsonl(queue_root / "service_events.jsonl", record)
        # Push the same record to fleet-admin when configured.  The local
        # ledger is already durable; any fleet failure must remain a side-car
        # concern and never propagate into the launcher tick.
        try:
            from .fleet.reporter import post_event_record

            post_event_record(record)
        except Exception:
            logger.exception("fleet event hook failed; dropping telemetry")

    def _is_retryable_cause(self, cause: str) -> bool:
        """True when a failure cause should spawn a retry (successor entry).

        Retryable: provider rate limiting (429/rate limit), executor/auditor
        episode timeouts, stalled-episode detection (provider_stall), and
        "launch failed" transport errors.  NOT retryable: invalid task,
        workspace missing, max_retries exhausted, human stop -- anything the
        requeue would just repeat forever.  `_classify_failure_cause` checks
        the non-retryable signatures first, so a transport message that merely
        wraps a validation error stays failed.
        """
        return _classify_failure_cause(cause) is not None

    def _reconcile_failure_cause(self, run_id: str, reason: str) -> str:
        """Build the cause text for a terminated run from its durable report.

        The report's abort_reason/failure_reason carry the actionable cause
        (provider_rate_limit, provider_stall, episode timeout); the plain
        "run <status>" text alone cannot distinguish a retryable backend
        fault from a human stop.
        """

        report = self._read_run_report(run_id)
        parts = [str(report.get("abort_reason") or "").strip()]
        parts.append(str(report.get("failure_reason") or "").strip())
        signals = report.get("runtime_signals")
        if isinstance(signals, list):
            for item in signals:
                if isinstance(item, dict):
                    label = str(item.get("signal") or "").strip()
                    if label:
                        parts.append(label)
        parts.append(reason)
        return " | ".join(part for part in parts if part)

    def _quota_route(self, entry: QueueEntry, cause: str) -> str | None:
        """One hop on an operator-approved edge. Never remap pinned work."""
        if cause not in _BACKOFF_CAUSES or entry.attempt != 1 or entry.model or entry.roles:
            return None
        capacity = self._config.get("capacity", {})
        routes = capacity.get("quota_fallbacks")
        target = routes.get(entry.trio) if isinstance(routes, dict) else None
        if not isinstance(target, str) or not target or target == entry.trio:
            return None
        trios = self._config.get("trios", {})
        source, dest = trios.get(entry.trio), trios.get(target)
        if not source or not dest or not capacity.get(f"{target}_max", 0):
            return None
        if _trio_role_overrides(source) or _trio_role_overrides(dest):
            return None
        if any(source.get(key) != dest.get(key) for key in
               ("agent", "mcp_profile", "auditor_mcp_profile")):
            return None
        if not dest.get("model") or dest["model"] == source.get("model"):
            return None
        return target

    def _handle_retry(self, failed_entry: QueueEntry, cause: str) -> None:
        """Create a successor entry for a retryably-failed entry.

        The successor inherits the original's task/workspace/trio/priority and
        attempt+1, with dedup_key cleared (a retry must not collide with the
        original's dedup id).  A refused requeue (cap reached) is logged as a
        service event, never raised into the launcher tick.
        """
        try:
            backoff = self._quota_backoff(failed_entry, cause)
            target = self._quota_route(failed_entry, backoff[1]) if backoff else None
            if target:
                backoff = None
                successor = self.queue_store.requeue(
                    failed_entry.queue_id, cause, fallback_trio=target,
                )
            elif backoff is None:
                successor = self.queue_store.requeue(failed_entry.queue_id, cause)
            else:
                # Provider quota / rate limit: the successor waits out the
                # window (``not_before``) instead of burning its attempt in
                # the same one.  Waiting is a skip, not an attempt.
                successor = self.queue_store.requeue(
                    failed_entry.queue_id,
                    cause,
                    not_before=backoff[0],
                    wait_reason=backoff[1],
                )
            if successor is not None:
                # Emit queue.requeued event
                payload: dict[str, Any] = {
                    "original": failed_entry.queue_id,
                    "successor": successor.queue_id,
                    "cause": cause,
                    "attempt": successor.attempt,
                }
                if target:
                    payload.update(from_trio=failed_entry.trio, to_trio=target)
                if backoff is not None:
                    payload["not_before"] = backoff[0]
                    payload["not_before_utc"] = _format_utc(backoff[0])
                    payload["wait_reason"] = backoff[1]
                self._emit_service_event("queue.requeued", payload)
        except ValueError as exc:
            # Log but don't fail the launcher tick
            self._emit_service_event(
                "queue.requeue_error",
                {
                    "queue_id": failed_entry.queue_id,
                    "error": str(exc)[:200],
                },
            )

    def _append_jsonl(self, path: Path, record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
        except OSError:
            pass
