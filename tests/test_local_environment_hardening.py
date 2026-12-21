from __future__ import annotations

import asyncio
import contextlib
import shlex
from pathlib import Path

import pytest

from lh_harness import role_isolation
from lh_harness.environment.local import (
    CANCELLED_CLEANUP_FAILURE_ATTR,
    LocalEnvironment,
    _open_trajectory_file,
)


def test_trajectory_writer_rejects_symlinked_parent(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    run = tmp_path / "run"
    run.mkdir()
    (run / "rounds").symlink_to(outside, target_is_directory=True)

    with pytest.raises(OSError):
        _open_trajectory_file(run / "rounds" / "trajectory.jsonl")

    assert not (outside / "trajectory.jsonl").exists()


def test_trajectory_writer_rejects_hardlink_without_truncating_alias(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    target = tmp_path / "outside-trajectory.jsonl"
    target.write_bytes(b"private trajectory")
    try:
        (run / "trajectory.jsonl").hardlink_to(target)
    except OSError:
        pytest.skip("filesystem does not support hard links")

    with pytest.raises(OSError):
        _open_trajectory_file(run / "trajectory.jsonl")

    assert target.read_bytes() == b"private trajectory"


async def _capture_screenshot_command(env: LocalEnvironment, monkeypatch) -> str:
    captured: list[str] = []

    async def fake_exec(command: str, **_kwargs):
        captured.append(command)
        return None

    monkeypatch.setattr(env, "exec", fake_exec)
    await env.screenshot()
    return captured[0]


def test_screenshot_path_is_shell_quoted(tmp_path: Path, monkeypatch) -> None:
    # A caller-controlled scratch directory must not become shell syntax in
    # the fallback screenshot command.
    unsafe = tmp_path / "scratch;touch pwned"
    unsafe.mkdir()
    command = asyncio.run(_capture_screenshot_command(LocalEnvironment(str(unsafe)), monkeypatch))

    expected = shlex.quote(str(unsafe / "_lh_harness_screenshot.png"))
    assert expected in command
    assert f"-f {unsafe / '_lh_harness_screenshot.png'}" not in command


def test_embedded_agent_does_not_inherit_web_control_token(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class EmptyStream:
        async def readline(self) -> bytes:
            return b""

        async def read(self, _limit: int) -> bytes:
            return b""

    class FakeProcess:
        pid = 4242
        returncode = 0
        stdout = EmptyStream()
        stderr = EmptyStream()

        async def wait(self) -> int:
            return self.returncode

    async def launch(*_args, **kwargs):
        captured.update(kwargs)
        return FakeProcess()

    monkeypatch.setenv("LH_HARNESS_WEB_TOKEN", "control-secret")
    monkeypatch.setattr(asyncio, "create_subprocess_shell", launch)
    monkeypatch.setattr("lh_harness.environment.local.track_process_group", lambda _pid: None)
    monkeypatch.setattr("lh_harness.environment.local.untrack_process_group", lambda _pid: None)

    result = asyncio.run(LocalEnvironment().exec("agent-command"))

    assert result.exit_code == 0
    child_env = captured.get("env")
    assert isinstance(child_env, dict)
    assert child_env.get("LH_HARNESS_WEB_TOKEN") is None


# ---------------------------------------------------------------------------
# Finding 5 (review 7883461221): _terminate() must not return normally when
# the executor-user sweep failed or could not verify its result, and must not
# break asyncio cancellation while doing so.
# ---------------------------------------------------------------------------

_RUN_AS = role_isolation.ExecutorIdentity("exec", 4242, 4242, (), "/home/exec")
_CHILD_ENV = {"PATH": "/usr/bin:/bin"}


class _HangingProcess:
    """A child that never exits on its own until its group is signalled.

    ``signal_process_group`` (patched in :func:`_arm_hanging_child`) sets
    ``returncode``, so the real ``_terminate_group`` sees the child exit on
    its first wait instead of burning the 5 s SIGTERM -> SIGKILL escalation.
    """

    pid = 424242

    class _Stream:
        """Silent until the process is signalled, then EOF."""

        def __init__(self, owner: "_HangingProcess") -> None:
            self._owner = owner

        async def readline(self) -> bytes:
            while self._owner.returncode is None:
                await asyncio.sleep(0.01)
            return b""

        async def read(self, _limit: int) -> bytes:
            return await self.readline()

    def __init__(self) -> None:
        self.stdout = self._Stream(self)
        self.stderr = self._Stream(self)
        self.returncode: int | None = None

    async def wait(self) -> int:
        while self.returncode is None:
            await asyncio.sleep(0.01)
        return self.returncode


def _arm_hanging_child(monkeypatch: pytest.MonkeyPatch) -> list[_HangingProcess]:
    """Make ``exec`` launch a hanging child whose group kill reaps it.

    Returns the registry of live fake processes: append a hand-built
    ``_HangingProcess`` to it so a direct ``_terminate`` call reaps that one
    too (otherwise the real 5 s SIGTERM -> SIGKILL escalation runs).
    """
    launched: list[_HangingProcess] = []

    async def launch(*_args, **kwargs):
        proc = _HangingProcess()
        launched.append(proc)
        return proc

    def signal_group(pid, sig):
        # The agent's group died; a setsid descendant (the sweep's job) did not.
        for proc in launched:
            if proc.pid == pid:
                proc.returncode = -sig

    monkeypatch.setattr(asyncio, "create_subprocess_shell", launch)
    monkeypatch.setattr("lh_harness.environment.local.track_process_group", lambda _pid: None)
    monkeypatch.setattr("lh_harness.environment.local.untrack_process_group", lambda _pid: None)
    monkeypatch.setattr("lh_harness.environment.local.signal_process_group", signal_group)
    monkeypatch.setattr("lh_harness.environment.local.kill_process_group", lambda _pid: None)
    return launched


def _patch_sweep(monkeypatch: pytest.MonkeyPatch, *, result: int | None = 0, raises: BaseException | None = None) -> list[object]:
    calls: list[object] = []

    def fake_kill_user_processes(identity, **kwargs):
        calls.append(identity)
        if raises is not None:
            raise raises
        assert result is not None
        return result

    monkeypatch.setattr(role_isolation, "kill_user_processes", fake_kill_user_processes)
    return calls


def test_terminate_clean_sweep_returns_normally(monkeypatch) -> None:
    calls = _patch_sweep(monkeypatch, result=0)
    launched = _arm_hanging_child(monkeypatch)
    proc = _HangingProcess()
    launched.append(proc)

    async def scenario() -> object:
        return await LocalEnvironment._terminate(proc, _RUN_AS)

    assert asyncio.run(scenario()) == 0, "a verified clean sweep returns 0"
    assert calls == [_RUN_AS]


def test_terminate_without_run_as_never_sweeps(monkeypatch) -> None:
    calls = _patch_sweep(monkeypatch, result=0)
    launched = _arm_hanging_child(monkeypatch)
    proc = _HangingProcess()
    launched.append(proc)

    async def scenario() -> object:
        return await LocalEnvironment._terminate(proc, None)

    assert asyncio.run(scenario()) is None
    assert calls == []


@pytest.mark.parametrize("sweep", ["raises", "nonzero"], ids=["sweep-raises", "sweep-nonzero"])
def test_timeout_surfaces_isolation_cleanup_failure(monkeypatch, caplog, sweep: str) -> None:
    # The sweep either could not verify its result or left processes behind;
    # the timeout result must say so instead of reading like a clean one.
    _arm_hanging_child(monkeypatch)
    if sweep == "raises":
        _patch_sweep(monkeypatch, raises=role_isolation.ExecutorSweepError("cannot enumerate /proc"))
    else:
        _patch_sweep(monkeypatch, result=2)

    async def scenario() -> object:
        return await LocalEnvironment().exec(
            "agent-command", timeout=1, child_env=_CHILD_ENV, run_as=_RUN_AS
        )

    with caplog.at_level("ERROR", logger="lh_harness.environment.local"):
        result = asyncio.run(scenario())
    assert result.termination_reason == "timeout"
    assert "isolation_cleanup_error" in result.stderr
    if sweep == "raises":
        assert "could not verify" in result.stderr and "cannot enumerate /proc" in result.stderr
    else:
        assert "2 executor-user process(es)" in result.stderr
    assert any("isolation cleanup" in record.getMessage() for record in caplog.records)


def test_stall_surfaces_isolation_cleanup_failure(monkeypatch) -> None:
    _arm_hanging_child(monkeypatch)
    _patch_sweep(monkeypatch, raises=role_isolation.ExecutorSweepError("kill helper failed"))

    async def scenario() -> object:
        return await LocalEnvironment().exec(
            "agent-command",
            timeout=30,
            no_output_stall_seconds=1,
            child_env=_CHILD_ENV,
            run_as=_RUN_AS,
        )

    result = asyncio.run(scenario())
    assert result.termination_reason == "stall"
    assert "isolation_cleanup_error" in result.stderr


@pytest.mark.parametrize("sweep", ["raises", "nonzero"], ids=["sweep-raises", "sweep-nonzero"])
def test_cancellation_with_failed_cleanup_still_cancels_and_records_it(monkeypatch, caplog, sweep: str) -> None:
    # Ctrl+C / task cancellation must still surface as CancelledError; the
    # cleanup failure rides along on the exception and in the log, never as a
    # different exception type and never silently dropped.
    _arm_hanging_child(monkeypatch)
    if sweep == "raises":
        _patch_sweep(monkeypatch, raises=role_isolation.ExecutorSweepError("cannot enumerate /proc"))
    else:
        _patch_sweep(monkeypatch, result=2)

    async def scenario() -> tuple[asyncio.Task, BaseException | None]:
        task = asyncio.ensure_future(
            LocalEnvironment().exec("agent-command", timeout=3600, child_env=_CHILD_ENV, run_as=_RUN_AS)
        )
        await asyncio.sleep(0.05)
        task.cancel()
        caught: BaseException | None = None
        try:
            await task
        except asyncio.CancelledError as exc:
            caught = exc
        return task, caught

    task, caught = asyncio.run(scenario())
    assert task.cancelled(), "cancellation must stay a cancellation"
    assert isinstance(caught, asyncio.CancelledError)
    # The failure rode along on the cancellation and was recorded, not dropped.
    assert isinstance(getattr(caught, CANCELLED_CLEANUP_FAILURE_ATTR, None), role_isolation.ExecutorIsolationCleanupError)
    assert any("isolation cleanup" in record.getMessage() for record in caplog.records)


def test_second_cancellation_does_not_skip_the_sweep(monkeypatch) -> None:
    # The sweep is shielded: a cancellation arriving while it runs must not
    # skip it, and its failure must still be recorded.
    _arm_hanging_child(monkeypatch)
    calls = _patch_sweep(monkeypatch, raises=role_isolation.ExecutorSweepError("unknown"))
    started = asyncio.Event()

    real_fake = role_isolation.kill_user_processes

    def slow_then_fail(identity, **kwargs):
        started.set()
        return real_fake(identity, **kwargs)

    monkeypatch.setattr(role_isolation, "kill_user_processes", slow_then_fail)

    async def scenario() -> None:
        task = asyncio.ensure_future(
            LocalEnvironment().exec("agent-command", timeout=3600, child_env=_CHILD_ENV, run_as=_RUN_AS)
        )
        await asyncio.sleep(0.05)
        task.cancel()
        await started.wait()
        task.cancel()  # second cancellation while the shielded sweep runs
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert calls == [_RUN_AS], "the sweep ran exactly once despite the second cancellation"


def test_terminate_directly_raises_cleanup_error(monkeypatch) -> None:
    launched = _arm_hanging_child(monkeypatch)
    _patch_sweep(monkeypatch, raises=role_isolation.ExecutorSweepError("cannot enumerate /proc"))
    proc = _HangingProcess()
    launched.append(proc)

    async def scenario() -> None:
        await LocalEnvironment._terminate(proc, _RUN_AS)

    with pytest.raises(role_isolation.ExecutorIsolationCleanupError, match="could not verify"):
        asyncio.run(scenario())

    _patch_sweep(monkeypatch, result=1)
    proc2 = _HangingProcess()
    launched.append(proc2)

    async def scenario_nonzero() -> None:
        await LocalEnvironment._terminate(proc2, _RUN_AS)

    with pytest.raises(role_isolation.ExecutorIsolationCleanupError, match="1 executor-user process"):
        asyncio.run(scenario_nonzero())
