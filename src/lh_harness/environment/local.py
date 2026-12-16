from __future__ import annotations

import asyncio
import contextlib
import os
import shlex
import shutil
import signal
import stat
import sys
import time
from pathlib import Path

from ..types import DEFAULT_TMP_DIR, ExecResult
from ..credential_mask import mask_credentials, mask_credentials_bytes
from ..supervisor.control_bus import _ensure_dir_fd_nofollow, _open_private_regular_at
from ..trajectory_artifacts import StreamingTrajectoryArtifactWriter
from ..utils.process_group import (
    kill_process_group,
    signal_process_group,
    track_process_group,
    untrack_process_group,
)


# Agent CLIs can emit very large tool results or base64 screenshots.  Keep the
# useful tail (which contains the final assistant/result records) while
# bounding both the in-memory ExecResult and the live dashboard trajectory.
_MAX_STDOUT_CAPTURE_BYTES = 32 * 1024 * 1024
_MAX_STDERR_CAPTURE_BYTES = 4 * 1024 * 1024
_MAX_LIVE_TRAJECTORY_BYTES = 16 * 1024 * 1024
_TEE_COMPACTION_SLACK_BYTES = 1024 * 1024


def _append_bounded_tail(buffer: bytearray, chunk: bytes, limit: int) -> None:
    if not chunk or limit <= 0:
        return
    if len(chunk) >= limit:
        buffer[:] = chunk[-limit:]
        return
    overflow = len(buffer) + len(chunk) - limit
    if overflow > 0:
        del buffer[:overflow]
    buffer.extend(chunk)


def _open_trajectory_file(path: Path):
    """Open a live trajectory below an anchored, no-follow parent directory.

    The worker/agent can write the run tree while the dashboard reads it. A
    normal ``path.parent.mkdir(); open(path, 'wb')`` sequence would follow a
    swapped ``round_*`` or ``logs`` symlink and redirect screenshots/tool
    traces outside the run. Keep the parent descriptor anchored through the
    open, then retain only the file descriptor used by the tee.
    """

    parent_fd = _ensure_dir_fd_nofollow(path.parent)
    fd: int | None = None
    try:
        fd = _open_private_regular_at(
            parent_fd,
            path.name,
            os.O_WRONLY,
            mode=0o600,
        )
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise OSError("trajectory file is not a private regular file")
        # Truncate only after the regular-file/unique-inode check. Passing
        # O_TRUNC into the open would damage an external hard-link alias
        # before we had a chance to reject it.
        os.ftruncate(fd, 0)
        handle = os.fdopen(fd, "wb", buffering=0)
        fd = None
        return handle
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.close(parent_fd)
        except OSError:
            pass


class LocalEnvironment:
    def __init__(self, tmp_dir: str | None = None) -> None:
        # Library usage falls back to user-scoped scratch storage.
        self._tmp_dir = Path(tmp_dir).expanduser() if tmp_dir else Path(DEFAULT_TMP_DIR)

    @property
    def staging_dir(self) -> Path:
        """Where callers may stage files before uploading them into this env."""
        return self._tmp_dir

    async def exec(
        self,
        command: str,
        timeout: int = 30,
        tee_path: str | None = None,
        no_output_stall_seconds: int | float | None = None,
        child_env: dict[str, str] | None = None,
        run_as=None,
    ) -> ExecResult:
        """Run ``command``, enforcing both a total budget and a stall watchdog.

        ``child_env`` REPLACES the child's environment wholesale when given:
        the child then sees exactly those variables and nothing else, rather
        than the parent's environment with a few names removed.  This is how
        the auditor gets an environment built from scratch, so a credential
        the harness does not know about cannot reach it by omission.

        ``no_output_stall_seconds`` is the stalled-episode detector: if the
        child produces NO stdout or stderr bytes for that long, it is killed
        immediately and the result carries ``termination_reason="stall"``.
        The 09-16 fleet evidence (six 3600 s executor timeouts with empty
        runtime_signals interleaved with 76 s completions on the same
        workspace/role) shows a hung agent CLI is SILENT, while a working one
        emits stream-json records continuously.  Wall-clock slowness is
        therefore distinguished from a hang by OUTPUT PROGRESS, not duration:
        a slow episode keeps the watchdog fed, a hung one trips it.  ``None``
        (the default) disables the watchdog so non-agent callers keep the old
        semantics.

        ``run_as`` (a :class:`lh_harness.role_isolation.ExecutorIdentity`)
        starts the child as that OS user (``user``/``group``/``extra_groups``)
        and requires an explicit ``child_env``.  On timeout, stall or
        cancellation every process of that user is killed, not only the
        child's process group: a ``setsid`` descendant leaves the group.
        """
        if run_as is not None and child_env is None:
            raise ValueError("run_as requires an explicit child_env")
        user_kwargs: dict[str, object] = run_as.popen_kwargs() if run_as is not None else {}
        start = time.monotonic()
        proc = None
        io_task: asyncio.Task[None] | None = None
        stdout_chunks = bytearray()
        stderr_chunks = bytearray()
        # The watchdog and the reader cooperate through this event: every
        # consumed byte sets it, which resets the watchdog's silent window.
        stall_event: asyncio.Event | None = (
            asyncio.Event() if no_output_stall_seconds is not None else None
        )
        stall_fired = False
        try:
            # The Web bearer token protects the supervisor control plane.  An
            # embedded ``run --dashboard`` executes agent CLIs directly from
            # this process, so relying only on the standalone supervisor's
            # worker sanitisation would expose that credential to the agent.
            #
            # A caller-supplied ``child_env`` REPLACES this mapping wholesale:
            # the child then sees exactly the variables it was given, so an
            # environment built from scratch (the auditor's) cannot be
            # diluted by the parent's.
            if child_env is None:
                child_env = os.environ.copy()
                child_env.pop("LH_HARNESS_WEB_TOKEN", None)
            else:
                child_env = dict(child_env)
                child_env.pop("LH_HARNESS_WEB_TOKEN", None)
            proc = await asyncio.create_subprocess_shell(
                command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                # Own session, so one killpg reaps the agent CLI and everything
                # it spawned. It also detaches the child from our terminal, so
                # Ctrl+C never reaches it, so every exit path below must kill it.
                start_new_session=True,
                env=child_env,
                # Claude Code emits one JSON object per line in stream-json mode.
                # A single line (e.g. a tool_result carrying a base64 screenshot)
                # can far exceed asyncio's default 64KB StreamReader limit and
                # truncate the trajectory. Raise the limit so full lines survive.
                limit=64 * 1024 * 1024,
                **user_kwargs,
            )
            track_process_group(proc.pid)
            # Always drain incrementally. Besides powering the live dashboard,
            # this leaves the bytes already received available if a timeout or
            # cancellation happens before the child exits normally.
            io_task = asyncio.create_task(
                self._communicate_streaming(
                    proc,
                    tee_path,
                    stdout_chunks,
                    stderr_chunks,
                    stall_event=stall_event,
                )
            )

            async def _stall_watchdog() -> None:
                """Kill the child after a silent window; report 'stall'."""
                nonlocal stall_fired
                assert stall_event is not None
                while True:
                    stall_event.clear()
                    try:
                        await asyncio.wait_for(
                            stall_event.wait(), timeout=no_output_stall_seconds
                        )
                    except asyncio.TimeoutError:
                        stall_fired = True
                        await self._terminate(proc, run_as)
                        return
                    # Output arrived; arm the next silent window.

            watchdog_task = (
                asyncio.create_task(_stall_watchdog())
                if stall_event is not None
                else None
            )
            try:
                await asyncio.wait_for(asyncio.shield(io_task), timeout=timeout)
            finally:
                if watchdog_task is not None:
                    watchdog_task.cancel()
                    with contextlib.suppress(
                        asyncio.CancelledError, asyncio.TimeoutError
                    ):
                        await asyncio.wait_for(watchdog_task, timeout=5)
            if stall_fired:
                # The watchdog killed the child; _communicate_streaming saw EOF
                # and is draining the tail.  Collect it before reporting.
                await self._finish_io(io_task)
                # easybutt0n-415: stderr is persisted as the episode's error /
                # stderr_tail; mask the assembled text (chunk-wise masking
                # could split a value across a read boundary).
                captured_stderr = mask_credentials(
                    bytes(stderr_chunks).decode("utf-8", errors="replace")
                )
                stall_seconds = float(no_output_stall_seconds or 0)
                stall_message = (
                    f"Stalled execution detected: no output for {stall_seconds:g}s "
                    f"(termination_reason=stall)"
                )
                return ExecResult(
                    stdout=bytes(stdout_chunks).decode("utf-8", errors="replace"),
                    stderr=(captured_stderr + "\n" + stall_message).lstrip("\n"),
                    exit_code=proc.returncode if proc.returncode is not None else -1,
                    duration_ms=int((time.monotonic() - start) * 1000),
                    termination_reason="stall",
                )
            return ExecResult(
                stdout=bytes(stdout_chunks).decode("utf-8", errors="replace"),
                stderr=mask_credentials(bytes(stderr_chunks).decode("utf-8", errors="replace")),
                exit_code=proc.returncode if proc.returncode is not None else -1,
                duration_ms=int((time.monotonic() - start) * 1000),
            )
        except asyncio.TimeoutError:
            await self._terminate(proc, run_as)
            await self._finish_io(io_task)
            captured_stderr = mask_credentials(
                bytes(stderr_chunks).decode("utf-8", errors="replace")
            )
            timeout_message = f"Command timed out after {timeout}s"
            return ExecResult(
                stdout=bytes(stdout_chunks).decode("utf-8", errors="replace"),
                stderr=(captured_stderr + "\n" + timeout_message).lstrip("\n"),
                exit_code=-1,
                duration_ms=int((time.monotonic() - start) * 1000),
                termination_reason="timeout",
            )
        except BaseException:
            # Covers Ctrl+C and task cancellation: kill the agent before the
            # exception unwinds, or it keeps running with no parent.
            await self._terminate(proc, run_as)
            await self._finish_io(io_task)
            raise
        finally:
            if proc is not None:
                untrack_process_group(proc.pid)

    @classmethod
    async def _terminate(cls, proc, run_as=None) -> None:
        """Kill the agent; with ``run_as``, also every process of that user."""
        try:
            await cls._terminate_group(proc)
        finally:
            if run_as is not None:
                from ..role_isolation import kill_user_processes

                # Blocking but bounded; run it off the event loop.  Shielded
                # so a second cancellation cannot skip the sweep.
                with contextlib.suppress(Exception):
                    await asyncio.shield(asyncio.to_thread(kill_user_processes, run_as))

    @staticmethod
    async def _terminate_group(proc) -> None:
        """SIGTERM the agent's whole group, escalating to SIGKILL if it lingers."""
        if proc is None or proc.returncode is not None:
            return
        signal_process_group(proc.pid, signal.SIGTERM)
        try:
            # Shielded because this often runs while a CancelledError propagates,
            # and an unshielded await would be cancelled before the child exits.
            await asyncio.shield(asyncio.wait_for(proc.wait(), timeout=5))
        except asyncio.TimeoutError:
            signal_process_group(proc.pid, signal.SIGKILL)
            with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
                await asyncio.shield(asyncio.wait_for(proc.wait(), timeout=5))
        except asyncio.CancelledError:
            # Cancelled again mid-wait: fall back to the blocking sweep so the
            # agent cannot outlive us.
            kill_process_group(proc.pid)

    @staticmethod
    async def _finish_io(io_task: asyncio.Task[None] | None) -> None:
        if io_task is None or io_task.done():
            return
        with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(io_task), timeout=5)

    @staticmethod
    async def _communicate_streaming(
        proc,
        tee_path: str | None,
        stdout_chunks: bytearray,
        stderr_chunks: bytearray,
        stall_event: asyncio.Event | None = None,
    ) -> None:
        """Drain both streams while optionally teeing stdout to a live file.

        stdout is written incrementally (one line at a time) so an external
        reader (the dashboard) sees the agent's stream-json trajectory grow
        live. The caller owns the chunk lists, so partial output survives even
        when the wait is interrupted by timeout or cancellation.

        Every byte consumed on either stream sets ``stall_event`` (when the
        caller supplied one), feeding the exec() stall watchdog: output
        progress is the liveness signal that separates a slowly-working agent
        from a hung one.
        """
        path = Path(tee_path) if tee_path else None

        async def _read_stdout() -> None:
            # Open in binary truncating mode once at episode start. Every later
            # save is guarded against replacing this partial stream with empty
            # output.
            fh = _open_trajectory_file(path) if path is not None else None
            artifact_writer = (
                StreamingTrajectoryArtifactWriter.from_live_path(path)
                if path is not None
                else None
            )
            tee_tail = bytearray()
            tee_size = 0
            compact_after = _MAX_LIVE_TRAJECTORY_BYTES
            try:
                while True:
                    line = await proc.stdout.readline()
                    if not line:
                        break
                    if stall_event is not None:
                        stall_event.set()
                    _append_bounded_tail(stdout_chunks, line, _MAX_STDOUT_CAPTURE_BYTES)
                    # easybutt0n-415: the live trajectory file and the streaming
                    # artifact writer are disk writes, so they receive the masked
                    # line.  (The in-memory stdout above stays raw: adapters apply
                    # their own redaction to it, and every manager write site masks
                    # again before disk -- both layers are idempotent.)
                    masked_line = mask_credentials_bytes(line)
                    if fh is not None:
                        try:
                            _append_bounded_tail(tee_tail, masked_line, _MAX_LIVE_TRAJECTORY_BYTES)
                            fh.write(masked_line)
                            tee_size += len(masked_line)
                            if tee_size > compact_after:
                                # Keep the most recent complete-ish JSONL tail.
                                # The first retained line may be partial; all
                                # trajectory parsers deliberately skip malformed
                                # records and continue with later complete lines.
                                fh.seek(0)
                                fh.write(tee_tail)
                                fh.truncate()
                                tee_size = len(tee_tail)
                                compact_after = _MAX_LIVE_TRAJECTORY_BYTES + _TEE_COMPACTION_SLACK_BYTES
                        except OSError:
                            pass
                    if artifact_writer is not None:
                        try:
                            artifact_writer.consume_line(line)
                        except (OSError, ValueError):
                            # Raw provider output is still the authoritative
                            # diagnostic stream. A screenshot persistence error
                            # must not deadlock or abort the agent process.
                            artifact_writer = None
            finally:
                if fh is not None:
                    fh.close()

        async def _read_stderr() -> None:
            while True:
                chunk = await proc.stderr.read(64 * 1024)
                if not chunk:
                    return
                if stall_event is not None:
                    stall_event.set()
                _append_bounded_tail(stderr_chunks, chunk, _MAX_STDERR_CAPTURE_BYTES)

        await asyncio.gather(_read_stdout(), _read_stderr(), proc.wait())

    async def screenshot(self) -> bytes:
        self._tmp_dir.mkdir(parents=True, exist_ok=True)
        path = self._tmp_dir / "_lh_harness_screenshot.png"
        try:
            path.unlink(missing_ok=True)
        except OSError:
            return b""
        quoted_path = shlex.quote(str(path))
        command = (
            f"screencapture -x {quoted_path} 2>/dev/null"
            if sys.platform == "darwin"
            else (
                f"gnome-screenshot -f {quoted_path} 2>/dev/null || "
                f"import -window root {quoted_path} 2>/dev/null"
            )
        )
        result = await self.exec(command, timeout=10)
        if result is not None and result.exit_code != 0:
            return b""
        return path.read_bytes() if path.exists() else b""

    async def upload(self, local_path: str, remote_path: str) -> None:
        Path(remote_path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(local_path, remote_path)

    async def download(self, remote_path: str, local_path: str) -> None:
        Path(local_path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(remote_path, local_path)
