"""Run workspace-writing roles as a separate OS user (opt-in).

By default every role's agent CLI runs as the harness's own OS user.  An
executor then holds a shell with the same uid as the harness, so it can read
whatever the harness can: the auditor's rendered MCP config, the harness's
own ``/proc/<pid>/environ``, the run directory and the web token.  It can also
``setsid`` a process that survives the process-group kill at stop time.

Setting :data:`EXECUTOR_USER_ENV` (a user name or a numeric uid) closes that
gap.  Every role that can write the workspace (anything that is not the
manager, the final-response writer or an auditor) is then started as that
user, with ``HOME`` set to the user's own home directory and an environment
from which the harness's control-plane credentials and every other role's
gateway key are removed.  Before every non-writer episode, on stop/abort and
at run end, EVERY process owned by that user is killed, not only the agent's
process group.

What the harness needs
----------------------
Switching users needs ``CAP_SETUID`` and ``CAP_SETGID``: in practice the
harness runs as root, for example inside a user-namespaced container.  When
the variable is set and the harness cannot switch users, :func:`activate`
fails fast with :class:`ExecutorIsolationError`; a run never silently falls
back to the shared user.  Linux only (the process sweep reads ``/proc``).

The executor user must be dedicated to ONE worker at a time: the sweep kills
every process that user owns.  A lock under the state root makes a second
worker that names the same user fail fast instead of killing the first
worker's executor.

Files
-----
*   The workspace is handed to the executor user (``lchown``) before each
    executor episode, after the sweep, so no executor process can race the
    walk.  The auditor (harness user) still reads it.
*   The executor's prompt and its own MCP config are written BY the executor
    user (a short child process running as that user) into a per-run
    directory in its home.  The harness never writes through a path the
    executor controls.
*   The run directory, the runs root and the state root are tightened to
    ``0700`` when the harness owns them, and a probe running as the executor
    user then verifies it can read none of them.
"""

from __future__ import annotations

import errno
import logging
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping

from .mcp_profiles import GATEWAY_KEY_ENV, scrub_foreign_gateway_keys

logger = logging.getLogger(__name__)

EXECUTOR_USER_ENV = "LH_HARNESS_EXECUTOR_USER"

#: Roles that never write the workspace.  Every other role (including any
#: role name this module does not know) is treated as a workspace writer and
#: runs as the executor user: the safe direction for an unknown role.
READ_ONLY_ROLES = frozenset(
    {
        "manager",
        "final_response",
        "gui_auditor",
        "cli_auditor",
        "auditor_format_repair",
    }
)

#: Harness control-plane credentials the executor user's child never sees.
#: (Model and GitHub credentials the executor legitimately uses stay.)
HARNESS_ONLY_ENV_NAMES: tuple[str, ...] = (
    "LH_HARNESS_WEB_TOKEN",
    "LH_HARNESS_FLEET_KEY",
    "LH_HARNESS_DB_PASSWORD",
    "SEQ_API_KEY",
)
HARNESS_ONLY_ENV_PREFIXES: tuple[str, ...] = (
    "LH_HARNESS_CALLER_",
    "LH_HARNESS_ASK_",
    "LH_HARNESS_SETTINGS_",
    # The auditor's own GitHub token and its scope declaration.
    "LH_HARNESS_AUDITOR_",
)

_EXECUTOR_DIR_NAME = ".lh-harness-executor"
_PROBE_TIMEOUT = 30


class ExecutorIsolationError(RuntimeError):
    """The executor user is configured but cannot be used safely."""


class ExecutorSweepError(ExecutorIsolationError):
    """The executor-user process sweep could not VERIFY its own result.

    Raised when ``/proc`` cannot be enumerated, a process's status cannot be
    read (other than the process having vanished), or the kill helper fails.
    Such a sweep is UNKNOWN, never "zero processes left": callers must treat
    it as a failure, not as a clean sweep.
    """


class ExecutorIsolationCleanupError(ExecutorIsolationError):
    """An episode's isolation cleanup did not end in a verified clean state.

    Raised by ``LocalEnvironment._terminate`` when the executor-user sweep
    after a timeout, stall or cancellation raised (:class:`ExecutorSweepError`
    chained as the cause) or reported processes still alive.  The episode
    must not continue as though the executor user had nothing left running.
    """

    def __init__(self, message: str, *, remaining: int = 0, cause: BaseException | None = None) -> None:
        super().__init__(message)
        #: Processes the sweep verified as still alive (0 when the sweep was UNKNOWN).
        self.remaining = remaining
        if cause is not None:
            self.__cause__ = cause


def configured_executor_user(environ: Mapping[str, str] | None = None) -> str | None:
    """Return the configured executor user (name or uid), or None when unset."""
    source = os.environ if environ is None else environ
    value = str(source.get(EXECUTOR_USER_ENV) or "").strip()
    return value or None


def is_workspace_writer_role(role: str | None) -> bool:
    """True for roles that run as the executor user when isolation is active."""
    if not role:
        return False
    return role not in READ_ONLY_ROLES


def executor_child_env(
    role: str | None,
    source: Mapping[str, str],
    *,
    home: str,
    user: str,
    tmp_dir: str,
) -> dict[str, str]:
    """The environment of an executor-user child (pure; testable anywhere).

    Starts from ``source``, drops the harness's control-plane credentials and
    every gateway key that belongs to another role, then points ``HOME``,
    ``USER``/``LOGNAME`` and the temp-dir variables at the executor user's own
    directories.
    """
    env = {
        key: value
        for key, value in source.items()
        if key not in HARNESS_ONLY_ENV_NAMES and not key.startswith(HARNESS_ONLY_ENV_PREFIXES)
    }
    env = scrub_foreign_gateway_keys(env, role)
    env["HOME"] = home
    env["USER"] = user
    env["LOGNAME"] = user
    for name in ("TMPDIR", "TMP", "TEMP"):
        env[name] = tmp_dir
    return env


def git_safe_directory_overrides(
    overrides: Mapping[str, str | None],
    directories: Iterable[str],
) -> dict[str, str | None]:
    """Append ``safe.directory`` entries to a ``GIT_CONFIG_COUNT`` override set.

    An executor-owned workspace is owned by another uid, so ``git`` run by the
    harness or the auditor refuses it ("dubious ownership") unless it is
    listed as safe.  ``GIT_CONFIG_*`` entries are command-scope config, which
    git honours for ``safe.directory``.
    """
    result = dict(overrides)
    try:
        count = int(str(result.get("GIT_CONFIG_COUNT") or "0"))
    except ValueError:
        count = 0
    for directory in directories:
        result[f"GIT_CONFIG_KEY_{count}"] = "safe.directory"
        result[f"GIT_CONFIG_VALUE_{count}"] = str(directory)
        count += 1
    result["GIT_CONFIG_COUNT"] = str(count)
    return result


@dataclass(frozen=True)
class ExecutorIdentity:
    """The resolved executor user."""

    name: str
    uid: int
    gid: int
    groups: tuple[int, ...]
    home: str

    def popen_kwargs(self) -> dict[str, object]:
        """``subprocess``/``asyncio`` keyword arguments that switch to this user."""
        return {"user": self.uid, "group": self.gid, "extra_groups": list(self.groups)}


def resolve_identity(spec: str) -> ExecutorIdentity:
    """Resolve a user name or numeric uid through the password database."""
    try:
        import grp
        import pwd
    except ImportError as exc:  # pragma: no cover - non-POSIX
        raise ExecutorIsolationError(
            f"{EXECUTOR_USER_ENV} is set but this platform has no POSIX users"
        ) from exc
    try:
        entry = pwd.getpwuid(int(spec)) if spec.isdigit() else pwd.getpwnam(spec)
    except (KeyError, ValueError) as exc:
        raise ExecutorIsolationError(f"{EXECUTOR_USER_ENV}={spec!r}: no such user") from exc
    groups = tuple(
        sorted({g.gr_gid for g in grp.getgrall() if entry.pw_name in g.gr_mem} - {entry.pw_gid})
    )
    return ExecutorIdentity(
        name=entry.pw_name,
        uid=entry.pw_uid,
        gid=entry.pw_gid,
        groups=groups,
        home=entry.pw_dir,
    )


# --------------------------------------------------------------------------
# Running small helpers as the executor user.
# --------------------------------------------------------------------------
# Every helper the executor user runs is a POSIX ``sh`` script: the harness's
# own interpreter may live where that user cannot execute it.
_SH = "/bin/sh"

# $1 = path, $2 = octal mode; content on stdin.  Written BY the executor user.
_WRITE_SCRIPT = 'umask 077 && mkdir -p -- "$(dirname -- "$1")" && cat > "$1" && chmod "$2" -- "$1"'

_MKDIR_SCRIPT = 'umask 077 && mkdir -p -- "$@" && chmod 700 -- "$@"'

_RMTREE_SCRIPT = 'rm -rf -- "$1"'

# One line per path: "R <path>" when the executor user can read it (a file
# opened, a directory listed), "- <path>" otherwise.
_PROBE_SCRIPT = 'for p do if [ -r "$p" ]; then echo "R $p"; else echo "- $p"; fi; done'

_WRITE_PROBE_SCRIPT = (
    'f="$1/.lh-executor-probe-$$" && : > "$f" && rm -f -- "$f" && id -u && id -g'
)

_ID_SCRIPT = "id -u && id -g"

# kill(-1, SIGKILL) from the executor user: every process that user owns,
# except the calling shell itself.
_KILL_ALL_SCRIPT = "kill -9 -1 2>/dev/null; exit 0"


def _run_as(
    identity: ExecutorIdentity,
    script: str,
    *args: str,
    stdin: bytes | None = None,
    timeout: float = _PROBE_TIMEOUT,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [_SH, "-c", script, "lh-executor-helper", *args],
        input=stdin if stdin is not None else b"",
        capture_output=True,
        timeout=timeout,
        env={"HOME": identity.home, "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C"},
        cwd="/",
        close_fds=True,
        **identity.popen_kwargs(),  # type: ignore[arg-type]
    )


def _euid() -> int:
    return os.geteuid() if hasattr(os, "geteuid") else -1


#: ``errno`` values that mean a ``/proc/<pid>`` entry disappeared between the
#: enumeration and the read: the one failure that cannot hide a survivor.
_PROC_VANISHED_ERRNOS = frozenset({errno.ENOENT, errno.ESRCH})


def _is_vanished_process(exc: OSError) -> bool:
    """True when ``exc`` only says the scanned process is already gone."""
    if isinstance(exc, (FileNotFoundError, ProcessLookupError)):
        return True
    return isinstance(exc, OSError) and exc.errno in _PROC_VANISHED_ERRNOS


def _pids_owned_by(uid: int) -> list[int]:
    """Live (non-zombie) pids whose real, effective or saved uid is ``uid``.

    Fails CLOSED: an empty list means every ``/proc`` entry was read and none
    belongs to ``uid``.  If ``/proc`` cannot be listed, or a status file cannot
    be read for any reason other than the process having vanished, an
    :class:`ExecutorSweepError` is raised: an unreadable entry may be a live
    executor process, so skipping it would report a clean sweep beside one.
    """
    pids: list[int] = []
    me = os.getpid()
    try:
        entries = os.listdir("/proc")
    except OSError as exc:
        raise ExecutorSweepError(f"cannot enumerate /proc to sweep uid {uid}: {exc.strerror or exc}") from exc
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == me:
            continue
        status_path = f"/proc/{pid}/status"
        try:
            with open(status_path, "r", encoding="utf-8", errors="replace") as fh:
                status = fh.read()
        except OSError as exc:
            if _is_vanished_process(exc):
                continue
            raise ExecutorSweepError(
                f"cannot read {status_path} to sweep uid {uid}: {exc.strerror or exc}"
            ) from exc
        state = ""
        uids: list[int] = []
        for line in status.splitlines():
            if line.startswith("State:"):
                state = line.split(":", 1)[1].strip()[:1]
            elif line.startswith("Uid:"):
                try:
                    uids = [int(part) for part in line.split()[1:4]]
                except ValueError:
                    uids = []
        if state in {"Z", "X"}:
            continue
        if uid in uids:
            pids.append(pid)
    return pids


def kill_user_processes(identity: ExecutorIdentity, *, timeout: float = 10.0) -> int:
    """SIGKILL every process owned by the executor user; return how many remain.

    ``kill(-1, SIGKILL)`` sent BY the executor user reaches every process that
    user owns in one call, including any it detached with ``setsid`` and any
    that keep forking.  A ``/proc`` scan then confirms nothing is left (and
    SIGKILLs a straggler directly).  Never targets root or the harness's own
    uid.

    Fails CLOSED: the returned count is trusted only when the kill helper ran
    and every scan completed.  If the helper fails or cannot be started, or a
    scan cannot verify its result, :class:`ExecutorSweepError` is raised
    instead of a number: a setsid descendant is invisible to the harness's own
    process-group kills, so a sweep whose ``kill -9 -1`` did not run proves
    nothing about it.
    """
    if identity.uid in {0, _euid()}:
        raise ExecutorIsolationError("refusing to sweep processes of root or of the harness user")
    deadline = time.monotonic() + timeout
    while True:
        try:
            result = _run_as(identity, _KILL_ALL_SCRIPT, timeout=10)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ExecutorSweepError(
                f"executor kill helper did not run for uid {identity.uid}: {type(exc).__name__}"
            ) from exc
        if result.returncode != 0:
            raise ExecutorSweepError(
                f"executor kill helper failed for uid {identity.uid} (exit {result.returncode}): "
                f"{result.stderr.decode('utf-8', 'replace').strip()[-500:]}"
            )
        remaining = _pids_owned_by(identity.uid)
        for pid in remaining:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        if remaining:
            time.sleep(0.05)
            remaining = _pids_owned_by(identity.uid)
        if not remaining or time.monotonic() >= deadline:
            return len(remaining)


# --------------------------------------------------------------------------
# The active isolation of this worker process.
# --------------------------------------------------------------------------


def _state_root() -> Path:
    env_root = os.environ.get("LH_HARNESS_STATE_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    return Path.home() / ".lh-harness"


def _lock_path(uid: int) -> Path:
    return _state_root() / f"executor-user-{uid}.lock"


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


class ExecutorIsolation:
    """Executor-user isolation for one worker run (see the module docstring)."""

    def __init__(
        self,
        identity: ExecutorIdentity,
        *,
        run_id: str,
        workspace: Path,
        private_paths: tuple[Path, ...],
        lock_fd: int | None,
    ) -> None:
        self.identity = identity
        self.run_id = run_id
        self.workspace = workspace
        self.private_paths = private_paths
        self._lock_fd = lock_fd
        self.executor_run_dir = Path(identity.home) / _EXECUTOR_DIR_NAME / run_id
        self._closed = False

    # -- paths ----------------------------------------------------------------
    def executor_path(self, *parts: str) -> str:
        return str(self.executor_run_dir.joinpath(*parts))

    @property
    def tmp_dir(self) -> str:
        return self.executor_path("tmp")

    # -- helpers run as the executor ------------------------------------------
    def write_as_executor(self, path: str, data: bytes, *, mode: int = 0o600) -> None:
        """Create/replace ``path`` as the executor user (never through root)."""
        if not _is_within(Path(path), self.executor_run_dir):
            raise ExecutorIsolationError("executor files must live in the executor run directory")
        result = _run_as(self.identity, _WRITE_SCRIPT, path, format(mode, "o"), stdin=data)
        if result.returncode != 0:
            raise ExecutorIsolationError(
                f"could not write {path} as {self.identity.name}: "
                f"{result.stderr.decode('utf-8', 'replace').strip()[-500:]}"
            )

    def child_env(self, role: str | None, source: Mapping[str, str] | None = None) -> dict[str, str]:
        return executor_child_env(
            role,
            os.environ if source is None else source,
            home=self.identity.home,
            user=self.identity.name,
            tmp_dir=self.tmp_dir,
        )

    # -- lifecycle ------------------------------------------------------------
    def sweep(self) -> int:
        """Kill every executor-user process.  Returns the count left (0 = clean).

        Raises :class:`ExecutorSweepError` when the sweep could not verify its
        own result (see :func:`kill_user_processes`); callers must treat that
        as a failed sweep, never as a clean one.
        """
        remaining = kill_user_processes(self.identity)
        if remaining:
            logger.error("executor sweep left %d process(es) of uid %d", remaining, self.identity.uid)
        return remaining

    def prepare_executor_episode(self) -> None:
        """Sweep, then hand the workspace to the executor user.

        The walk runs only after the sweep, so no executor process exists to
        swap a directory for a symlink under it; ``lchown`` never follows a
        link anyway.
        """
        if self.sweep():
            raise ExecutorIsolationError("executor processes survived the sweep; refusing to start an episode")
        _chown_tree(self.workspace, self.identity.uid, self.identity.gid, skip=self.private_paths)
        result = _run_as(self.identity, _MKDIR_SCRIPT, self.tmp_dir, self.executor_path("prompts"))
        if result.returncode != 0:
            raise ExecutorIsolationError(
                f"could not prepare {self.executor_run_dir} as {self.identity.name}"
            )

    def close(self, *, remove_files: bool = True) -> None:
        """Run end: sweep, remove the executor's per-run files, release the lock.

        Fails CLOSED.  The lock is released only after the sweep verified that
        no process of the executor user is left AND the executor run directory
        (prompts, MCP configs, temp files) is actually gone.  Otherwise an
        :class:`ExecutorIsolationError` is raised, the lock is RETAINED so the
        next worker naming this uid fails fast instead of starting beside the
        survivors or the leftover files, and :meth:`release_lock` is the
        caller's explicit way to give it up.  Each failure is reported once;
        a second :meth:`close` is a no-op.
        """
        if self._closed:
            return
        self._closed = True
        failures: list[str] = []
        cause: BaseException | None = None
        remaining = 0
        try:
            remaining = self.sweep()
        except ExecutorIsolationError as exc:
            failures.append(f"executor sweep could not verify its result: {exc}")
            cause = exc
        if remaining:
            failures.append(
                f"{remaining} executor process(es) of uid {self.identity.uid} survived the sweep"
            )
        if not failures and remove_files:
            failures.extend(self._remove_executor_run_dir())
        if failures:
            message = "executor-user cleanup failed at run end: " + "; ".join(failures)
            logger.error("%s (executor-user lock for uid %d retained)", message, self.identity.uid)
            raise ExecutorIsolationError(message) from cause
        self.release_lock()

    def _remove_executor_run_dir(self) -> list[str]:
        """Remove ``executor_run_dir`` as the executor user; return failures."""
        try:
            result = _run_as(self.identity, _RMTREE_SCRIPT, str(self.executor_run_dir))
        except (OSError, subprocess.SubprocessError) as exc:
            return [f"could not remove {self.executor_run_dir}: {type(exc).__name__}"]
        if result.returncode != 0:
            return [
                f"could not remove {self.executor_run_dir} (exit {result.returncode}): "
                f"{result.stderr.decode('utf-8', 'replace').strip()[-500:]}"
            ]
        if os.path.lexists(self.executor_run_dir):
            return [f"{self.executor_run_dir} still exists after removal"]
        return []

    def release_lock(self) -> None:
        """Release the executor-user lock (kept by :meth:`close` on failure)."""
        if self._lock_fd is not None:
            try:
                os.close(self._lock_fd)
            except OSError:
                pass
            self._lock_fd = None


def _chown_tree(root: Path, uid: int, gid: int, *, skip: tuple[Path, ...] = ()) -> None:
    def _apply(path: str) -> None:
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return
        if info.st_uid != uid or info.st_gid != gid:
            os.lchown(path, uid, gid)
        # The owner may need to write a file the harness created read-only.
        if stat.S_ISDIR(info.st_mode) and not info.st_mode & stat.S_IWUSR:
            os.chmod(path, info.st_mode | stat.S_IRWXU)

    _apply(str(root))
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = [d for d in dirnames if not any(_is_within(current / d, p) for p in skip)]
        for name in (*dirnames, *filenames):
            _apply(os.path.join(dirpath, name))


_ACTIVE: ExecutorIsolation | None = None
_ACTIVE_LOCK = threading.Lock()


def current() -> ExecutorIsolation | None:
    """The active isolation, or None when :data:`EXECUTOR_USER_ENV` is unset.

    Fails CLOSED: if the variable is set but this process never activated
    isolation (a library caller that skipped :func:`activate`), an agent
    must not quietly start as the harness user.
    """
    if _ACTIVE is not None:
        return _ACTIVE
    spec = configured_executor_user()
    if spec is None:
        return None
    raise ExecutorIsolationError(
        f"{EXECUTOR_USER_ENV}={spec!r} is set but executor isolation was not activated "
        "for this worker; refusing to start an agent as the harness user"
    )


def activate(
    *,
    run_id: str,
    workspace: str | Path,
    private_paths: Iterable[str | Path],
    tighten_paths: Iterable[str | Path] = (),
) -> ExecutorIsolation | None:
    """Validate and enable executor isolation for this worker, or return None.

    ``private_paths`` must be unreadable by the executor user and must not
    overlap the workspace.  ``tighten_paths`` (a subset the harness owns, such
    as the run directory) are ``chmod 0700``-ed first.  Raises
    :class:`ExecutorIsolationError` with an actionable message on any failure.
    """
    global _ACTIVE
    spec = configured_executor_user()
    if spec is None:
        return None
    if not sys.platform.startswith("linux"):
        raise ExecutorIsolationError(f"{EXECUTOR_USER_ENV} is supported on Linux only")
    identity = resolve_identity(spec)
    if identity.uid == 0:
        raise ExecutorIsolationError(f"{EXECUTOR_USER_ENV} must not be root")
    if identity.uid == os.geteuid():
        raise ExecutorIsolationError(
            f"{EXECUTOR_USER_ENV}={spec!r} is the harness's own user; name a different, dedicated user"
        )

    # Capability check: the harness must be able to switch to the user.
    try:
        probe = _run_as(identity, _ID_SCRIPT)
    except PermissionError as exc:
        raise ExecutorIsolationError(
            f"{EXECUTOR_USER_ENV}={spec!r} is set but the harness cannot switch users "
            "(it needs CAP_SETUID and CAP_SETGID, for example root in a user-namespaced container)"
        ) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise ExecutorIsolationError(
            f"cannot start a process as {identity.name}: {type(exc).__name__}"
        ) from exc
    if probe.returncode != 0 or probe.stdout.split() != [str(identity.uid).encode(), str(identity.gid).encode()]:
        raise ExecutorIsolationError(f"cannot start a process as {identity.name}")

    home = Path(identity.home)
    try:
        home_info = home.stat()
    except OSError as exc:
        raise ExecutorIsolationError(f"home directory of {identity.name} ({home}) does not exist") from exc
    if not stat.S_ISDIR(home_info.st_mode) or home_info.st_uid != identity.uid:
        raise ExecutorIsolationError(f"home directory of {identity.name} ({home}) must be a directory it owns")

    workspace_path = Path(workspace).expanduser().resolve()
    private = tuple(Path(p).expanduser().resolve() for p in private_paths)
    for path in private:
        if _is_within(workspace_path, path) or _is_within(path, workspace_path):
            raise ExecutorIsolationError(
                f"the workspace {workspace_path} and the private harness path {path} overlap; "
                "with an executor user, keep the runs root and state root outside the workspace"
            )

    lock_fd = _acquire_lock(identity.uid)
    try:
        for path in tighten_paths:
            resolved = Path(path).expanduser().resolve()
            try:
                info = resolved.stat()
            except FileNotFoundError:
                continue
            if info.st_uid == os.geteuid() and stat.S_ISDIR(info.st_mode):
                os.chmod(resolved, 0o700)

        existing = [str(p) for p in private if p.exists()]
        if existing:
            result = _run_as(identity, _PROBE_SCRIPT, *existing)
            readable = [
                line[2:]
                for line in result.stdout.decode("utf-8", "replace").splitlines()
                if line.startswith("R ")
            ]
            if result.returncode != 0 or readable:
                raise ExecutorIsolationError(
                    f"the executor user {identity.name} can read harness-private paths: "
                    f"{', '.join(readable) or '(probe failed)'}; make them mode 0700"
                )

        isolation = ExecutorIsolation(
            identity,
            run_id=run_id,
            workspace=workspace_path,
            private_paths=private,
            lock_fd=lock_fd,
        )
        # Clean slate, then confirm the executor can use the workspace.
        isolation.prepare_executor_episode()
        result = _run_as(identity, _WRITE_PROBE_SCRIPT, str(workspace_path))
        if result.returncode != 0:
            raise ExecutorIsolationError(
                f"the executor user {identity.name} cannot write the workspace {workspace_path}; "
                "every parent directory must be traversable by it"
            )
    except BaseException:
        os.close(lock_fd)
        raise

    # The harness's own git calls (and a non-scrubbed auditor's) must accept
    # the executor-owned workspace.
    for key, value in git_safe_directory_overrides(
        {k: v for k, v in os.environ.items() if k.startswith("GIT_CONFIG_")},
        [str(workspace_path)],
    ).items():
        if value is not None:
            os.environ[key] = value

    with _ACTIVE_LOCK:
        _ACTIVE = isolation
    from .utils.process_group import register_exit_sweep

    register_exit_sweep(isolation.sweep)
    return isolation


def deactivate() -> None:
    """Run end: sweep, clean up and release (idempotent).

    Raises :class:`ExecutorIsolationError` when the cleanup could not be
    verified (see :meth:`ExecutorIsolation.close`); the active isolation is
    dropped either way, and the executor-user lock stays held in this process
    until it exits so a later worker on that uid cannot start beside what was
    left behind.
    """
    global _ACTIVE
    with _ACTIVE_LOCK:
        isolation, _ACTIVE = _ACTIVE, None
    if isolation is not None:
        from .utils.process_group import unregister_exit_sweep

        unregister_exit_sweep(isolation.sweep)
        isolation.close()


def _acquire_lock(uid: int) -> int:
    import fcntl

    path = _lock_path(uid)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in {errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES}:
            raise ExecutorIsolationError(
                f"another worker is already using executor uid {uid}; "
                "the executor user must be dedicated to one worker at a time"
            ) from exc
        raise
    return fd


def sweep_after_worker_exit(
    *,
    wait_seconds: float = 30.0,
    on_result: Callable[[str, int | None], None] | None = None,
) -> threading.Thread | None:
    """Supervisor side: after signalling a worker, sweep its executor user.

    A worker killed with SIGKILL cannot sweep for itself, and a process its
    executor detached with ``setsid`` is outside the signalled group.  This
    waits (in a daemon thread) until no worker holds the executor-user lock,
    then holds the lock while it kills every process of that user, so it can
    never kill the executor of a worker that is still running.

    Returns the sweep thread, or None when there is no executor user to sweep
    (none configured, non-Linux, or the executor user is this process).
    ``on_result(state, remaining)`` reports the sweep's outcome to the caller
    that needs it: ``"clean"`` (verified zero), ``"survivors"`` (``remaining``
    processes left), ``"unknown"`` (the sweep could not verify its result --
    never a clean sweep), ``"failed"`` (the sweep raised), ``"timeout"``
    (the worker's lock was never released), or ``"unavailable"`` (the lock
    file could not be opened).  Only ``"clean"`` is a completed cleanup.
    """
    spec = configured_executor_user()
    if spec is None or not sys.platform.startswith("linux"):
        return None
    try:
        identity = resolve_identity(spec)
    except ExecutorIsolationError:
        return None
    if identity.uid in {0, _euid()}:
        return None

    def _report(state: str, remaining: int | None = None) -> None:
        if on_result is not None:
            try:
                on_result(state, remaining)
            except Exception:  # noqa: BLE001 - reporting must not kill the sweep thread
                logger.warning("executor sweep result callback raised; outcome was %s", state)

    def _worker() -> None:
        import fcntl

        deadline = time.monotonic() + wait_seconds
        try:
            fd = os.open(
                str(_lock_path(identity.uid)),
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
            )
        except OSError:
            _report("unavailable")
            return
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        _report("timeout")
                        return
                    time.sleep(0.1)
            try:
                remaining = kill_user_processes(identity)
            except ExecutorSweepError as exc:
                # Unknown, not clean: the supervisor must not read this as a
                # verified sweep.
                logger.error("executor sweep after worker exit could not verify its result: %s", exc)
                _report("unknown")
            except Exception as exc:  # noqa: BLE001 - best effort, never raise in a thread
                logger.warning("executor sweep after worker exit failed: %s", type(exc).__name__)
                _report("failed")
            else:
                if remaining:
                    logger.error(
                        "executor sweep after worker exit left %d process(es) of uid %d",
                        remaining,
                        identity.uid,
                    )
                _report("survivors" if remaining else "clean", remaining)
        finally:
            os.close(fd)

    thread = threading.Thread(target=_worker, name="lh-executor-sweep", daemon=True)
    thread.start()
    return thread


__all__ = [
    "EXECUTOR_USER_ENV",
    "GATEWAY_KEY_ENV",
    "ExecutorIdentity",
    "ExecutorIsolation",
    "ExecutorIsolationCleanupError",
    "ExecutorIsolationError",
    "ExecutorSweepError",
    "activate",
    "configured_executor_user",
    "current",
    "deactivate",
    "executor_child_env",
    "git_safe_directory_overrides",
    "is_workspace_writer_role",
    "kill_user_processes",
    "resolve_identity",
    "sweep_after_worker_exit",
]
