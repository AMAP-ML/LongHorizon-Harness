from __future__ import annotations

import argparse
import asyncio
import errno
import json
import logging
import os
import platform
import re
import stat
import sys
import threading
import time
import traceback
import uuid
import webbrowser
from pathlib import Path
from typing import TYPE_CHECKING, Awaitable, Iterable

from . import HOMEPAGE, ISSUES_URL, __version__
from .credential_mask import mask_credential_value
from .config import (
    PROJECT_CONFIG_PATH,
    ProjectConfigError,
    create_project_config,
    load_run_defaults,
)
from .types import (
    DEFAULT_CLAUDE_MODEL,
    DEFAULT_CODEX_MODEL,
    DEFAULT_DEEPSEEK_HARNESS_MODEL,
    DEFAULT_OPENCODE_MODEL,
    DEFAULT_MAX_ROUNDS,
    DEFAULT_STATE_ROOT,
    DEFAULT_WORKSPACE_PATH,
    MAX_ROUNDS,
    EpisodeBudget,
    HarnessConfig,
)
from .mcp_profiles import gateway_configured, graphify_servers_for_task
from .utils.agent_cli import probe_agent_cli
from .workspace_guard import WORKSPACE_BASE_MODES
from .supervisor.control_bus import (
    _append_jsonl as _append_jsonl_nofollow,
    _atomic_bytes_write,
    _ensure_dir_nofollow,
    _open_nofollow,
)

if TYPE_CHECKING:
    from .utils import UpdateCheckResult

_EPILOG = f"Homepage: {HOMEPAGE}\nFound a bug? Please open an issue: {ISSUES_URL}"

# Runs are project-scoped.
_DEFAULT_RUNS_ROOT = "./.lh-harness/runs"
_DEFAULT_MAX_ROUNDS = DEFAULT_MAX_ROUNDS
_MAX_TASK_FILE_BYTES = 100_000
# Task 234 D2: cap on the rendered role-configuration snippets inside the
# reservation-mismatch error (one per side), keeping the worker.log line sane.
_ROLE_CONFIG_RENDER_LIMIT = 600

# Agent backends as (choice, CLI binary, default model).  Kept literal so
# `--help` needs no registry import; `_doctor_command` asserts it still agrees
# with `agent_registry.AGENT_SPECS`.
_AGENTS = (
    ("claude_code", "claude", DEFAULT_CLAUDE_MODEL),
    ("codex", "codex", DEFAULT_CODEX_MODEL),
    ("deepseek_harness", "dsh", DEFAULT_DEEPSEEK_HARNESS_MODEL),
    ("opencode", "opencode", DEFAULT_OPENCODE_MODEL),
)
_AGENT_CHOICES = tuple(name for name, _, _ in _AGENTS)
_MCP_AGENT_CHOICES = ("claude_code", "codex")
# Each agent reads MCP config in its own format, so each gets its own flag.
_MCP_CONFIG_DESTS = {"claude_code": "claude_mcp_config", "codex": "codex_mcp_config"}

# Computer-use plugins, listed here so `--help` needs no plugins import.
# Kept in sync by a check in `_plugin_command`.
_CODEX_GUI_PLUGIN = "codex-computer-use"
_PLUGIN_CHOICES = (_CODEX_GUI_PLUGIN, "open-computer-use", "clawdcursor")

# Role options as (dest prefix, broader option it falls back to, help scope).
# Each entry gets a matching `--<role>-agent` and `--<role>-model` flag;
# resolution walks the fallback chain and ends at the global --agent / --model.
_ROLE_OPTIONS = (
    ("manager", None, "the scheduler role"),
    ("executor", None, "both executor roles"),
    ("gui_executor", "executor", "GUI/visual subtasks"),
    ("cli_executor", "executor", "CLI/non-GUI subtasks"),
    ("auditor", None, "both auditor roles"),
    ("gui_auditor", "auditor", "GUI audit"),
    ("cli_auditor", "auditor", "CLI audit"),
    ("final_response", "manager", "the closing reply written for you"),
)
_ROLE_PARENTS = {role: parent for role, parent, _ in _ROLE_OPTIONS}
# Runtime-only permission roles that have no CLI flags of their own resolve through
# their nearest flagged role (the format-repair pass runs under the auditor budget/model).
_ROLE_ALIASES = {"auditor_format_repair": "auditor"}
_ROLE_SCOPES = {role: scope for role, _, scope in _ROLE_OPTIONS}

# Per-role episode budgets as (dest prefix, timeout seconds). The
# executors get the long task timeout; the scheduler and auditors get the short one.
_BUDGET_OPTIONS = (
    ("manager", 300),
    ("gui_executor", 1800),
    ("cli_executor", 1800),
    ("auditor", 300),
)


class _HelpFormatter(argparse.ArgumentDefaultsHelpFormatter, argparse.RawDescriptionHelpFormatter):
    """Append each option's default while keeping the epilog's own line breaks."""

    def _get_help_string(self, action: argparse.Action) -> str | None:
        if action.default is None or action.default == [] or action.nargs == 0:
            return action.help
        return super()._get_help_string(action)


class _CliArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that remembers the real error text before dying.

    Task 252: a supervisor-built worker argv argparse rejects dies with exit 2
    before any run state exists, so the queue showed the bare "run failed"
    instead of the actual cause.  ``_write_argparse_failure`` turns the
    remembered message into the run's durable ``report.json``; the standard
    stderr output and exit code are unchanged.
    """

    def error(self, message: str) -> None:  # type: ignore[override]
        self._last_error_message = message  # type: ignore[attr-defined]
        super().error(message)


def _flag(prefix: str, suffix: str) -> str:
    return f"--{prefix.replace('_', '-')}-{suffix}"


def _argv_value(argv: list[str], flag: str) -> str | None:
    """Read one ``--flag=value`` / ``--flag value`` value out of raw argv.

    Only used on the argparse-death path, where nothing has been parsed yet;
    the supervisor (and every sane caller) passes ``--flag=value``, so the
    ``--flag value`` spelling is handled for completeness.  The first
    occurrence wins, matching argparse's own left-to-right resolution.
    """
    prefix = f"{flag}="
    for index, token in enumerate(argv):
        if token.startswith(prefix):
            return token[len(prefix):]
        if token == flag and index + 1 < len(argv):
            return argv[index + 1]
    return None


def _log_dir_for_argv(argv: list[str], run_defaults: dict[str, object]) -> Path | None:
    """Derive the run's log directory from raw argv before argparse succeeded.

    Mirrors ``_run_command``'s resolution: an explicit ``--log-dir`` wins,
    otherwise ``<runs-root>/<run-id>/lh_harness``.  ``None`` means the log
    directory cannot be attached to anything — a run id that argparse never
    accepted does not exist as a reservation, so there is nothing to report.
    """
    log_dir = _argv_value(argv, "--log-dir")
    if log_dir:
        return Path(log_dir).expanduser().resolve()
    run_id = _argv_value(argv, "--run-id")
    if not run_id:
        return None
    if (
        not run_id
        or run_id in {".", ".."}
        or "/" in run_id
        or "\\" in run_id
        or "\x00" in run_id
    ):
        return None
    runs_root = (
        _argv_value(argv, "--runs-root")
        or run_defaults.get("runs_root")
        or _DEFAULT_RUNS_ROOT
    )
    return Path(str(runs_root)).expanduser().resolve() / run_id / "lh_harness"


def _write_argparse_failure(
    argv: list[str],
    message: str,
    run_defaults: dict[str, object],
) -> None:
    """Persist report.json when the ``run`` CLI dies on argparse (task 252).

    Measured run 20260925T053514Z_78483494: the worker exited 2 on
    ``--workspace-base-mode: invalid choice: 'not-a-repo'`` and wrote nothing,
    so the queue showed "run failed" with no cause.  This mirrors
    ``_write_bootstrap_failure``'s report schema so the dashboard and the
    supervisor's crash reconciliation read it like any other failed worker:
    the real argparse message lands in ``error``, which
    ``_terminal_status_for_exit`` promotes to the queue's failure reason.
    Never overwrites an existing report — a run id argparse rejected may name
    an older reservation, and that run's report is its own truth.
    """
    log_dir = _log_dir_for_argv(argv, run_defaults)
    if log_dir is None:
        return
    report = {
        "schema_version": 2,
        "status": "failed",
        "task": _argv_value(argv, "--task") or "",
        "completion_satisfied": False,
        "completion_authority": "manager_with_role_auditors",
        "rounds_run": 0,
        "max_rounds": run_defaults.get("max_rounds"),
        "abort_reason": "argparse_failure",
        "error": message,
        "exception_type": "SystemExit",
    }
    # argparse echoes the rejected argv value verbatim (``invalid choice:
    # 'ghp_…'``), so the report is masked before it reaches disk like every
    # other run write site.
    report = mask_credential_value(report)
    encoded = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    root = log_dir
    role_dir = root / "role_orchestration"
    for target in (root / "report.json", role_dir / "report.json"):
        try:
            if target.exists():
                continue
            _ensure_dir_nofollow(target.parent)
            _atomic_bytes_write(target, encoded.encode("utf-8"))
        except OSError:
            continue


def _flag(prefix: str, suffix: str) -> str:
    return f"--{prefix.replace('_', '-')}-{suffix}"


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    # Only the run-count option uses this helper with a dedicated wrapper
    # below; episode timeout values remain positive without inheriting a
    # surprisingly small round ceiling.
    return parsed


def _max_rounds(value: str) -> int:
    parsed = _positive_int(value)
    if parsed > MAX_ROUNDS:
        raise argparse.ArgumentTypeError(f"must be at most {MAX_ROUNDS}")
    return parsed


def _port(value: str) -> int:
    parsed = int(value)
    if not 0 <= parsed <= 65535:
        raise argparse.ArgumentTypeError("must be between 0 and 65535")
    return parsed


def _reasoning_effort(value: str) -> str:
    # Imported here so `--help` still needs no registry import.
    from .agent_registry import normalise_reasoning_effort

    try:
        return normalise_reasoning_effort(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _reserve_run_dir(runs_root: str | Path, requested_run_id: str | None) -> tuple[str, Path]:
    """Reserve an isolated run directory without ever reusing old state."""

    root = Path(runs_root).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    explicit = requested_run_id is not None
    candidate = str(requested_run_id or "").strip()
    if explicit and (
        not candidate
        or candidate in {".", ".."}
        or "/" in candidate
        or "\\" in candidate
        or "\x00" in candidate
    ):
        raise ValueError("run id must be a non-empty single path component")

    for _ in range(8):
        run_id = candidate if explicit else f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}_{uuid.uuid4().hex[:8]}"
        run_dir = root / run_id
        try:
            resolved = run_dir.resolve(strict=False)
            resolved.relative_to(root)
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError("run id resolves outside the configured runs root") from exc
        try:
            run_dir.mkdir(parents=False, exist_ok=False)
        except FileExistsError:
            if explicit:
                raise ValueError(f"run already exists: {run_id}") from None
            continue
        return run_id, run_dir
    raise ValueError("could not reserve a unique run id")


def _read_supervised_record(
    path: Path,
    *,
    unavailable_message: str,
    invalid_message: str,
    too_large_message: str,
) -> dict[str, object]:
    """Read supervisor-owned metadata without following any path symlink."""

    fd: int | None = None
    try:
        fd = _open_nofollow(path)
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise ValueError(invalid_message)
        if metadata.st_size > 256 * 1024:
            raise ValueError(too_large_message)
        raw = bytearray()
        remaining = 256 * 1024 + 1
        while remaining:
            chunk = os.read(fd, min(remaining, 64 * 1024))
            if not chunk:
                break
            raw.extend(chunk)
            remaining -= len(chunk)
        if len(raw) > 256 * 1024:
            raise ValueError(too_large_message)
        value = json.loads(bytes(raw).decode("utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(unavailable_message) from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(invalid_message) from exc
    except ValueError:
        raise
    except OSError as exc:
        raise ValueError(invalid_message) from exc
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    if not isinstance(value, dict):
        raise ValueError(invalid_message)
    return value


def _span_is_innocuous(text: str) -> bool:
    """May ``text`` be what a marker this process cannot check stood for?

    A worker never inherits ``LH_HARNESS_WEB_TOKEN``, so it cannot mask that
    value itself and the owner record's marker for it has to stand for
    something it is not allowed to see.  What it may stand for is confined:
    non-empty, ONE line, no marker of its own, and no KNOWN credential
    shape.  So the latitude is a single line of ordinary text at a known
    position, never a second unmatched marker, never a token shape the
    harness recognises, never structure.

    "No known credential shape" is a list of shapes, not a proof.  The list
    is the three GitHub shapes this module already compared with, plus the
    Bearer and ``sk-`` rules of ``experience.redact`` and two fixed-prefix
    shapes (op2 review of LHH #271, F1).  A credential with a shape that is
    on no list -- a bare unprefixed value, a vendor prefix not named here --
    still passes: that is the disclosed limit of this check, and the reason
    the free position exists only for ONE name that a worker never inherits.

    The long-hex rule of ``experience.redact`` is deliberately NOT applied
    here, and that is a second disclosed limit.  The name this position
    stands for is ``LH_HARNESS_WEB_TOKEN``, which the bootstrap generates as
    ``secrets.token_hex(24)``: 48 hex characters.  A bare hex value cannot
    be told from the real token, so refusing it would refuse every honest
    adoption.  What a worker CAN prove is that the value is not a shape the
    supervisor would have masked on sight; it cannot prove a hex value is
    the one the caller used.
    """
    from .credential_mask import (
        _GITHUB_PAT_RE,
        _GH_TOKEN_RE,
        _HELD_MARKER_RE,
        _X_ACCESS_TOKEN_URL_RE,
    )
    from .experience.redact import _BEARER_RE, _SK_KEY_RE

    if not text or "\n" in text:
        return False
    if _HELD_MARKER_RE.search(text):
        return False
    return not (
        _GH_TOKEN_RE.search(text)
        or _GITHUB_PAT_RE.search(text)
        or _X_ACCESS_TOKEN_URL_RE.search(text)
        or _BEARER_RE.search(text)
        or _SK_KEY_RE.search(text)
        or _AWS_KEY_ID_RE.search(text)
        or _HF_TOKEN_RE.search(text)
    )


# Two shapes ``experience.redact`` has no rule for, both fixed-prefix (op2
# review of LHH #271, F1).  An AWS access-key id is exactly 20 characters:
# ``AKIA`` then 16 upper-case letters and digits.  A Hugging Face token is
# ``hf_`` and at least 17 more characters; the floor keeps ordinary prose
# such as ``hf_noise`` out, and the value's own charset is deliberately not
# constrained (real ones are alnum with ``-`` and ``_``).
_AWS_KEY_ID_RE = re.compile(r"(?<![\w-])AKIA[A-Z0-9]{16}(?![\w-])")
_HF_TOKEN_RE = re.compile(r"(?<![\w-])hf_[A-Za-z0-9_-]{17,}(?![\w-])")


def _reservation_task_matches(recorded: str, task: str) -> bool:
    """Does ``task`` (verbatim) equal the owner record's masked ``recorded``?

    easybutt0n-415.  The owner record stores the task masked
    (``ControlBus._mask_owner``); the worker holds the verbatim prompt it read
    from ``tmp/task.md``.  The prompt is masked by the HELD-VALUE rule only
    (:func:`lh_harness.credential_mask.mask_held_secret_values`): that rule
    replaces exactly the values THIS process holds, which is precisely what
    the record was not allowed to keep, and unlike the shape rule it never
    equates two different token-shaped values.

    Three outcomes, in order:

    * equal after masking -- the common case, and the only one possible when
      the prompt holds no credential at all.
    * the record has a marker for a name this process does NOT hold (a worker
      never inherits ``LH_HARNESS_WEB_TOKEN``): it stands for one confined
      span of the prompt (``_span_is_innocuous``); all else must be equal.
    * anything else, including a record that was masked BY SHAPE (a
      token-looking value the supervisor did not hold): no match.  The worker
      cannot prove which value that marker replaced, so the adoption is
      refused.  That is the conservative side, and the pre-fix behaviour.
    """
    import re

    from .credential_mask import _HELD_MARKER_RE, _held_secret_values, mask_held_secret_values

    actual = mask_held_secret_values(task).strip()
    if not actual:
        return False
    expected = recorded.strip()
    if expected == actual:
        return True
    # Which names THIS process holds is decided by the function the mask
    # itself used: it covers a value sealed out of ``os.environ`` and skips
    # one too short to mask, neither of which reading the environment gets
    # right.
    held_here = {name for name, _value in _held_secret_values()}
    # One anchored pattern built from the record.  A marker for a HELD name
    # is literal: the prompt was masked with that value, so it shows this very
    # marker and nothing else may stand there.  A marker for a name not held
    # is a named group capturing whatever stands there.  The pattern fixes
    # STRUCTURE only (where the free position is); what may fill it is decided
    # in one place, ``_span_is_innocuous``, so the rule is not enforced twice
    # and a test can tell whether it is enforced at all.
    pieces: list[str] = []
    pos = 0
    free = 0
    for match in _HELD_MARKER_RE.finditer(expected):
        pieces.append(re.escape(expected[pos : match.start()]))
        if match.group(1) in held_here:
            pieces.append(re.escape(match.group(0)))
        else:
            free += 1
            pieces.append(f"(?P<free{free}>[\\s\\S]+)")
        pos = match.end()
    pieces.append(re.escape(expected[pos:]))
    matched = re.fullmatch("".join(pieces), actual)
    if matched is None:
        return False
    return all(
        _span_is_innocuous(text)
        for name, text in matched.groupdict().items()
        if name.startswith("free")
    )


def _adopt_supervised_run_dir(
    runs_root: str | Path,
    requested_run_id: str | None,
    *,
    task: str | None,
    agent: str,
    model: str | None,
    workspace: str | Path | None,
    max_rounds: int,
    role_configs: dict[str, dict[str, str | None]] | None = None,
) -> tuple[str, Path]:
    """Take over the reservation created by :class:`RunSupervisor`.

    The supervisor deliberately creates the run directory and writes an owner
    reservation *before* spawning the worker.  A normal CLI reservation would
    therefore reject the worker with ``run already exists``.  ``--supervised``
    is an internal capability, so it may only adopt a directory whose durable
    owner record proves that this exact child process was reserved for this
    request.  This also prevents a user from using the hidden flag to attach a
    random process to an arbitrary old run.
    """

    root = Path(runs_root).expanduser().resolve()
    if requested_run_id is None:
        raise ValueError("supervised runs require an explicit run id")
    candidate = str(requested_run_id).strip()
    if (
        not candidate
        or candidate in {".", ".."}
        or "/" in candidate
        or "\\" in candidate
        or "\x00" in candidate
    ):
        raise ValueError("run id must be a non-empty single path component")
    run_dir = root / candidate
    try:
        resolved = run_dir.resolve(strict=False)
        resolved.relative_to(root)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("run id resolves outside the configured runs root") from exc
    if run_dir.is_symlink() or not run_dir.is_dir():
        raise ValueError("supervised run reservation is missing")

    owner = _read_supervised_record(
        run_dir / "control" / "owner.json",
        unavailable_message="supervised run reservation is incomplete",
        invalid_message="supervised run reservation is invalid",
        too_large_message="supervised reservation metadata is too large",
    )
    status = _read_supervised_record(
        run_dir / "control" / "status.json",
        unavailable_message="supervised run reservation is incomplete",
        invalid_message="supervised run reservation is invalid",
        too_large_message="supervised reservation metadata is too large",
    )
    if str(owner.get("run_id") or "") != candidate:
        raise ValueError("supervised run reservation has the wrong run id")
    # The owner PID is assigned before Popen. Requiring the current process
    # identity closes the obvious arbitrary-adoption hole while still matching
    # the supervisor's child exactly.
    try:
        owner_pid = int(owner.get("pid", 0) or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("supervised run reservation has an invalid owner pid") from exc
    if owner_pid not in {0, os.getpid()}:
        raise ValueError("supervised run reservation belongs to another process")
    if owner_pid == 0:
        # There is a small, legitimate window between Popen() returning and
        # the supervisor promoting the reservation with the child PID. Bind
        # that window to the recorded parent supervisor, never to an arbitrary
        # caller that happens to know the run id.
        try:
            reservation_parent = int(owner.get("supervisor_pid", 0) or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("supervised run reservation has an invalid parent pid") from exc
        if reservation_parent <= 0 or reservation_parent != os.getppid():
            raise ValueError("supervised run reservation is not owned by this worker")
    if str(status.get("run_id") or candidate) != candidate:
        raise ValueError("supervised run status has the wrong run id")
    lifecycle = str(status.get("status") or owner.get("state") or "").strip().lower()
    if lifecycle in {"completed", "complete", "failed", "cancelled", "canceled", "blocked", "incomplete"}:
        raise ValueError("supervised run reservation is already terminal")

    expected_task = str(owner.get("task") or "").strip()
    if task is not None and expected_task and not _reservation_task_matches(expected_task, task):
        raise ValueError("supervised run task does not match its reservation")
    if str(owner.get("agent") or agent) != agent:
        raise ValueError("supervised run agent does not match its reservation")
    expected_model = owner.get("model")
    if (str(expected_model).strip() if expected_model is not None else None) != (model.strip() if isinstance(model, str) else model):
        raise ValueError("supervised run model does not match its reservation")
    expected_roles = owner.get("role_configs")
    expected_roles = expected_roles if isinstance(expected_roles, dict) and expected_roles else None
    if expected_roles != role_configs:
        # Task 234 D2: a transient config drift around the 2026-09-23 23:53
        # cutover made this failure mode look like a bare "status 2" exit.
        # Diagnosing it required reading the reservation off disk by hand, so
        # the message now carries both sides: the role configuration the
        # reservation stores (expected) and the one the worker recomputed from
        # its arguments (actual).  Bounded so an oversized record cannot flood
        # the worker log.
        raise ValueError(
            "supervised run role configuration does not match its reservation "
            f"(expected/reservation-stored: {_format_role_configs(expected_roles)}; "
            f"actual/recomputed: {_format_role_configs(role_configs)})"
        )
    try:
        reserved_rounds = int(owner.get("max_rounds", max_rounds))
    except (TypeError, ValueError) as exc:
        raise ValueError("supervised run reservation has invalid max_rounds") from exc
    if reserved_rounds != max_rounds:
        raise ValueError("supervised run max_rounds does not match its reservation")
    if workspace is not None and owner.get("workspace"):
        try:
            requested_workspace = Path(workspace).expanduser().resolve(strict=False)
            reserved_workspace = Path(str(owner["workspace"])).expanduser().resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise ValueError("supervised run workspace is invalid") from exc
        if requested_workspace != reserved_workspace:
            raise ValueError("supervised run workspace does not match its reservation")
    return candidate, run_dir


def _claim_supervised_owner(run_id: str, run_dir: Path) -> None:
    """Claim the pre-Popen reservation as soon as the worker starts."""

    control = run_dir / "control"
    owner_path = control / "owner.json"
    value = _read_supervised_record(
        owner_path,
        unavailable_message="supervised run owner metadata is unavailable",
        invalid_message="supervised run owner metadata is unavailable",
        too_large_message="supervised run owner metadata is too large",
    )
    if str(value.get("run_id") or "") != run_id:
        raise ValueError("supervised run owner metadata is invalid")
    try:
        existing_pid = int(value.get("pid", 0) or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("supervised run owner pid is invalid") from exc
    if existing_pid not in {0, os.getpid()}:
        raise ValueError("supervised run owner belongs to another process")
    if existing_pid == os.getpid():
        return
    try:
        parent_pid = int(value.get("supervisor_pid", 0) or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("supervised run parent pid is invalid") from exc
    if parent_pid != os.getppid():
        raise ValueError("supervised run parent does not match its reservation")
    from .supervisor.control_bus import ControlBus

    ControlBus(run_dir).write_owner({
        **value,
        "state": "running",
        "pid": os.getpid(),
        "pgid": os.getpid(),
        "signal_mode": "pgid",
    })


def _fallback_hint(role: str, suffix: str) -> str:
    parent = _ROLE_PARENTS[role]
    chain = ([_flag(parent, suffix)] if parent else []) + [f"--{suffix}"]
    return ", then ".join(chain)


def main(argv: list[str] | None = None) -> int:
    # Root logging is configured nowhere else today, so only WARNING+ reached
    # stderr via the handler of last resort. Configure it once: level from
    # LH_HARNESS_LOG_LEVEL (default INFO), then ship to Seq when SEQ_URL is
    # set - a no-op otherwise, exactly like the fleet reporter.
    import logging

    from .seq_logging import _parse_min_level, install_seq_logging

    logging.basicConfig(
        level=_parse_min_level(os.environ.get("LH_HARNESS_LOG_LEVEL")),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    install_seq_logging()

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv[:1] == ["web"]:
        # Embedded settings store: DB values win over the environment, so they
        # must be in place before anything (argparse defaults included) reads
        # LH_HARNESS_WEB_TOKEN or other settings.
        from .settings_store import apply_startup_settings

        apply_startup_settings()
    run_defaults: dict[str, object] = {}
    config_error: ProjectConfigError | None = None
    if raw_argv[:1] == ["run"]:
        try:
            run_defaults = load_run_defaults()
        except ProjectConfigError as exc:
            config_error = exc

    def run_default(name: str, fallback=None):
        return run_defaults.get(name, fallback)

    parser = _CliArgumentParser(
        prog="lh-harness",
        description=f"LongHorizon-Harness {__version__}",
        epilog=_EPILOG,
        formatter_class=_HelpFormatter,
    )
    parser.add_argument("-V", "--version", action="version", version=f"lh-harness {__version__}")
    sub = parser.add_subparsers(dest="command")

    def add_command(name: str, help_text: str) -> argparse.ArgumentParser:
        # Every subcommand repeats the homepage/issues epilog so the links show
        # up no matter which --help the user reaches for.
        return sub.add_parser(
            name,
            help=help_text,
            epilog=_EPILOG,
            formatter_class=_HelpFormatter,
        )

    run_parser = add_command("run", "Run a long-horizon task through role-managed LongHorizon-Harness")
    run_parser.add_argument("--task", required=True, help="Task text or @path")
    run_parser.add_argument(
        "--agent",
        default=run_default("agent", "codex"),
        choices=_AGENT_CHOICES,
        help="Agent implementation for every role.",
    )
    run_parser.add_argument(
        "--model",
        default=run_default("model"),
        help="Model for every role. Defaults to the chosen agent's own default.",
    )
    run_parser.add_argument(
        "--reasoning-effort",
        default=run_default("reasoning_effort"),
        type=_reasoning_effort,
        help=(
            "Reasoning effort for every role, passed through to the agent that "
            "supports it. Defaults to the provider's own setting."
        ),
    )
    for role, _, scope in _ROLE_OPTIONS:
        run_parser.add_argument(
            _flag(role, "agent"),
            default=run_default(f"{role}_agent"),
            choices=_AGENT_CHOICES,
            help=f"Agent implementation for {scope}; defaults to {_fallback_hint(role, 'agent')}.",
        )
        run_parser.add_argument(
            _flag(role, "model"),
            default=run_default(f"{role}_model"),
            help=f"Model for {scope}; defaults to {_fallback_hint(role, 'model')}.",
        )
        run_parser.add_argument(
            _flag(role, "reasoning-effort"),
            dest=f"{role}_reasoning_effort",
            default=run_default(f"{role}_reasoning_effort"),
            type=_reasoning_effort,
            help=(
                f"Reasoning effort for {scope}; defaults to "
                f"{_fallback_hint(role, 'reasoning-effort')}."
            ),
        )
    # Only the local backend is implemented; kept as a flag so existing
    # `--env local` invocations keep working and future backends can slot in.
    run_parser.add_argument(
        "--env",
        default=run_default("env", "local"),
        choices=("local",),
        help="Environment the agent runs in.",
    )
    run_parser.add_argument(
        "--runs-root",
        default=run_default("runs_root", _DEFAULT_RUNS_ROOT),
        help="Base directory holding one isolated subfolder per run.",
    )
    run_parser.add_argument(
        "--run-id",
        default=None,
        help="Unique id for this run. Defaults to a timestamp + short uuid. All run data goes under <runs-root>/<run-id>/.",
    )
    # Reporting slice B: queue provenance stamped onto every LLM request's
    # LiteLLM metadata (run_id/queue_id/trio/role/round) so Langfuse-side
    # reporting can group usage by trio and role. Set by the supervisor for
    # queue-triggered launches; direct launches leave them unset.
    run_parser.add_argument(
        "--queue-id",
        default=None,
        help="Internal: queue entry id this run was launched from (stamped onto LLM request metadata).",
    )
    run_parser.add_argument(
        "--trio",
        default=None,
        help="Internal: queue trio name this run was launched from (stamped onto LLM request metadata).",
    )
    run_parser.add_argument(
        "--workspace",
        default=run_default("workspace"),
        help="Override the working directory the agents operate in. Defaults to the directory lh-harness was started from.",
    )
    run_parser.add_argument(
        "--harness-dir",
        default=run_default("harness_dir"),
        help="Override the harness state directory. Defaults to <runs-root>/<run-id>/harness.",
    )
    run_parser.add_argument(
        "--log-dir",
        default=run_default("log_dir"),
        help="Override the log directory. Defaults to <runs-root>/<run-id>/lh_harness.",
    )
    # Credentials are handed to the agent CLI as its own env vars; each adapter
    # maps them to its backend (ANTHROPIC_* for claude_code, OPENAI_* plus a
    # provider override for codex, or DEEPSEEK_* for deepseek_harness).
    run_parser.add_argument(
        "--api-key",
        help="LLM API key for the agent CLI. Omit to reuse its existing login or environment.",
    )
    run_parser.add_argument(
        "--base-url",
        default=run_default("base_url"),
        help="Provider endpoint for the agent CLI. The trailing `/v1` is normalized when required by the backend.",
    )
    run_parser.add_argument(
        "--base-check",
        default=run_default("base_check"),
        help="Optional base commit or branch guard recorded with the run for queue-triggered launches.",
    )
    run_parser.add_argument(
        "--workspace-base-mode",
        default=None,
        choices=WORKSPACE_BASE_MODES,
        help="Internal: the mode the prelaunch workspace guard chose for this run "
        "(task 201); recorded in the round-zero workspace record. Set by the "
        "supervisor for queue-triggered launches. 'not-a-repo' (task 252) is a "
        "legitimate non-git workspace: the worker runs in place with no branch "
        "work — no default-branch lookup, no branch cut, no push.",
    )
    run_parser.add_argument(
        "--prompt-language",
        choices=("en", "zh"),
        default=run_default("prompt_language", "en"),
        help="Language for manager/executor/auditor prompts.",
    )
    # One entry per agent, each in that agent's own format: no translation.
    run_parser.add_argument(
        "--claude-mcp-config",
        default=run_default("claude_mcp_config"),
        help="MCP config for Claude Code, in its own `.mcp.json` format. Overrides the installed "
        "computer-use plugin, which is loaded automatically otherwise.",
    )
    run_parser.add_argument(
        "--codex-mcp-config",
        default=run_default("codex_mcp_config"),
        help="MCP config for Codex, a TOML file holding `[mcp_servers.<name>]` tables. Overrides "
        "the installed computer-use plugin, which is loaded automatically otherwise.",
    )
    run_parser.add_argument(
        "--mcp-profile",
        default=run_default("mcp_profile"),
        help="MCP profile for every role; overrides config and web defaults.",
    )
    for role, _, scope in _ROLE_OPTIONS:
        run_parser.add_argument(
            _flag(role, "mcp-profile"),
            dest=f"{role}_mcp_profile",
            default=run_default(f"{role}_mcp_profile"),
            help=f"MCP profile for {scope}; defaults to {_fallback_hint(role, 'mcp-profile')}.",
        )
    run_parser.add_argument(
        "--mcp-add-dir",
        action="append",
        default=None,
        help="Extra directory to expose to the agent. May be repeated.",
    )
    run_parser.add_argument(
        "--guard-exclude-path",
        action="append",
        # Repeatable options must default to None and be filled in after
        # parsing (see _apply_repeatable_defaults): argparse appends to whatever
        # default it is given, so a project-config list would be extended by the
        # command line instead of replaced by it.
        default=None,
        help=(
            "Volatile workspace path the auditor read-only guard skips while "
            "snapshotting (build outputs and similar churn). Relative paths "
            "resolve against the workspace; agents may still read them. "
            "Replaces run.guard_exclude_paths from the project config. "
            "May be repeated."
        ),
    )
    run_parser.add_argument(
        "--max-rounds",
        type=_max_rounds,
        default=run_default("max_rounds"),
        help=f"Maximum number of manage-execute-audit rounds (1-{MAX_ROUNDS}). If omitted, uses {_DEFAULT_MAX_ROUNDS}.",
    )
    for role, timeout in _BUDGET_OPTIONS:
        scope = _ROLE_SCOPES[role]
        run_parser.add_argument(
            _flag(role, "timeout"),
            type=_positive_int,
            default=run_default(f"{role}_timeout", timeout),
            help=f"Per-episode timeout in seconds for {scope}.",
        )
    # Character limit overrides
    run_parser.add_argument(
        "--auditor-output-chars",
        type=_positive_int,
        default=None,
        help="Maximum characters for auditor output (default: 24000)",
    )
    run_parser.add_argument(
        "--role-verified-context-chars",
        type=_positive_int,
        default=None,
        help="Maximum characters for role-verified context (default: 60000)",
    )
    run_parser.add_argument(
        "--role-history-chars",
        type=_positive_int,
        default=None,
        help="Maximum characters for role history (default: 100000)",
    )

    run_parser.add_argument(
        "--dashboard",
        action=argparse.BooleanOptionalAction,
        default=run_default("dashboard", True),
        help="Launch the web dashboard in the background for live monitoring and human approval.",
    )
    run_parser.add_argument(
        "--dashboard-port",
        type=_port,
        default=run_default("dashboard_port", 0),
        help="Dashboard port; 0 lets the OS pick a free one.",
    )
    run_parser.add_argument(
        "--dashboard-host",
        default="127.0.0.1",
        help="Dashboard bind host (default: 127.0.0.1).",
    )
    run_parser.add_argument(
        "--dashboard-no-open",
        action="store_true",
        help="Do not open the dashboard URL in a browser.",
    )
    run_parser.add_argument(
        "--dashboard-auth-token",
        default=os.environ.get("LH_HARNESS_WEB_TOKEN"),
        help="Bearer token when binding the live dashboard beyond localhost.",
    )
    run_parser.add_argument(
        "--keep-dashboard",
        action="store_true",
        help="Keep the dashboard alive after any run; Dashboard Stop/Abort already keeps it alive.",
    )
    run_parser.add_argument(
        "--supervised",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    run_parser.add_argument(
        "--resume",
        action="store_true",
        help=argparse.SUPPRESS,
    )

    dash_parser = add_command(
        "dashboard",
        "Serve the Web workbench",
    )
    dash_parser.add_argument(
        "--runs-root",
        default=_DEFAULT_RUNS_ROOT,
        help="Base directory holding runs; the UI lists all runs and lets you switch between them.",
    )
    dash_parser.add_argument(
        "--log-dir",
        default=None,
        help="Pin one run's log directory instead of browsing --runs-root.",
    )
    dash_parser.add_argument(
        "--workspace-root",
        default=".",
        help="Default workspace for runs created from the Web workbench (default: current directory).",
    )
    dash_parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    dash_parser.add_argument("--port", type=_port, default=8799, help="Dashboard port; 0 lets the OS pick a free one.")
    dash_parser.add_argument("--no-open", action="store_true", help="Do not open the dashboard URL in a browser.")
    dash_parser.add_argument(
        "--auth-token",
        default=os.environ.get("LH_HARNESS_WEB_TOKEN"),
        help="Bearer token for remote dashboard/API access (also LH_HARNESS_WEB_TOKEN).",
    )

    web_parser = add_command("web", "Serve the FastAPI Web control API")
    web_parser.add_argument("--runs-root", default=_DEFAULT_RUNS_ROOT, help="Base directory holding runs.")
    web_parser.add_argument(
        "--workspace-root",
        default=".",
        help="Default workspace for runs created from the Web workbench (default: current directory).",
    )
    web_parser.add_argument("--log-dir", default=None, help="Pin one run's log directory instead of browsing runs.")
    web_parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    web_parser.add_argument("--port", type=_port, default=8799, help="API port; 0 lets the OS pick a free one.")
    web_parser.add_argument("--no-open", action="store_true", help="Do not open the API URL in a browser.")
    web_parser.add_argument(
        "--auth-token",
        default=os.environ.get("LH_HARNESS_WEB_TOKEN"),
        help="Bearer token for remote/API access (also LH_HARNESS_WEB_TOKEN).",
    )

    settings_parser = add_command("settings", "Manage the embedded settings store (import, list)")
    settings_actions = settings_parser.add_subparsers(dest="settings_command")
    settings_import = settings_actions.add_parser(
        "import",
        help="One-shot import of NAME=value lines from an env file (prints names only)",
        epilog=_EPILOG,
        formatter_class=_HelpFormatter,
    )
    settings_import.add_argument("--env-file", required=True, help="Path of the env file to import.")
    settings_import.add_argument("--actor", default="import", help="Name recorded in the audit log.")
    settings_actions.add_parser(
        "list",
        help="List stored settings (names and metadata; never secret values)",
        epilog=_EPILOG,
        formatter_class=_HelpFormatter,
    )

    add_command("doctor", "Check the local environment and report computer-use plugin state")

    plugin_parser = add_command("plugin", "Install or remove computer-use plugins")
    plugin_actions = plugin_parser.add_subparsers(dest="plugin_command")
    for action, help_text in (
        ("list", "Show the available computer-use plugins and their install state"),
        ("install", "Install a computer-use plugin and register it with an agent"),
        ("uninstall", "Remove a computer-use plugin"),
    ):
        sub_parser = plugin_actions.add_parser(
            action,
            help=help_text,
            epilog=_EPILOG,
            formatter_class=_HelpFormatter,
        )
        if action == "list":
            continue
        sub_parser.add_argument(
            "name",
            choices=_PLUGIN_CHOICES,
            help="Plugin to set up. Run `lh-harness plugin list` for what each one provides.",
        )
        if action == "install":
            sub_parser.add_argument(
                "--agent",
                action="append",
                choices=_MCP_AGENT_CHOICES,
                default=None,
                help="Agent to register the plugin with. May be repeated; defaults to every supported agent.",
            )
            sub_parser.add_argument(
                "--no-activate",
                action="store_true",
                help="Skip the plugin's consent and OS-permission commands (they need a desktop session).",
            )

    init_parser = add_command("init", "Generate ./.lh-harness/config.toml for this project")
    init_parser.add_argument(
        "--force",
        action="store_true",
        help="Replace an existing project configuration file.",
    )

    add_command("check-update", "Check PyPI for a newer LongHorizon-Harness release")

    verify_parser = add_command(
        "verify-pr",
        "Independently read a pull request and confirm or refute a reviewed head sha (read-only)",
    )
    verify_parser.add_argument(
        "--repo",
        required=True,
        help="Repository slug, e.g. owner/name.",
    )
    verify_parser.add_argument(
        "--number",
        required=True,
        type=int,
        help="Pull request number.",
    )
    verify_parser.add_argument(
        "--reviewed-sha",
        default="",
        help="The head sha the auditor reviewed; a mismatch is REFUTED.",
    )
    verify_parser.add_argument(
        "--json",
        action="store_true",
        help="Print the verification result as one JSON object on stdout.",
    )

    retention_parser = add_command(
        "retention",
        "Run disk-retention sweeps (dry-run by default; --apply to actually move/delete)",
    )
    retention_parser.add_argument(
        "--runs-root",
        default=run_default("runs_root", _DEFAULT_RUNS_ROOT),
        help="Base directory holding harness run folders (default: the same path the web server uses).",
    )
    retention_parser.add_argument(
        "--worktree-dirs",
        nargs="*",
        default=[],
        help="Parent directories of parked work trees. The sweep removes idle trees under each.",
    )
    retention_parser.add_argument(
        "--work-root",
        default=None,
        help=(
            "Node work root whose direct children are run working clones. "
            "The sweep lists (and, only with --apply AND "
            "LH_HARNESS_DISK_WORKSPACE_RETENTION_ENABLED=true, removes) clones whose runs are all terminal "
            "and older than LH_HARNESS_DISK_WORKSPACE_MAX_AGE_HOURS. Skipped when unset."
        ),
    )
    retention_parser.add_argument(
        "--npm-cache",
        default=os.environ.get("LH_HARNESS_NPM_CACHE_DIR"),
        help="Path to the npm cache directory (skipped when unset).",
    )
    retention_parser.add_argument(
        "--pip-cache",
        default=os.environ.get("LH_HARNESS_PIP_CACHE_DIR"),
        help="Path to the pip cache directory (skipped when unset).",
    )
    retention_parser.add_argument(
        "--report",
        default=None,
        help="Write the JSON report to this path (default: <runs-root>/_retention-report.json).",
    )
    retention_parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually move/delete. The default is dry-run; run once, read the report, then re-run with --apply.",
    )

    try:
        args = parser.parse_args(raw_argv)
    except SystemExit:
        # Task 252: a worker whose argv argparse rejects died before any run
        # state existed, so the queue showed "run failed" with no cause.  The
        # subparser (not the top-level parser) holds the message for options
        # parsed under ``run``.  Exit code and stderr output are unchanged.
        message = (
            getattr(run_parser, "_last_error_message", None)
            or getattr(parser, "_last_error_message", None)
        )
        if raw_argv[:1] == ["run"] and message:
            _write_argparse_failure(raw_argv, message, run_defaults)
        raise
    if args.command == "run":
        if config_error is not None:
            parser.error(str(config_error))
        _apply_repeatable_defaults(args, run_defaults)
        # Boolean config fields need an explicit attribute because argparse
        # did not create a flag for them, but downstream agent construction
        # expects a value on `args`.
        if not hasattr(args, "allow_auditor_write_mcp"):
            args.allow_auditor_write_mcp = bool(run_defaults.get("allow_auditor_write_mcp", False))
        if not hasattr(args, "experience"):
            args.experience = bool(run_defaults.get("experience", False))
        if PROJECT_CONFIG_PATH.is_file():
            print(f"Using config: {PROJECT_CONFIG_PATH.resolve()}")
        return _run_command(args)
    if args.command == "dashboard":
        return _dashboard_command(args)
    if args.command == "web":
        return _web_command(args)
    if args.command == "settings":
        if not args.settings_command:
            settings_parser.print_help()
            return 2
        return _settings_command(args)
    if args.command == "doctor":
        return _doctor_command()
    if args.command == "plugin":
        if not args.plugin_command:
            plugin_parser.print_help()
            return 2
        return _plugin_command(args)
    if args.command == "init":
        return _init_command(args)
    if args.command == "check-update":
        return _check_update_command()
    if args.command == "retention":
        return _retention_command(args)
    if args.command == "verify-pr":
        return _verify_pr_command(args)

    parser.print_help()
    return 2


def _settings_command(args: argparse.Namespace) -> int:
    """`lh-harness settings import|list`. Never prints a value."""
    from .settings_store import KEY_ENV, SettingsError, open_from_environment

    try:
        store = open_from_environment()
    except SettingsError as exc:
        print(f"settings store unusable: {exc}", file=sys.stderr)
        return 1
    if store is None:
        print(f"{KEY_ENV} is not set; the settings store needs it (and optionally LH_HARNESS_SETTINGS_DB)", file=sys.stderr)
        return 1
    if args.settings_command == "import":
        try:
            report = store.import_env_file(args.env_file, args.actor)
        except OSError as exc:
            print(f"cannot read {args.env_file}: {exc.strerror or exc}", file=sys.stderr)
            return 1
        for item in report:
            print(f"{item['name']}: {item['outcome']}")
        imported = sum(1 for item in report if item["outcome"].startswith("imported"))
        print(f"{imported} imported into {store.path}. Remove the imported values from {args.env_file} after checking the service starts.")
        return 0
    for meta in store.list_metadata():
        kind = "secret" if meta["secret"] else "plain"
        print(f"{meta['name']}: {kind}, {meta['length']} chars, set by {meta['updated_by']} at {meta['updated_at']}")
    return 0


def _doctor_command() -> int:
    from .utils import start_update_check

    update_check = start_update_check(__version__)
    print(f"LongHorizon-Harness doctor ({__version__})")
    print(f"Platform: {platform.platform()}")
    print(f"Homepage: {HOMEPAGE}")
    print(f"Issues:   {ISSUES_URL}")

    failures = 0
    warnings = 0
    python_ok = sys.version_info >= (3, 10)
    _doctor_line(
        "OK" if python_ok else "FAIL",
        "Python",
        f"{platform.python_version()} ({sys.executable})",
    )
    if not python_ok:
        failures += 1

    if PROJECT_CONFIG_PATH.is_file():
        try:
            defaults = load_run_defaults()
        except ProjectConfigError as exc:
            _doctor_line("FAIL", "Project config", str(exc))
            failures += 1
        else:
            _doctor_line(
                "OK",
                "Project config",
                f"{PROJECT_CONFIG_PATH.resolve()} ({len(defaults)} configured default(s))",
            )
    else:
        _doctor_line("SKIP", "Project config", f"{PROJECT_CONFIG_PATH} does not exist")

    from .agent_registry import AGENT_IDS, agent_spec, probe_agents, reasoning_choices

    # `_AGENTS` stays literal so `--help` needs no registry import; this keeps
    # the two from drifting apart silently.
    if _AGENT_CHOICES != AGENT_IDS:
        _doctor_line(
            "FAIL",
            "Agent registry",
            f"CLI choices {list(_AGENT_CHOICES)} disagree with the registry {list(AGENT_IDS)}",
        )
        failures += 1

    found_agents: dict[str, str] = {}
    probes = probe_agents()
    for name, binary, _ in _AGENTS:
        probe = probes.get(name)
        if probe is None or probe.availability == "missing":
            _doctor_line("WARN", name, probe.problem if probe else f"`{binary}` was not found")
            warnings += 1
            continue
        if probe.availability == "found_but_broken":
            # On PATH but not runnable is worse than absent: it silently breaks
            # every run, so it is a failure rather than a warning.
            _doctor_line("FAIL", name, probe.problem)
            failures += 1
            continue
        found_agents[name] = probe.binary
        spec = agent_spec(name)
        choices = reasoning_choices(spec, probe)
        effort = f"; effort: {', '.join(choices)}" if choices else "; no effort switch"
        _doctor_line("OK", name, f"{probe.version} ({probe.binary}){effort}")

    if not found_agents:
        _doctor_line(
            "FAIL",
            "Agent runtime",
            "install Claude Code, Codex CLI, OpenCode, or DeepSeek Harness and add it to PATH",
        )
        failures += 1

    warnings += _doctor_node_toolchain()

    warnings += _doctor_plugin_state(codex_path=found_agents.get("codex"))

    update_result = update_check.result(timeout=3.0)
    update_warning = _report_update_result(update_result)
    warnings += int(update_warning)

    if failures:
        summary = f"{failures} required check(s) failed"
    elif warnings:
        summary = f"ready with {warnings} warning(s)"
    else:
        summary = "ready"
    print(f"Doctor result: {summary}")
    return 0 if failures == 0 else 1


def _doctor_line(status: str, label: str, detail: str) -> None:
    print(f"[{status:<4}] {label}: {detail}")


_MIN_NODE_MAJOR = 20


def _doctor_node_toolchain() -> int:
    """Report the Node/npm toolchain used by npm plugins."""
    from .plugins import node_version, npm_binary, npm_version

    warnings = 0
    npm = npm_binary()
    if not npm:
        _doctor_line(
            "WARN",
            "npm",
            "not found on PATH; `lh-harness plugin install` needs Node.js 20+ (https://nodejs.org)",
        )
        warnings += 1
    else:
        _doctor_line("OK", "npm", f"{npm_version() or 'unknown version'} ({npm})")

    node = node_version()
    if not node:
        _doctor_line(
            "WARN",
            "Node.js",
            "`node --version` was unreadable; npm plugins need Node.js 20+",
        )
        return warnings + 1
    major_match = re.match(r"(\d+)", node)
    major = int(major_match.group(1)) if major_match else 0
    if major >= _MIN_NODE_MAJOR:
        _doctor_line("OK", "Node.js", node)
    else:
        _doctor_line(
            "WARN",
            "Node.js",
            f"{node} is older than {_MIN_NODE_MAJOR}; npm plugins may fail",
        )
        warnings += 1
    return warnings


def _doctor_plugin_state(*, codex_path: str | None) -> int:
    """Report each computer-use plugin's state, in `plugin list` order."""
    from .plugins import (
        COMMUNITY_PLUGINS,
        COMPUTER_USE_PLUGIN_ID,
        PluginError,
        codex_gui_grants,
        community_plugin_activation,
        community_plugin_state,
        get_codex_plugin_state,
        global_registrations,
        npm_binary,
    )

    hint = "run `lh-harness plugin install {name}`"
    warnings = 0

    if not codex_path:
        _doctor_line("SKIP", _CODEX_GUI_PLUGIN, "skipped while the Codex CLI is unusable")
    else:
        try:
            state = get_codex_plugin_state(COMPUTER_USE_PLUGIN_ID, codex_binary=codex_path)
        except PluginError as exc:
            _doctor_line("WARN", _CODEX_GUI_PLUGIN, str(exc))
            warnings += 1
        else:
            version = f" {state.version}" if state.version else ""
            if state.ready:
                _doctor_line("OK", _CODEX_GUI_PLUGIN, f"{state.plugin_id}{version} is enabled")
                _doctor_line("NOTE", f"{_CODEX_GUI_PLUGIN} grants", codex_gui_grants())
            elif state.available:
                detail = "installed but disabled" if state.installed else "not installed"
                _doctor_line(
                    "SKIP",
                    _CODEX_GUI_PLUGIN,
                    f"{state.plugin_id} is {detail}; " + hint.format(name=_CODEX_GUI_PLUGIN),
                )
            else:
                _doctor_line(
                    "WARN", _CODEX_GUI_PLUGIN, f"{state.plugin_id} is unavailable; update Codex CLI"
                )
                warnings += 1

    if not npm_binary():
        for plugin in COMMUNITY_PLUGINS:
            _doctor_line("SKIP", plugin.plugin_id, "state unknown while npm is missing")
        return warnings

    for plugin in COMMUNITY_PLUGINS:
        if not plugin.supports_platform(sys.platform):
            _doctor_line("SKIP", plugin.plugin_id, f"does not support {sys.platform}")
            continue
        try:
            state = community_plugin_state(plugin)
        except PluginError as exc:
            _doctor_line("WARN", plugin.plugin_id, str(exc))
            warnings += 1
            continue
        if not state.installed:
            _doctor_line(
                "SKIP", plugin.plugin_id, "not installed; " + hint.format(name=plugin.plugin_id)
            )
            continue
        _doctor_line("OK", plugin.plugin_id, f"{plugin.package} {state.version}".strip())
        ready, detail = community_plugin_activation(plugin)
        if ready is False:
            _doctor_line("WARN", f"{plugin.plugin_id} grants", detail)
            warnings += 1
        elif ready:
            _doctor_line("OK", f"{plugin.plugin_id} grants", detail)
        leftovers = global_registrations(plugin)
        if leftovers:
            _doctor_line(
                "WARN",
                f"{plugin.plugin_id} scope",
                f"also registered globally in {', '.join(sorted(set(leftovers)))}; "
                "the harness loads it per run, so remove the global entry to keep GUI "
                "control out of unrelated sessions",
            )
            warnings += 1
    return warnings + _doctor_active_plugins()


def _doctor_active_plugins() -> int:
    """Report which plugin each agent will load, following the priority order."""
    from .plugins import PluginError, active_plugin_for_agent

    warnings = 0
    for agent in _MCP_AGENT_CHOICES:
        try:
            active = active_plugin_for_agent(agent)
        except PluginError as exc:
            _doctor_line("WARN", f"Computer use ({agent})", str(exc))
            warnings += 1
            continue
        if active is None:
            _doctor_line(
                "SKIP",
                f"Computer use ({agent})",
                "no plugin installed; GUI subtasks will have no computer-use server",
            )
            continue
        plugin_id, config = active
        _doctor_line(
            "OK",
            f"Computer use ({agent})",
            f"{plugin_id} ({config or 'loaded natively by the agent'})",
        )
    return warnings


def _plugin_command(args: argparse.Namespace) -> int:
    from .plugins import PluginError, community_plugin_ids

    assert set(_PLUGIN_CHOICES) == {_CODEX_GUI_PLUGIN, *community_plugin_ids()}, (
        "CLI plugin choices are stale"
    )

    if args.plugin_command == "list":
        return _plugin_list_command()
    try:
        if args.name == _CODEX_GUI_PLUGIN:
            return _codex_gui_plugin_command(args)
        return _community_plugin_command(args)
    except PluginError as exc:
        _doctor_line("FAIL", args.name, str(exc))
        return 1


def _plugin_list_command() -> int:
    from .plugins import (
        COMMUNITY_PLUGINS,
        COMPUTER_USE_PLUGIN_ID,
        PLUGIN_PRIORITY,
        PluginError,
        active_plugin_for_agent,
        codex_gui_grants,
        community_plugin_activation,
        community_plugin_state,
        get_codex_plugin_state,
        npm_binary,
        plugins_root,
    )

    def entry(name: str, summary: str, fields: dict[str, str]) -> None:
        print(f"\n{name}")
        print(f"  {summary}")
        width = max(len(key) for key in fields)
        for key, value in fields.items():
            print(f"  {key.ljust(width)} : {value}")

    print(f"Priority when several are installed: {' > '.join(PLUGIN_PRIORITY)}")
    print(f"Generated MCP configs live under {plugins_root()}")
    for agent in _MCP_AGENT_CHOICES:
        try:
            active = active_plugin_for_agent(agent)
        except PluginError as exc:
            print(f"Active for {agent}: unknown ({exc})")
            continue
        print(f"Active for {agent}: {active[0] if active else 'none installed'}")

    codex_cli = probe_agent_cli("codex")
    if not codex_cli.found:
        codex_state = "unknown (Codex CLI is not installed)"
    elif not codex_cli.usable:
        codex_state = f"unknown ({codex_cli.problem})"
    else:
        try:
            official = get_codex_plugin_state(COMPUTER_USE_PLUGIN_ID, codex_binary=codex_cli.path)
        except PluginError as exc:
            codex_state = f"unknown ({exc})"
        else:
            if official.ready:
                codex_state = f"installed and enabled {official.version}".strip()
            elif official.installed:
                codex_state = "installed but disabled"
            elif official.available:
                codex_state = "not installed"
            else:
                codex_state = f"not offered by this Codex build on {sys.platform}"
    entry(
        _CODEX_GUI_PLUGIN,
        "Official Codex Computer Use plugin, bundled with the Codex CLI.",
        {
            "source": f"codex plugin ({COMPUTER_USE_PLUGIN_ID})",
            "agents": "codex",
            "platforms": "whatever your Codex build offers",
            "grants": codex_gui_grants(),
            "homepage": "https://github.com/openai/codex",
            "state": codex_state,
        },
    )

    npm_missing = not npm_binary()
    for plugin in COMMUNITY_PLUGINS:
        grants = "not checked"
        if npm_missing:
            state = "unknown (npm is not on PATH; needs Node.js 20 or later)"
        else:
            try:
                package_state = community_plugin_state(plugin)
            except PluginError as exc:
                state = f"unknown ({exc})"
            else:
                state = (
                    f"installed {package_state.version}".strip()
                    if package_state.installed
                    else "not installed"
                )
                if package_state.installed:
                    ready, detail = community_plugin_activation(plugin)
                    prefix = {True: "granted", False: "MISSING", None: "unknown"}[ready]
                    grants = f"{prefix}: {detail}"
        platforms = ", ".join(sorted(plugin.platforms))
        if not plugin.supports_platform(sys.platform):
            platforms += f" (not {sys.platform})"
        entry(
            plugin.plugin_id,
            plugin.summary,
            {
                "source": f"npm ({plugin.package})",
                "agents": ", ".join(sorted(plugin.agents)),
                "platforms": platforms,
                "grants": grants,
                "homepage": plugin.homepage,
                "state": state,
            },
        )
    return 0


def _codex_gui_plugin_command(args: argparse.Namespace) -> int:
    from .plugins import install_computer_use_plugin, uninstall_computer_use_plugin

    codex = probe_agent_cli("codex")
    if not codex.found:
        _doctor_line("FAIL", _CODEX_GUI_PLUGIN, "Codex CLI is required; install it and retry")
        return 1
    if not codex.usable:
        _doctor_line("FAIL", _CODEX_GUI_PLUGIN, codex.problem)
        return 1
    codex_path = codex.path
    if args.plugin_command == "install" and args.agent and set(args.agent) - {"codex"}:
        _doctor_line("FAIL", _CODEX_GUI_PLUGIN, "this plugin only supports --agent codex")
        return 1

    def report(status: str, message: str) -> None:
        _doctor_line(status.upper(), _CODEX_GUI_PLUGIN, message)

    if args.plugin_command == "install":
        state = install_computer_use_plugin(
            codex_binary=codex_path, on_status=report, activate=not args.no_activate
        )
        version = f" {state.version}" if state.version else ""
        report("ok", f"{state.plugin_id}{version} is installed and enabled")
    else:
        state = uninstall_computer_use_plugin(codex_binary=codex_path, on_status=report)
        report("ok", f"{state.plugin_id} is not installed")
    return 0


def _community_plugin_command(args: argparse.Namespace) -> int:
    from .plugins import (
        get_community_plugin,
        install_community_plugin,
        node_version,
        uninstall_community_plugin,
    )

    plugin = get_community_plugin(args.name)

    def report(status: str, message: str) -> None:
        _doctor_line(status.upper(), plugin.plugin_id, message)

    if args.plugin_command != "install":
        uninstall_community_plugin(plugin, on_status=report)
        return 0

    requested = args.agent or sorted(plugin.agents)
    explicit = bool(args.agent)
    agents: list[str] = []
    missing: list[tuple[str, str]] = []
    for agent in requested:
        binary = next(b for n, b, _ in _AGENTS if n == agent)
        cli = probe_agent_cli(binary)
        if cli.usable:
            agents.append(agent)
        else:
            missing.append((agent, cli.problem))
    for agent, problem in missing:
        # Writing config for an agent that cannot run would produce a plugin
        # nothing reads. Only an explicit --agent makes this an error.
        level = "FAIL" if explicit else "SKIP"
        suffix = "" if explicit else "; skipped"
        _doctor_line(level, f"Agent ({agent})", f"{problem}{suffix}")
    if explicit and missing:
        return 1
    if not agents:
        _doctor_line("FAIL", "Agent", "install Claude Code or Codex CLI, then retry")
        return 1

    print(f"Installing {plugin.plugin_id} for: {', '.join(agents)}")
    if not node_version():
        _doctor_line("WARN", "Node.js", "could not read `node --version`; the plugin may not run")
    install_community_plugin(
        plugin,
        agents=agents,
        on_status=report,
        activate=not args.no_activate,
    )
    return 0


def _init_command(args: argparse.Namespace) -> int:
    try:
        path = create_project_config(force=args.force)
    except FileExistsError as exc:
        print(f"Config already exists: {Path(exc.args[0]).resolve()}", file=sys.stderr)
        print("Use `lh-harness init --force` to replace it.", file=sys.stderr)
        return 1
    print(f"Created config: {path.resolve()}")
    return 0


def _check_update_command() -> int:
    from .utils import check_for_update

    result = check_for_update(__version__)
    _report_update_result(result)
    return 1 if result.status == "failed" else 0


def _verify_pr_command(args: argparse.Namespace) -> int:
    """`lh-harness verify-pr`. An independent, read-only PR read.

    This is the auditor's reach into the outside world.  It uses the
    auditor's OWN fine-grained read-only token, issues GET requests only, and
    prints a verdict that is one of confirmed / refuted / unverifiable.

    Two deterministic bounds wrap the read, both failing closed:

    *   a presence-only preflight: when the verifier's own token is absent
        or unsuitable, the result is unverifiable with reason
        ``pr_verifier_unavailable`` -- no token value is read into output,
        no credential is probed, and no live PR call is made;
    *   an episode-scoped verification-step budget (the initial evidence
        pass plus at most two additional passes): each invocation consumes
        exactly one structured step, and exhaustion yields unverifiable with
        reason ``verification_budget_exhausted`` before the episode cap.

    Exit code 0 means CONFIRMED.  Anything else -- a refutation, an
    unverifiable read, an unavailable verifier, or budget exhaustion --
    exits non-zero, because an auditor that could not confirm the evidence
    has no basis to call the claim true.
    """

    import json as _json

    from .auditor_verify import (
        AUDITOR_GITHUB_TOKEN_ENV,
        VERDICT_CONFIRMED,
        AuditorCredentialError,
        ReadOnlyGitHubClient,
        consume_verification_step,
        pr_verifier_unavailable_result,
        resolve_auditor_credential,
        verification_budget_exhausted_result,
        verify_pull_request,
    )

    # Fail-closed preflight (before the episode cap, before any network
    # read): the task requires PR verification, and this command is the
    # verifier's only reach -- so if the verifier or its token is absent the
    # conclusion is the canonical unverifiable / pr_verifier_unavailable.
    # Presence check only: the token VALUE is never read into output, no
    # credential is probed, and no live PR call is made.
    try:
        credential = resolve_auditor_credential()
    except AuditorCredentialError as exc:
        # The message names variables only; it never contains a token value.
        result = pr_verifier_unavailable_result(
            reviewed_sha=args.reviewed_sha, detail=str(exc)
        )
        exit_code = 2
    else:
        if not credential.present:
            result = pr_verifier_unavailable_result(
                reviewed_sha=args.reviewed_sha,
                detail=f"{AUDITOR_GITHUB_TOKEN_ENV} is not set",
            )
            exit_code = 2
        else:
            # The structured verifier boundary: each invocation consumes
            # exactly one episode-scoped verification step.  Exhaustion is
            # unverifiable / verification_budget_exhausted -- never a pass.
            step = consume_verification_step()
            if not step.granted:
                result = verification_budget_exhausted_result(
                    step, reviewed_sha=args.reviewed_sha
                )
                exit_code = 1
            else:
                client = ReadOnlyGitHubClient(token=credential.token)
                result = verify_pull_request(
                    client,
                    repo=args.repo,
                    number=args.number,
                    reviewed_sha=args.reviewed_sha,
                )
                exit_code = 0 if result.verdict == VERDICT_CONFIRMED else 1

    if args.json:
        print(
            _json.dumps(
                {
                    "verdict": result.verdict,
                    "reason": result.reason,
                    "reviewed_sha": result.reviewed_sha,
                    "observed_sha": result.observed_sha or "",
                    "blocks_delivery": result.blocks_delivery,
                    "repo": args.repo,
                    "number": args.number,
                },
                ensure_ascii=False,
            )
        )
    else:
        print(result.summary())

    return exit_code


def _report_update_result(result: UpdateCheckResult | None) -> bool:
    from .utils import PYPI_PROJECT_URL

    if result is None or result.status == "failed":
        _doctor_line(
            "WARN",
            "Update",
            f"automatic update check failed; check manually: {PYPI_PROJECT_URL}",
        )
        return True
    if result.status == "update_available":
        _doctor_line(
            "WARN",
            "Update",
            f"{result.latest_version} is available (installed: {result.current_version}); {PYPI_PROJECT_URL}",
        )
        return True
    _doctor_line("OK", "Update", f"{result.current_version} is the latest version")
    return False


def _load_web_server_runner():
    """Import the Web server, keeping the cost off CLI-only invocations."""

    from .webapi.server import run_web_server

    # server.py imports Uvicorn lazily. Check it before opening the browser so
    # a broken install cannot send the user to a dead endpoint.
    __import__("uvicorn")
    return run_web_server


def _broken_install_message(exc: ImportError) -> str:
    return (
        "Web dependencies are missing from this installation. "
        "Reinstall with `pip install --force-reinstall lh-harness`. "
        f"({exc})"
    )


def _dashboard_command(args: argparse.Namespace) -> int:
    """Run the React/FastAPI workbench."""

    try:
        run_web_server = _load_web_server_runner()
    except ImportError as exc:
        print(_broken_install_message(exc), file=sys.stderr)
        return 2
    return _serve_web_workbench(args, run_web_server)


def _web_command(args: argparse.Namespace) -> int:
    """Run the FastAPI/WebSocket control plane in the foreground."""

    try:
        run_web_server = _load_web_server_runner()
    except ImportError as exc:
        print(_broken_install_message(exc), file=sys.stderr)
        return 2
    return _serve_web_workbench(args, run_web_server)


def _serve_web_workbench(args: argparse.Namespace, run_web_server) -> int:
    """Apply shared CLI policy and run the Web workbench in the foreground."""

    if args.host not in {"127.0.0.1", "localhost", "::1"} and not args.auth_token:
        print(
            "Refusing remote Web control API without --auth-token or "
            "LH_HARNESS_WEB_TOKEN.",
            file=sys.stderr,
        )
        return 2
    url = f"http://127.0.0.1:{args.port}/" if args.host in {"0.0.0.0", "::"} else f"http://{args.host}:{args.port}/"
    if not args.no_open and args.port:
        # ``run_web_server`` blocks in Uvicorn. Open from a waiter thread, but
        # only after the root page actually responds; opening before bind/start
        # races the browser into a connection-error page on slower machines.
        threading.Thread(
            target=_open_browser_when_ready,
            args=(url,),
            name="lh-harness-browser-opener",
            daemon=True,
        ).start()
    elif not args.no_open:
        print("API port is assigned by the OS; automatic browser opening is disabled until the port is known.")
    try:
        return run_web_server(
            runs_root=args.runs_root,
            log_dir=args.log_dir,
            host=args.host,
            port=args.port,
            workspace_root=args.workspace_root,
            auth_token=args.auth_token,
        )
    except (KeyboardInterrupt, ValueError) as exc:
        if isinstance(exc, ValueError):
            print(str(exc), file=sys.stderr)
            return 2
        print("Web API stopped.")
        return 0


def _open_browser(url: str) -> None:
    try:
        opened = webbrowser.open(url, new=2)
        if not opened:
            print(f"Open this URL in a browser: {url}")
    except Exception as exc:  # browser integration must never break a run
        print(f"Could not open browser automatically: {exc}; open {url}", file=sys.stderr)


def _wait_for_dashboard_ready(url: str, *, timeout: float = 10.0, poll_interval: float = 0.05) -> bool:
    """Return only after the Dashboard root page accepts an HTTP request."""

    from urllib.error import HTTPError, URLError
    from urllib.request import urlopen

    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        remaining = max(0.01, deadline - time.monotonic())
        try:
            with urlopen(url, timeout=min(0.5, remaining)) as response:  # noqa: S310 - caller supplies the local Dashboard URL
                if 200 <= int(response.status) < 500:
                    return True
        except HTTPError as exc:
            # Authentication/other client errors still prove the HTTP server
            # is ready; the browser can render the corresponding UI response.
            if 400 <= exc.code < 500:
                return True
        except (OSError, TimeoutError, URLError):
            pass
        time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
    return False


def _open_browser_when_ready(url: str) -> None:
    if _wait_for_dashboard_ready(url):
        _open_browser(url)
        return
    print(f"Dashboard did not become ready in time; open {url} manually.", file=sys.stderr)


def _write_dashboard_endpoint(path: Path, handle: object, *, run_id: str, log_dir: str) -> None:
    """Write best-effort endpoint discovery metadata next to a run."""
    try:
        endpoint = {
            "service": "lh-harness",
            "run_id": run_id,
            "url": str(getattr(handle, "url")),
            "host": str(getattr(handle, "host", "127.0.0.1")),
            "port": int(getattr(handle, "port")),
            "pid": os.getpid(),
            "log_dir": str(Path(log_dir).resolve()),
            "started_at": time.time(),
        }
        _atomic_bytes_write(
            path,
            (json.dumps(endpoint, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )
    except (OSError, TypeError, ValueError) as exc:
        print(f"Warning: could not write dashboard endpoint file: {exc}", file=sys.stderr)


def _finalize_embedded_supervisor(
    supervisor: object | None,
    run_id: str,
    *,
    report: dict[str, object] | None = None,
    returncode: int | None = 0,
    reason: str = "",
) -> None:
    """Best-effort durable owner cleanup for an in-process dashboard.

    Dashboard cleanup must never hide the manager's real result, so startup or
    shutdown errors are reported to stderr while the run itself remains the
    source of truth.
    """

    if supervisor is None:
        return
    try:
        finalize = getattr(supervisor, "finalize_attached_run")
        finalize(run_id, report=report, returncode=returncode, reason=reason)
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
        print(f"Warning: could not finalize embedded dashboard owner: {exc}", file=sys.stderr)


def _should_keep_embedded_dashboard(
    run_dir: Path,
    *,
    explicitly_requested: bool,
    report: dict[str, object] | None,
) -> bool:
    """Separate stopping a run from shutting down its embedded Web server."""

    if explicitly_requested and report is not None:
        return True
    try:
        from .supervisor.control_bus import ControlBus

        requested_action = str(ControlBus(run_dir).read_status().get("requested_action") or "").strip().lower()
    except (OSError, RuntimeError, TypeError, ValueError):
        return False
    return requested_action in {"stop", "abort", "cancel"}


async def _run_with_attached_control(
    worker: Awaitable[dict[str, object]],
    *,
    run_dir: Path,
    enabled: bool,
    poll_interval: float = 0.1,
) -> dict[str, object]:
    """Cancel an embedded Manager task from its durable lifecycle request.

    The FastAPI server runs in a background thread of the same process as the
    Manager. Its Stop/Abort routes therefore persist an intent instead of
    signalling the hosting PID. This watcher crosses that thread boundary via
    the run's ControlBus and performs cancellation in the asyncio event loop.
    """

    manager_task = asyncio.create_task(worker)
    if not enabled:
        return await manager_task

    from .supervisor.control_bus import ControlBus

    bus = ControlBus(run_dir)

    async def watch_control() -> None:
        while not manager_task.done():
            # A stolen-descriptor EBADF must cost one poll, not the whole
            # watcher: if this task dies, stop/abort requests go unheard for
            # the rest of the run and the stored exception resurfaces at
            # shutdown as the process exit status of an otherwise clean run.
            # Only EBADF is recoverable noise; permission, I/O, or filesystem
            # failures would silently blind the watcher to legitimate
            # stop/abort requests, so they propagate.
            try:
                status = bus.read_status()
            except OSError as exc:
                if exc.errno != errno.EBADF:
                    raise
                status = {}
            action = str(status.get("requested_action") or "").strip().lower()
            if action in {"stop", "abort"}:
                manager_task.cancel()
                return
            await asyncio.sleep(poll_interval)

    watcher = asyncio.create_task(watch_control())
    try:
        return await manager_task
    finally:
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass
        except OSError as exc:
            # A stored stolen-descriptor EBADF must not override the outcome
            # of the finished run; any other I/O failure in the watcher is a
            # real problem and keeps propagating.
            if exc.errno != errno.EBADF:
                raise


def _run_command(args: argparse.Namespace) -> int:
    # The agents work in the directory lh-harness was started from, so a task acts
    # on the user's real project by default. Resolve it before touching the disk:
    # every other path below is relative to it.
    if args.workspace:
        workspace = str(Path(args.workspace).expanduser().resolve())
        Path(workspace).mkdir(parents=True, exist_ok=True)
    else:
        workspace = DEFAULT_WORKSPACE_PATH
        if not Path(workspace).is_dir():
            print(
                f"The launch directory no longer exists: {workspace}\n"
                "cd into an existing directory, or pass --workspace.",
                file=sys.stderr,
            )
            return 1

    # ``--resume`` reopens an existing run directory and continues its ledger.
    # Only the supervisor may do that: it is the component that verifies the
    # run is terminal, owns the reservation, and bumps the resume generation.
    # Allowing it standalone would let any caller reattach to another run.
    if getattr(args, "resume", False) and not getattr(args, "supervised", False):
        print("Cannot start run: --resume is only available to supervised workers", file=sys.stderr)
        return 2

    max_rounds = args.max_rounds
    if max_rounds is None:
        max_rounds = _DEFAULT_MAX_ROUNDS
        print(f"--max-rounds was not set; using the default of {max_rounds} rounds.")
    if isinstance(max_rounds, bool) or not isinstance(max_rounds, int) or not 1 <= max_rounds <= MAX_ROUNDS:
        print(f"Cannot start run: max_rounds must be an integer from 1 to {MAX_ROUNDS}", file=sys.stderr)
        return 2

    # Validate the supervisor reservation before opening any task reference.
    # Otherwise a malformed ``--supervised --task=@...`` invocation could make
    # this worker read an arbitrary regular file even though adoption would
    # later be rejected by the owner/status checks.
    pre_adopted: tuple[str, Path] | None = None
    try:
        if getattr(args, "supervised", False):
            pre_adopted = _adopt_supervised_run_dir(
                args.runs_root,
                args.run_id,
                task=None,
                agent=args.agent,
                model=args.model,
                role_configs=_public_role_configs_from_args(args),
                workspace=workspace,
                max_rounds=max_rounds,
            )
            task = _read_supervised_task(args.task, run_dir=pre_adopted[1])
        else:
            task = _read_task(args.task)
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"Cannot start run: {exc}", file=sys.stderr)
        return 2

    # Each run is fully isolated under <runs-root>/<run-id>/ so a new run never
    # mixes with a previous run's tmp/log/workspace data (and the dashboard shows
    # only the current run).
    try:
        if getattr(args, "supervised", False):
            # The supervisor has already reserved this directory and bound its
            # owner PID. Do not call _reserve_run_dir(), which would correctly
            # reject an existing directory for ordinary CLI invocations.
            run_id, run_dir = _adopt_supervised_run_dir(
                args.runs_root,
                args.run_id,
                task=task,
                agent=args.agent,
                model=args.model,
                role_configs=_public_role_configs_from_args(args),
                workspace=workspace,
                max_rounds=max_rounds,
            )
            if pre_adopted is not None and run_id != pre_adopted[0]:
                raise ValueError("supervised run reservation changed during bootstrap")
            _claim_supervised_owner(run_id, run_dir)
        else:
            run_id, run_dir = _reserve_run_dir(args.runs_root, args.run_id)
    except ValueError as exc:
        print(f"Cannot start run: {exc}", file=sys.stderr)
        return 2

    log_dir = str(Path(args.log_dir).expanduser() if args.log_dir else run_dir / "lh_harness")
    if getattr(args, "supervised", False):
        # Supervisor workers always write into their reservation. A hidden flag
        # must not turn into a way to redirect logs/metadata elsewhere.
        try:
            run_root = run_dir.resolve()
            Path(log_dir).expanduser().resolve(strict=False).relative_to(run_root)
        except (OSError, RuntimeError, ValueError):
            print("Cannot start run: supervised log directory escapes the run reservation", file=sys.stderr)
            return 2
    prompt_path = run_dir / "tmp" / "prompts"
    prompt_dir = str(prompt_path)
    harness_dir = (
        str(Path(args.harness_dir).expanduser())
        if args.harness_dir
        else str((run_dir / "harness").resolve())
    )
    try:
        Path(workspace).mkdir(parents=True, exist_ok=True)
        # Logs, prompts, and task scratch space are part of the run boundary.
        # An agent must not be able to redirect any of them through a swapped
        # parent-directory symlink during worker bootstrap.
        _ensure_dir_nofollow(Path(log_dir))
        _ensure_dir_nofollow(prompt_path)
    except OSError as exc:
        print(f"Cannot start run: unsafe run directory layout: {exc}", file=sys.stderr)
        return 2

    # The workspace is the user's own directory, so the run's bookkeeping may sit
    # inside it. Hide those paths from the agents and from the auditor read-only
    # guard, which would otherwise flag the harness's own writes.
    hidden_paths = _outermost_paths(
        PROJECT_CONFIG_PATH.parent,
        args.runs_root,
        run_dir,
        log_dir,
        harness_dir,
        prompt_dir,
    )

    # Volatile workspace paths the read-only guard skips while snapshotting.
    # Unlike hidden_paths these stay readable to the agents: excluding them
    # only stops the guard from racing a directory that legitimately churns
    # (build outputs) during an audit window.
    try:
        guard_exclude_paths = _resolve_guard_exclude_paths(
            args.guard_exclude_path or [],
            workspace=Path(workspace),
            protected=(
                Path(p)
                for p in (
                    PROJECT_CONFIG_PATH.parent,
                    args.runs_root,
                    run_dir,
                    log_dir,
                    harness_dir,
                    prompt_dir,
                )
            ),
        )
    except ValueError as exc:
        print(f"Cannot start run: {exc}", file=sys.stderr)
        return 2

    # Executor-user isolation (opt-in, LH_HARNESS_EXECUTOR_USER): validated
    # here, before any adapter renders a config or any agent starts, so a
    # misconfiguration fails the run instead of quietly running the executor
    # as the harness user.
    from . import role_isolation

    try:
        state_root = Path(os.environ.get("LH_HARNESS_STATE_ROOT") or DEFAULT_STATE_ROOT).expanduser()
        executor_isolation = role_isolation.activate(
            run_id=run_id,
            workspace=workspace,
            private_paths=_outermost_paths(
                args.runs_root, run_dir, log_dir, harness_dir, prompt_dir, state_root
            ),
            tighten_paths=(run_dir, args.runs_root, state_root),
        )
    except (role_isolation.ExecutorIsolationError, OSError) as exc:
        print(f"Cannot start run: {exc}", file=sys.stderr)
        return 2
    if executor_isolation is not None:
        print(
            f"Executor:  runs as {executor_isolation.identity.name} "
            f"(uid {executor_isolation.identity.uid})"
        )

    print(f"Run id:    {run_id}")
    print(f"Run dir:   {run_dir.resolve()}")
    print(f"Workspace: {workspace}")
    print(f"Log dir:   {Path(log_dir).resolve()}")
    if guard_exclude_paths:
        # Make the audit's reduced coverage part of the run's console record;
        # each audited episode also carries the list in its metadata.
        print(f"Guard excludes: {', '.join(guard_exclude_paths)}")

    # `.lh-harness/config.toml` is this estate's configuration surface - per
    # workspace budgets are set through it - so the context-injection ceilings
    # must resolve from it too. Precedence is
    #     CLI flag  >  LH_HARNESS_* env  >  config.toml  >  dataclass default
    # which is why these arrive as CONSTRUCTOR ARGUMENTS: HarnessConfig's
    # __post_init__ applies any environment override on top of them, and the
    # explicit CLI flags below (which stay `default=None`, so "operator typed
    # it" remains distinguishable from "argparse filled it") override both.
    # `run_default` is nested in the parser builder and is not in scope here,
    # so the defaults are re-read; a broken project config is not fatal to a
    # run that never asked for these caps.
    try:
        cap_run_defaults = load_run_defaults()
    except ProjectConfigError:
        cap_run_defaults = {}
    context_cap_defaults: dict[str, int] = {}
    for cap_name in ("auditor_output_chars", "role_verified_context_chars", "role_history_chars"):
        raw_cap = cap_run_defaults.get(cap_name)
        if raw_cap is None:
            continue
        try:
            cap_value = int(raw_cap)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            print(f"warning: {PROJECT_CONFIG_PATH} {cap_name}={raw_cap!r} is not an integer; ignoring")
            continue
        if cap_value < 1:
            print(f"warning: {PROJECT_CONFIG_PATH} {cap_name}={raw_cap!r} must be positive; ignoring")
            continue
        context_cap_defaults[cap_name] = cap_value

    config = HarnessConfig(
        max_total_episodes=max_rounds,
        manager_budget=EpisodeBudget(max_duration_seconds=args.manager_timeout),
        gui_executor_budget=EpisodeBudget(max_duration_seconds=args.gui_executor_timeout),
        cli_executor_budget=EpisodeBudget(max_duration_seconds=args.cli_executor_timeout),
        auditor_budget=EpisodeBudget(max_duration_seconds=args.auditor_timeout),
        workspace_path=workspace,
        harness_dir=harness_dir,
        log_dir=log_dir,
        runs_root=args.runs_root,
        workspace_base_mode=getattr(args, "workspace_base_mode", None),
        prompt_language=args.prompt_language,
        experience=bool(getattr(args, "experience", False)),
        **context_cap_defaults,
    )
    # Override character limits with CLI arguments if provided
    if args.auditor_output_chars is not None:
        config.auditor_output_chars = args.auditor_output_chars
    if args.role_verified_context_chars is not None:
        config.role_verified_context_chars = args.role_verified_context_chars
    if args.role_history_chars is not None:
        config.role_history_chars = args.role_history_chars
    env = _build_env(args.env, tmp_dir=str(run_dir / "tmp"))

    # The dashboard starts before agent creation so startup status is visible.
    dashboard_handle = None
    human_hook = None
    gate_state = None
    dashboard_supervisor = None
    if getattr(args, "supervised", False):
        from .dashboard import make_human_hook
        from .dashboard.state import DashboardState

        # A Worker has no HTTP server of its own. It still needs the same
        # durable human gate adapter so a separate Supervisor/API process can
        # resolve approvals and queue instructions through the run control bus.
        worker_state = DashboardState(log_dir, task=task, control_enabled=True)
        human_hook = make_human_hook(worker_state)
        gate_state = worker_state
    if getattr(args, "dashboard", False):
        from .dashboard import make_human_hook

        try:
            from .webapi.server import start_web_server
            from .supervisor.service import RunSupervisor

            # This invocation owns the worker process itself (there is no
            # parent ``Popen`` handle), so attach a restricted supervisor to
            # the current run.  It enables safe stop/abort and status
            # projection while deliberately disallowing create/resume of
            # unrelated workers from the embedded dashboard.
            dashboard_supervisor = RunSupervisor(
                args.runs_root,
                workspace_root=workspace,
                attached_only=True,
            )
            dashboard_supervisor.attach_run(
                run_id=run_id,
                pid=os.getpid(),
                task=task,
                agent=args.agent,
                model=args.model,
                role_configs=_public_role_configs_from_args(args),
                workspace=workspace,
                max_rounds=max_rounds,
                prompt_language=args.prompt_language,
                command=[sys.executable, *sys.argv],
            )

            dashboard_handle = start_web_server(
                log_dir=log_dir,
                runs_root=args.runs_root,
                run_id=run_id,
                task=task,
                control_enabled=bool(task),
                workspace_root=workspace,
                host=args.dashboard_host,
                port=args.dashboard_port,
                supervisor=dashboard_supervisor,
                auth_token=args.dashboard_auth_token,
            )
        except ValueError as exc:
            # attach_run may have written an owner before a bind/auth failure.
            # Do not leave an embedded dashboard advertising a live worker when
            # no server was actually started.
            _finalize_embedded_supervisor(
                dashboard_supervisor,
                run_id,
                report={"status": "failed"},
                returncode=2,
                reason="embedded dashboard refused to start",
            )
            print(f"Dashboard refused to start: {exc}", file=sys.stderr)
            return 2
        except (ImportError, RuntimeError) as exc:
            _finalize_embedded_supervisor(
                dashboard_supervisor,
                run_id,
                report={"status": "failed"},
                returncode=2,
                reason=f"dashboard startup failed: {exc}",
            )
            print(f"Dashboard failed to start: {exc}", file=sys.stderr)
            return 2
        human_hook = make_human_hook(dashboard_handle.state)
        gate_state = dashboard_handle.state
        print(f"Dashboard live at {dashboard_handle.url} (log dir: {log_dir})")
        _write_dashboard_endpoint(run_dir / "dashboard.json", dashboard_handle, run_id=run_id, log_dir=log_dir)
        if not args.dashboard_no_open:
            _open_browser_when_ready(dashboard_handle.url)

    agent_cache: dict[tuple[str, str, str | None], object] = {}
    plugin_mcp_cache: dict[str, str | None] = {}

    def resolve_mcp_config(agent_name: str) -> str | None:
        # The agent's own --*-mcp-config wins; otherwise the installed
        # computer-use plugin with the highest priority is loaded for this agent.
        if agent_name in {"deepseek_harness", "opencode"}:
            return None
        override = getattr(args, _MCP_CONFIG_DESTS[agent_name], None)
        if override:
            return override
        if agent_name not in plugin_mcp_cache:
            from .plugins import PluginError, active_plugin_for_agent

            try:
                active = active_plugin_for_agent(agent_name)
            except PluginError as exc:
                print(f"Warning: could not read the plugin state: {exc}", file=sys.stderr)
                active = None
            if active is None:
                plugin_mcp_cache[agent_name] = None
            else:
                plugin_id, config = active
                origin = config or "loaded natively by the agent"
                print(f"Computer use for {agent_name}: {plugin_id} ({origin})")
                plugin_mcp_cache[agent_name] = config or None
        return plugin_mcp_cache[agent_name]

    def build_role_agent(role: str, *, permission_role: str | None = None):
        # Agent and model resolve independently down the same fallback chain, so
        # mixing backends never sends one backend the other's model id. The
        # permission role is part of the cache key: two Claude roles using the
        # same model must never share a differently privileged adapter.
        name = _resolve_role_option(args, role, "agent")
        model = _resolve_role_model(args, role)
        effort = _resolve_role_reasoning_effort(args, role, name)
        effective_permission_role = permission_role or role
        key = (effective_permission_role, name, model, effort)
        if key not in agent_cache:
            agent_cache[key] = _build_agent(
                name,
                role=effective_permission_role,
                model=model,
                api_key=args.api_key,
                base_url=args.base_url,
                workspace_path=workspace,
                prompt_dir=prompt_dir,
                mcp_config=resolve_mcp_config(name),
                mcp_profile=_resolve_role_option(args, effective_permission_role, "mcp_profile"),
                mcp_add_dirs=args.mcp_add_dir,
                hidden_paths=hidden_paths,
                guard_exclude_paths=guard_exclude_paths,
                reasoning_effort=effort,
                run_id=run_id,
                run_dir=run_dir,
                allow_auditor_write_mcp=getattr(args, "allow_auditor_write_mcp", False),
                task=task,
                gateway_mcp_servers=(
                    graphify_servers_for_task(task)
                    if gateway_configured(effective_permission_role)
                    else ()
                ),
                queue_id=getattr(args, "queue_id", None),
                trio=getattr(args, "trio", None),
            )
        return agent_cache[key]

    try:
        role_agents = {
            "manager_agent": build_role_agent("manager"),
            "gui_executor_agent": build_role_agent("gui_executor"),
            "cli_executor_agent": build_role_agent("cli_executor"),
            "gui_auditor_agent": build_role_agent("gui_auditor"),
            "cli_auditor_agent": build_role_agent("cli_auditor"),
            # Format repair sees only the previous auditor text and has no tools.
            # It inherits the selected auditor backend/model, but never its audit
            # permissions.
            "auditor_format_repair_agent": build_role_agent(
                "auditor",
                permission_role="auditor_format_repair",
            ),
            "final_response_agent": build_role_agent("final_response"),
        }
    except BaseException as exc:
        _write_bootstrap_failure(log_dir, task, exc, max_rounds=max_rounds)
        print(f"Worker failed during agent setup: {exc}", file=sys.stderr)
        _finalize_embedded_supervisor(
            dashboard_supervisor,
            run_id,
            report={"status": "failed"},
            returncode=1,
            reason="worker bootstrap failure",
        )
        if dashboard_handle is not None:
            dashboard_handle.shutdown()
        return 1

    from .manager import run

    report: dict[str, object] | None = None
    try:
        report = asyncio.run(
            _run_with_attached_control(
                run(
                    task=task,
                    env=env,
                    config=config,
                    human_hook=human_hook,
                    pending_instructions=(
                        gate_state.drain_injections if gate_state is not None else None
                    ),
                    # 'applied' follows delivery, not the claim: an instruction
                    # claimed by a worker that dies before its live manager
                    # prompt stays pending on the bus and is delivered exactly
                    # once by the next restore (LHH#215 review note 2).
                    instruction_delivered=(
                        gate_state.mark_instruction_applied if gate_state is not None else None
                    ),
                    progress=_print_progress,
                    resume=bool(getattr(args, "resume", False)),
                    **role_agents,
                ),
                run_dir=run_dir,
                enabled=dashboard_supervisor is not None,
            )
        )
    except BaseException as exc:
        _finalize_embedded_supervisor(
            dashboard_supervisor,
            run_id,
            report={"status": "failed"},
            returncode=1,
            reason=f"worker failed: {exc}",
        )
        raise
    else:
        # A hosted dashboard keeps this same PID alive after Manager returns;
        # finalize before entering that serving loop so the right panel and
        # later API clients see a terminal run immediately.
        if report is not None and getattr(args, "base_check", None):
            report["base_check"] = str(args.base_check)
        _finalize_embedded_supervisor(
            dashboard_supervisor,
            run_id,
            report=report,
            returncode=0,
        )
    finally:
        # Run end: no process of the executor user outlives the run.  The guard
        # fails closed on an unverified cleanup, but never lets that failure
        # replace an exception the run itself is already propagating.
        _deactivate_role_isolation()
        # The summary is printed before the dashboard blocks, so the outcome is
        # visible in the console even when the operator leaves the UI running.
        if report is not None:
            if getattr(args, "base_check", None):
                report["base_check"] = str(args.base_check)
            _print_run_summary(report, log_dir=log_dir, workspace=workspace)
        if dashboard_handle is not None:
            if _should_keep_embedded_dashboard(
                run_dir,
                explicitly_requested=bool(args.keep_dashboard),
                report=report,
            ):
                print(f"\nDashboard still live at {dashboard_handle.url}; press Ctrl+C to exit.")
                try:
                    dashboard_handle.serve_forever_blocking()
                except KeyboardInterrupt:
                    dashboard_handle.shutdown()
            else:
                dashboard_handle.shutdown()

    final_report = report or {"status": "failed", "completion_satisfied": False}
    return 0 if final_report.get("completion_satisfied") else 1


#: Attribute set on a run's own in-flight exception when the run-end executor
#: isolation cleanup failed while that exception propagated.  Mirrors
#: ``environment.local.CANCELLED_CLEANUP_FAILURE_ATTR`` for the episode path.
LH_ISOLATION_CLEANUP_ERROR_ATTR = "lh_isolation_cleanup_error"

#: Sentinel for ``_deactivate_role_isolation``: take the in-flight exception from
#: ``sys.exc_info()``, which inside a propagating ``finally`` is the exception
#: the ``try`` statement is propagating (true on every supported Python).
_IN_FLIGHT_UNSET = object()

logger = logging.getLogger(__name__)


def _deactivate_role_isolation(in_flight: BaseException | None | object = _IN_FLIGHT_UNSET) -> None:
    """Run end: deactivate executor isolation without masking the run's own error.

    ``role_isolation.deactivate()`` fails closed -- it raises
    ``ExecutorIsolationError`` when the run-end sweep or the removal of the
    executor's files could not be verified.  It runs in the ``finally`` of
    ``_run_command``, where a bare call would REPLACE an in-flight exception
    with the cleanup failure and hide why the run ended.  This guard keeps both:

    * an exception in flight (``in_flight``, or -- by default -- the one
      ``sys.exc_info()`` reports while a ``finally`` propagates it) continues
      to propagate, with the cleanup failure logged, printed to stderr and
      attached to it as ``LH_ISOLATION_CLEANUP_ERROR_ATTR`` (plus an exception
      note on Python 3.11+).  The in-flight exception's ``__context__`` is left
      alone: the cleanup failure did not cause the run's error and must not
      be rendered as if it had;
    * with nothing in flight, the cleanup failure itself propagates (fail
      closed), exactly as ``deactivate()`` raised it.

    Only ``ExecutorIsolationError`` is treated as a cleanup failure; any other
    error from ``deactivate()`` propagates untouched in both branches.  The
    cleanup still runs exactly once, at the same point of the run.
    """
    from . import role_isolation

    if in_flight is _IN_FLIGHT_UNSET:
        in_flight = sys.exc_info()[1]
    try:
        role_isolation.deactivate()
    except role_isolation.ExecutorIsolationError as cleanup_error:
        if in_flight is None:
            raise
        logger.error(
            "executor isolation cleanup failed at run end while the run's own error "
            "(%s: %s) propagated; both are reported, the run error first: %s",
            type(in_flight).__name__,
            in_flight,
            cleanup_error,
        )
        note = f"executor isolation cleanup failed at run end: {cleanup_error}"
        print(note, file=sys.stderr)
        setattr(in_flight, LH_ISOLATION_CLEANUP_ERROR_ATTR, cleanup_error)
        add_note = getattr(in_flight, "add_note", None)
        if add_note is not None:
            add_note(note)


def _outermost_paths(*paths: str | Path) -> tuple[str, ...]:
    """Resolve paths and drop any that sit inside another, keeping the parents."""
    resolved = sorted({Path(item).expanduser().resolve() for item in paths}, key=lambda p: len(p.parts))
    kept: list[Path] = []
    for path in resolved:
        if not any(path.is_relative_to(parent) for parent in kept):
            kept.append(path)
    return tuple(str(path) for path in kept)


_REPEATABLE_RUN_OPTIONS = ("mcp_add_dir", "guard_exclude_path")


def _apply_repeatable_defaults(args: argparse.Namespace, run_defaults: dict[str, object]) -> None:
    """Let the command line replace a repeatable project-config list.

    ``action="append"`` appends to whatever default argparse holds, so giving it
    the config list directly makes ``--flag`` extend the config instead of
    overriding it - the opposite of how every scalar option behaves. These
    options therefore default to ``None`` and adopt the config only when the
    command line said nothing. A fresh list is built so nothing later mutates
    the cached defaults.
    """

    for name in _REPEATABLE_RUN_OPTIONS:
        if getattr(args, name, None) is not None:
            continue
        configured = run_defaults.get(name)
        setattr(args, name, list(configured) if isinstance(configured, list) else [])


def _resolve_guard_exclude_paths(
    raw: list[str],
    *,
    workspace: Path,
    protected: Iterable[str | Path],
) -> tuple[str, ...]:
    """Resolve and validate the auditor guard's snapshot exclusions.

    The guard is the only witness of workspace mutations, and the agents keep
    Bash access to excluded paths, so every exclusion is a hole in the audit.
    Constrain the holes: an exclusion must stay inside the workspace, must not
    disable the guard wholesale, and must not cover a path the audit exists to
    protect - the VCS history and the harness's own control/state directories.
    Raises ValueError with an operator-facing message on the first violation.
    """

    workspace = workspace.expanduser().resolve()
    protected_paths = {Path(item).expanduser().resolve() for item in protected}
    resolved: list[str] = []
    for item in raw:
        candidate = Path(item).expanduser()
        if not candidate.is_absolute():
            candidate = workspace / candidate
        candidate = candidate.resolve()
        if not candidate.is_relative_to(workspace):
            raise ValueError(
                f"guard exclude path escapes the workspace: {item!r} resolves to {candidate}"
            )
        if candidate == workspace:
            raise ValueError(
                f"guard exclude path would disable the read-only guard entirely: {item!r}"
            )
        if ".git" in candidate.relative_to(workspace).parts:
            raise ValueError(
                f"guard exclude path may not touch version-control state: {item!r}"
            )
        clashing = next(
            (
                shielded
                for shielded in protected_paths
                if shielded.is_relative_to(candidate) or candidate.is_relative_to(shielded)
            ),
            None,
        )
        if clashing is not None:
            raise ValueError(
                f"guard exclude path may not cover harness state ({clashing}): {item!r}"
            )
        value = str(candidate)
        if value not in resolved:
            resolved.append(value)
    return tuple(resolved)


def _open_dashboard(url: str) -> None:
    import webbrowser

    try:
        opened = webbrowser.open_new_tab(url)
    except Exception:
        opened = False
    if not opened:
        print(f"Could not open a browser automatically; open {url} manually.")


def _print_progress(event: str, payload: dict) -> None:
    """Print one console line per role transition so a long run stays legible."""
    round_index = payload.get("round")
    if event == "round_start":
        print(f"\n── Round {round_index}/{payload.get('round_budget')} ──", flush=True)
    elif event == "role_start":
        # The reply is written when the run reaches an ending, so it gets its own
        # heading instead of appearing to be part of that round's work.
        if payload.get("role") == "final_response":
            print("\n── Writing reply ──", flush=True)
        print(f"  [{payload.get('role')}] running...", flush=True)
    elif event == "role_done":
        parts = [str(payload.get("status"))]
        duration_ms = payload.get("duration_ms")
        if isinstance(duration_ms, int):
            parts.append(f"{duration_ms / 1000:.1f}s")
        if payload.get("next_step"):
            parts.append(f"next={payload['next_step']}")
        if payload.get("audit_status"):
            parts.append(
                f"audit={payload['audit_status']}/"
                f"{payload.get('integrity_status')}/{payload.get('contract_audit_status')}"
            )
        print(f"  [{payload.get('role')}] {' · '.join(parts)}", flush=True)


def _print_run_summary(report: dict, *, log_dir: str, workspace: str) -> None:
    print("\n" + "=" * 72)
    print(f"Result:    {report.get('status')}")
    print(f"Rounds:    {report.get('rounds_run')}/{report.get('max_rounds')}")
    elapsed = report.get("elapsed_seconds")
    if isinstance(elapsed, (int, float)):
        print(f"Elapsed:   {elapsed / 60:.1f} min")
    if report.get("abort_reason"):
        print(f"Stopped:   {report['abort_reason']}")
    print(f"Workspace: {workspace}")
    print(f"Report:    {Path(log_dir).resolve() / 'report.json'}")

    # The reply answers the task in prose, so it leads. The protocol artifacts
    # below it stay for anyone auditing how that answer was reached.
    response = str(report.get("final_response") or "").strip()
    if response:
        print("\n" + "-" * 72)
        print(_indent(response))
        print("-" * 72)
    for label, key in (("Task state", "current_task_state"), ("Final audit", "latest_auditor_report")):
        text = str(report.get(key) or "").strip()
        if text:
            print(f"\n{label}:\n{_indent(text)}")
    print("=" * 72)


def _indent(text: str, prefix: str = "  ") -> str:
    return "\n".join(prefix + line for line in text.splitlines())


def _resolve_role_option(args: argparse.Namespace, role: str, suffix: str):
    """Walk a role's fallback chain up to the global `--agent` / `--model`."""
    while role:
        value = getattr(args, f"{role}_{suffix}", None)
        if value:
            return value
        role = _ROLE_PARENTS.get(role) if role in _ROLE_PARENTS else _ROLE_ALIASES.get(role)
    return getattr(args, suffix)


def _resolve_role_model(args: argparse.Namespace, role: str) -> str | None:
    """Resolve a model without crossing an explicit backend switch.

    Agent and model overrides have parallel fallback chains, but a Claude role
    must never inherit the global Codex model merely because only its agent was
    overridden.  A model set at or below the nearest explicit agent boundary
    remains valid; otherwise the selected provider gets its own default.
    """

    current: str | None = role
    while current:
        value = getattr(args, f"{current}_model", None)
        if value:
            return value
        if getattr(args, f"{current}_agent", None):
            return None
        current = _ROLE_PARENTS.get(current) if current in _ROLE_PARENTS else _ROLE_ALIASES.get(current)
    return getattr(args, "model", None)


def _resolve_role_reasoning_effort(
    args: argparse.Namespace, role: str, agent_name: str
) -> str | None:
    """Resolve a role's effort without crossing an explicit backend switch.

    Effort values are backend-specific (Codex accepts ``ultra``, Claude Code
    does not), so inheriting one across an explicit agent override would send a
    tier the selected backend rejects or silently drops.  A backend with no
    effort switch at all gets ``None`` rather than an error: the value was set
    for a different role's agent, not for this one.
    """

    from .agent_registry import supports_reasoning_effort

    if not supports_reasoning_effort(agent_name):
        return None
    current: str | None = role
    while current:
        value = getattr(args, f"{current}_reasoning_effort", None)
        if value:
            return value
        if getattr(args, f"{current}_agent", None):
            return None
        current = _ROLE_PARENTS.get(current) if current in _ROLE_PARENTS else _ROLE_ALIASES.get(current)
    return getattr(args, "reasoning_effort", None)


def _format_role_configs(role_configs: dict[str, dict[str, str | None]] | None) -> str:
    """Render a role-configuration mapping compactly for a failure message.

    Task 234 D2: the reservation-mismatch error must show both the
    reservation-stored (expected) and the recomputed (actual) role
    configuration so a transient config drift is diagnosable from the worker
    log alone.  Each role is rendered as ``role{agent=…, model=…, …}`` with
    the fields sorted for a stable diffable ordering; ``None`` stays ``None``.
    """

    if not role_configs:
        return "none"
    parts = []
    for role in sorted(role_configs):
        spec = role_configs[role] or {}
        fields = ", ".join(
            f"{key}={value!r}" for key, value in sorted(spec.items())
        )
        parts.append(f"{role}{{{fields}}}")
    rendered = "; ".join(parts)
    if len(rendered) > _ROLE_CONFIG_RENDER_LIMIT:
        # The expected side comes from the owner record, which is only
        # checked to be a dict of dicts; keep a pathological record from
        # flooding the worker log with one message.
        return rendered[:_ROLE_CONFIG_RENDER_LIMIT] + "…(truncated)"
    return rendered


def _public_role_configs_from_args(
    args: argparse.Namespace,
) -> dict[str, dict[str, str | None]] | None:
    """Return effective Manager/Executor/Auditor bindings when overridden."""

    public_roles = ("manager", "executor", "auditor")
    if not any(
        getattr(args, f"{role}_{field}", None)
        for role in public_roles
        for field in ("agent", "model", "reasoning_effort")
    ):
        return None
    defaults = {
        "codex": DEFAULT_CODEX_MODEL,
        "claude_code": DEFAULT_CLAUDE_MODEL,
        "deepseek_harness": DEFAULT_DEEPSEEK_HARNESS_MODEL,
        "opencode": DEFAULT_OPENCODE_MODEL,
    }
    result: dict[str, dict[str, str | None]] = {}
    for role in public_roles:
        role_agent = _resolve_role_option(args, role, "agent")
        effort = _resolve_role_reasoning_effort(args, role, role_agent)
        result[role] = {
            "agent": role_agent,
            "model": _resolve_role_model(args, role) or defaults[role_agent],
            # Only recorded when set: absence means "follow the provider".
            **({"reasoning_effort": effort} if effort else {}),
        }
    return result


def _write_bootstrap_failure(log_dir: str, task: str, exc: BaseException, *, max_rounds: int) -> None:
    """Persist a terminal report when agent construction fails before Manager."""

    root = Path(log_dir)
    role_dir = root / "role_orchestration"
    trace = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    report = {
        "schema_version": 2,
        "status": "failed",
        "task": task,
        "completion_satisfied": False,
        "completion_authority": "manager_with_role_auditors",
        "rounds_run": 0,
        "max_rounds": max_rounds,
        "abort_reason": "worker_bootstrap_failure",
        "error": str(exc),
        "exception_type": type(exc).__name__,
        "traceback_tail": trace[-12000:],
    }
    # Exception text and the traceback tail can embed argv, env dumps or
    # clone URLs; mask the whole report before it is serialized to disk.
    report = mask_credential_value(report)
    encoded = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    for target in (root / "report.json", role_dir / "report.json"):
        try:
            _atomic_bytes_write(target, encoded.encode("utf-8"))
        except OSError:
            pass
    events = role_dir / "events.jsonl"
    try:
        _append_jsonl_nofollow(events, mask_credential_value({
            "schema_version": 1,
            "event": "role_harness_failed",
            "status": "failed",
            "ts": time.time(),
            "reason": str(exc),
            "exception_type": type(exc).__name__,
            "traceback_tail": trace[-4000:],
        }))
    except OSError:
        pass


def _read_supervised_task(raw: str, *, run_dir: Path) -> str:
    """Read only the supervisor's reserved ``tmp/task.md`` contract.

    ``_read_task`` deliberately supports arbitrary ``@path`` values for the
    public CLI.  A supervised worker is different: its command is generated
    by the supervisor and must never become a confused-deputy file reader if
    someone invokes the hidden flag manually or tampers with its argv.
    """

    if not raw.startswith("@"):
        raise ValueError("supervised workers require a @task-file reference")
    expected = (run_dir / "tmp" / "task.md").absolute()
    supplied = Path(raw[1:]).expanduser()
    supplied = Path(os.path.abspath(os.fspath(supplied)))
    if supplied != expected:
        raise ValueError("supervised task file must be the reserved run/tmp/task.md")
    return _read_task(raw)


def _read_task(raw: str) -> str:
    if raw.startswith("@"):
        path = Path(raw[1:]).expanduser()
        fd: int | None = None
        try:
            # Supervisor-created task files live below a worker-writable run
            # tree.  Read through an anchored descriptor so a replacement of
            # ``tmp`` or ``task.md`` between launch and bootstrap cannot make
            # the worker consume a different file (or an external secret).
            fd = _open_nofollow(path)
            metadata = os.fstat(fd)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise ValueError("task file is not a private regular file")
            if metadata.st_size > _MAX_TASK_FILE_BYTES:
                raise ValueError("task file is too large")
            raw_bytes = os.read(fd, _MAX_TASK_FILE_BYTES + 1)
            if len(raw_bytes) > _MAX_TASK_FILE_BYTES:
                raise ValueError("task file is too large")
            return raw_bytes.decode("utf-8").strip()
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
    return raw


def _build_env(spec: str, *, tmp_dir: str | None = None):
    if spec == "local":
        from .environment.local import LocalEnvironment

        return LocalEnvironment(tmp_dir=tmp_dir)
    raise ValueError(f"Unknown env: {spec}")


def _workspace_retention_inputs(runs_root: Path) -> tuple[list[dict], list]:
    """Gather the live run and queue references a workspace sweep needs.

    Reuses the surfaces the service already uses: ``RunSupervisor`` over
    the same ``runs_root`` for ``list_run_items`` (workspace, status and
    ``finished_at`` per run) and the queue store for entries still
    pending/launched/blocked.  Both are read-only.  A supervisor that
    cannot be built (no project config, odd platform) yields an empty run
    list, which makes the sweep keep everything as an orphan — the safe
    direction.
    """

    from .supervisor.service import RunSupervisor

    run_items: list[dict] = []
    queue_entries: list = []
    try:
        supervisor = RunSupervisor(runs_root, workspace_root=None)
        run_items = list(supervisor.list_run_items())
    except Exception:  # noqa: BLE001 - listing is best-effort; the sweep keeps orphans
        run_items = []
    try:
        from .queue import _select_queue_store

        store = _select_queue_store(str(runs_root), None)
        if store is not None:
            queue_entries = list(store.list())
    except Exception:  # noqa: BLE001 - a queue that cannot be read keeps everything
        queue_entries = []
    return run_items, queue_entries


def _retention_command(args: argparse.Namespace) -> int:
    """`lh-harness retention`.  Dry-run by default; --apply to actually move/delete.

    The CLI is the operator entry point for the disk-retention sweeps
    (CT110-DISK).  The first real prune is documented in the PR as an
    operator step — never automated by a run.

    The terminal-run workspace sweep (``--work-root``) has a second gate
    on top of ``--apply``: ``LH_HARNESS_DISK_WORKSPACE_RETENTION_ENABLED``
    must be ``true`` in the settings DB before a clone is removed.
    """

    import json
    from pathlib import Path

    from .disk_retention import (
        RetainMode,
        config_from_runtime,
        prune_caches_report,
        prune_runs_report,
        prune_worktrees_report,
        sweep_workspaces_report,
    )
    from .settings_store import active_runtime

    mode = RetainMode.dry() if not getattr(args, "apply", False) else RetainMode.live()
    cfg = config_from_runtime(active_runtime())
    runs_root = Path(str(args.runs_root)).expanduser().resolve()
    report_path = (
        Path(str(args.report)).expanduser().resolve()
        if args.report
        else runs_root / "_retention-report.json"
    )

    runs_payload = prune_runs_report(
        runs_root,
        config=cfg,
        mode=mode,
    )
    worktrees_payload = prune_worktrees_report(
        list(args.worktree_dirs or []),
        config=cfg,
        mode=mode,
    )
    cache_paths: list[tuple[str, str]] = []
    if args.npm_cache:
        cache_paths.append(("npm", str(args.npm_cache)))
    if args.pip_cache:
        cache_paths.append(("pip", str(args.pip_cache)))
    caches_payload = prune_caches_report(
        cache_paths,
        config=cfg,
        mode=mode,
    )
    work_root = getattr(args, "work_root", None)
    workspaces_payload: dict | None = None
    if work_root:
        run_items, queue_entries = _workspace_retention_inputs(runs_root)
        workspaces_payload = sweep_workspaces_report(
            work_root,
            run_items=run_items,
            queue_entries=queue_entries,
            config=cfg,
            mode=mode,
        )

    payload = {
        "schema_version": 1,
        "mode": "apply" if not mode.dry_run else "dry-run",
        "config": {
            "run_max_age_days": cfg.run_max_age_days,
            "worktree_max_age_days": cfg.worktree_max_age_days,
            "npm_cache_max_bytes": cfg.npm_cache_max_bytes,
            "pip_cache_max_bytes": cfg.pip_cache_max_bytes,
            "warn_pct": cfg.warn_pct,
            "pause_pct": cfg.pause_pct,
            "resume_pct": cfg.resume_pct,
            "workspace_retention_enabled": cfg.workspace_retention_enabled,
            "workspace_max_age_hours": cfg.workspace_max_age_hours,
        },
        "runs": runs_payload,
        "worktrees": worktrees_payload,
        "caches": caches_payload,
    }
    if workspaces_payload is not None:
        payload["workspaces"] = workspaces_payload
    from .disk_retention.runs import write_report as _write_report

    _write_report(report_path, payload)
    print(json.dumps(payload, indent=2, sort_keys=True))
    print(f"\nreport written to {report_path}", file=sys.stderr)
    return 0


def _build_agent(
    name: str,
    *,
    role: str,
    model: str | None,
    api_key: str | None,
    base_url: str | None,
    workspace_path: str,
    prompt_dir: str,
    mcp_config: str | None = None,
    mcp_profile: str | None = None,
    mcp_add_dirs: list[str] | None = None,
    hidden_paths: tuple[str, ...] = (),
    guard_exclude_paths: tuple[str, ...] = (),
    reasoning_effort: str | None = None,
    run_id: str | None = None,
    run_dir: str | Path | None = None,
    allow_auditor_write_mcp: bool = False,
    task: str = "",
    gateway_mcp_servers: tuple[str, ...] = (),
    queue_id: str | None = None,
    trio: str | None = None,
):
    if name == "codex":
        from .adapters.codex import CodexAdapter

        kwargs = dict(
            api_key=api_key,
            base_url=base_url,
            workspace_path=workspace_path,
            prompt_dir=prompt_dir,
            mcp_config=mcp_config,
            add_dirs=mcp_add_dirs,
            hidden_paths=hidden_paths,
            reasoning_effort=reasoning_effort,
            gateway_mcp_servers=gateway_mcp_servers,
            role=role,
        )
        if model is not None:
            kwargs["model"] = model
        return CodexAdapter(**kwargs)
    if name == "claude_code":
        from .adapters.claude_code import ClaudeCodeAdapter

        kwargs = dict(
            api_key=api_key,
            base_url=base_url,
            workspace_path=workspace_path,
            prompt_dir=prompt_dir,
            mcp_config=mcp_config,
            mcp_profile=mcp_profile,
            add_dirs=mcp_add_dirs,
            role=role,
            hidden_paths=hidden_paths,
            # The Codex adapter has no auditor snapshot guard, so the
            # exclusions are a Claude-Code-only concern for now.
            guard_exclude_paths=guard_exclude_paths,
            reasoning_effort=reasoning_effort,
            # Tags proxied requests with run/round/role for observability.
            run_id=run_id,
            run_dir=run_dir,
            allow_auditor_write_mcp=allow_auditor_write_mcp,
            task=task,
            # Reporting slice B: queue provenance for LLM request metadata.
            queue_id=queue_id,
            trio=trio,
        )
        if model is not None:
            kwargs["model"] = model
        return ClaudeCodeAdapter(**kwargs)
    if name == "deepseek_harness":
        from .adapters.deepseek_harness import DeepSeekHarnessAdapter

        kwargs = dict(
            api_key=api_key,
            base_url=base_url,
            workspace_path=workspace_path,
            prompt_dir=prompt_dir,
            add_dirs=mcp_add_dirs,
            role=role,
            hidden_paths=hidden_paths,
            reasoning_effort=reasoning_effort,
        )
        if model is not None:
            kwargs["model"] = model
        return DeepSeekHarnessAdapter(**kwargs)
    if name == "opencode":
        from .adapters.opencode import OpenCodeAdapter

        kwargs = dict(
            api_key=api_key,
            base_url=base_url,
            workspace_path=workspace_path,
            prompt_dir=prompt_dir,
            role=role,
            hidden_paths=hidden_paths,
            reasoning_effort=reasoning_effort,
        )
        if model is not None:
            kwargs["model"] = model
        return OpenCodeAdapter(**kwargs)
    raise ValueError(f"Unknown agent: {name}")


if __name__ == "__main__":
    raise SystemExit(main())
