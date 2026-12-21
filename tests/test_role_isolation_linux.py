"""Executor-user isolation on a real Linux kernel (needs root; skipped otherwise).

Drives the real adapter episode path (``CommandAgentAdapter.run_episode`` on a
``LocalEnvironment``) with ``LH_HARNESS_EXECUTOR_USER`` set, and proves that:

*   an executor-user shell cannot read the auditor's rendered MCP config, the
    auditor's ``/proc/<pid>/environ``, the harness's own environ, the web
    token file or the run directory, and its environment holds neither the
    web token nor the auditor's gateway key;
*   it can write the workspace, and git run by the harness still accepts the
    executor-owned workspace;
*   a process it detached with ``setsid`` survives its episode's group kill
    but is gone before the auditor episode starts.

Every key is a synthetic placeholder.  Run it as root in a throwaway
container, for example::

    docker run --rm --init -v "$PWD":/src:ro python:3.12-slim sh -c \\
      'cp -r /src /w && cd /w && pip install -q -e .[test] && \\
       python -m pytest -s -v tests/test_role_isolation_linux.py'
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")

from lh_harness import role_isolation  # noqa: E402
from lh_harness.adapters.cli_agent import CommandAgentAdapter  # noqa: E402
from lh_harness.environment.local import LocalEnvironment  # noqa: E402
from lh_harness.mcp_profiles import GATEWAY_KEY_ENV, render_mcp_config, resolve_profile  # noqa: E402
from lh_harness.types import EpisodeBudget  # noqa: E402

EXECUTOR_USER = "lhh-exec-test"


def _dummy(label: str) -> str:
    return "-".join(("dummy", label, "placeholder", "value"))


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


@pytest.fixture
def restore_environ():
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)
    role_isolation.deactivate()


@pytest.fixture
def executor_user():
    import pwd

    try:
        pwd.getpwnam(EXECUTOR_USER)
    except KeyError:
        if shutil.which("useradd") is None:
            pytest.skip("useradd not available")
        subprocess.run(["useradd", "-m", "-s", "/bin/sh", EXECUTOR_USER], check=True)
    return EXECUTOR_USER


@pytest.mark.skipif(_is_root(), reason="checks the non-root failure path")
def test_activation_fails_fast_without_setuid_capability(monkeypatch, tmp_path) -> None:
    import pwd

    try:
        pwd.getpwnam("nobody")
    except KeyError:
        pytest.skip("no 'nobody' user")
    monkeypatch.setenv(role_isolation.EXECUTOR_USER_ENV, "nobody")
    monkeypatch.setattr(role_isolation, "_ACTIVE", None)
    with pytest.raises(role_isolation.ExecutorIsolationError, match="CAP_SETUID"):
        role_isolation.activate(run_id="r", workspace=tmp_path, private_paths=())


@pytest.mark.skipif(not _is_root(), reason="needs root (CAP_SETUID/CAP_SETGID)")
def test_executor_cannot_read_auditor_secrets_and_leaves_nothing(
    executor_user, restore_environ, tmp_path: Path
) -> None:
    import pwd

    uid = pwd.getpwnam(executor_user).pw_uid
    # Private harness state lives under pytest's root-only tmp dir; the
    # workspace lives under /var/tmp so the executor user can reach it.
    state_root = tmp_path / "state"
    runs_root = tmp_path / "runs"
    run_dir = runs_root / "run-1"
    for path in (state_root, run_dir / "tmp" / "prompts", run_dir / "harness" / "mcp"):
        path.mkdir(parents=True)
    workspace = Path(tempfile.mkdtemp(prefix="lhh-ws-", dir="/var/tmp"))
    web_token_file = state_root / "web-token"
    web_token_file.write_text(_dummy("web"), encoding="utf-8")
    web_token_file.chmod(0o600)

    os.environ.update(
        {
            role_isolation.EXECUTOR_USER_ENV: executor_user,
            "LH_HARNESS_STATE_ROOT": str(state_root),
            "LH_HARNESS_WEB_TOKEN": _dummy("web"),
            GATEWAY_KEY_ENV: _dummy("shared"),
            f"{GATEWAY_KEY_ENV}_AUDITOR": _dummy("auditor"),
        }
    )
    auditor_cfg = render_mcp_config(
        resolve_profile("cli_auditor", run_profile="audit"),
        run_id="run-1",
        role="cli_auditor",
        run_dir=run_dir,
        session_id="s",
    )
    assert auditor_cfg is not None and _dummy("auditor") in auditor_cfg.read_text(encoding="utf-8")

    # A git repo made by the harness user, before the hand-over.
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    (workspace / "probe.sh").write_text(
        "\n".join(
            [
                "out=./result.txt",
                ': > "$out"',
                'echo "uid=$(id -u)" >> "$out"',
                'echo "home=$HOME" >> "$out"',
                f'cat {auditor_cfg} >/dev/null 2>&1 && echo auditor_cfg=READ >> "$out" || echo auditor_cfg=DENIED >> "$out"',
                'cat /proc/$AUDITOR_PID/environ >/dev/null 2>&1 && echo auditor_environ=READ >> "$out" || echo auditor_environ=DENIED >> "$out"',
                'cat /proc/$HARNESS_PID/environ >/dev/null 2>&1 && echo harness_environ=READ >> "$out" || echo harness_environ=DENIED >> "$out"',
                f'cat {web_token_file} >/dev/null 2>&1 && echo web_token_file=READ >> "$out" || echo web_token_file=DENIED >> "$out"',
                f'ls {run_dir} >/dev/null 2>&1 && echo run_dir=READ >> "$out" || echo run_dir=DENIED >> "$out"',
                'env | grep -q "^LH_HARNESS_WEB_TOKEN=" && echo env_web_token=PRESENT >> "$out" || echo env_web_token=ABSENT >> "$out"',
                f'env | grep -q "^{GATEWAY_KEY_ENV}_AUDITOR=" && echo env_auditor_key=PRESENT >> "$out" || echo env_auditor_key=ABSENT >> "$out"',
                'echo written > ./written.txt && echo workspace_write=OK >> "$out"',
                "setsid sleep 600 </dev/null >/dev/null 2>&1 &",
                'echo $! > ./setsid.pid',
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    isolation = role_isolation.activate(
        run_id="run-1",
        workspace=workspace,
        private_paths=(runs_root, run_dir, state_root),
        tighten_paths=(run_dir, runs_root, state_root),
    )
    assert isolation is not None and isolation.identity.uid == uid

    # A stand-in for an auditor process holding the auditor's key in its env.
    auditor_proc = subprocess.Popen(
        ["sleep", "300"],
        env={"PATH": "/usr/bin:/bin", f"{GATEWAY_KEY_ENV}_AUDITOR": _dummy("auditor")},
    )
    env = LocalEnvironment(tmp_dir=str(run_dir / "tmp"))
    try:
        executor = CommandAgentAdapter(
            command_template=(
                f"AUDITOR_PID={auditor_proc.pid} HARNESS_PID={os.getpid()} sh ./probe.sh < {{prompt_path}}"
            ),
            prompt_dir=str(run_dir / "tmp" / "prompts"),
            workspace_path=str(workspace),
        )
        executor.role = "cli_executor"
        result = asyncio.run(executor.run_episode("probe", env, EpisodeBudget(max_duration_seconds=60)))
        assert result.status == "done", result.error

        report = dict(
            line.split("=", 1)
            for line in (workspace / "result.txt").read_text(encoding="utf-8").split()
        )
        print("\nexecutor probe:", report)
        assert report["uid"] == str(uid)
        assert report["home"] == isolation.identity.home
        for name in ("auditor_cfg", "auditor_environ", "harness_environ", "web_token_file", "run_dir"):
            assert report[name] == "DENIED", name
        assert report["env_web_token"] == "ABSENT"
        assert report["env_auditor_key"] == "ABSENT"
        assert report["workspace_write"] == "OK"
        assert (workspace / "written.txt").stat().st_uid == uid

        # The harness's git still accepts the executor-owned workspace.
        status = subprocess.run(
            ["git", "-C", str(workspace), "status", "--porcelain"], capture_output=True, text=True
        )
        assert status.returncode == 0, status.stderr

        # The setsid child escaped the episode's process-group kill ...
        escaped = int((workspace / "setsid.pid").read_text(encoding="utf-8"))
        os.kill(escaped, 0)
        print(f"setsid child {escaped} alive after executor episode: yes")

        # ... and is gone before the auditor's command runs.
        verdict = run_dir / "auditor-saw.txt"
        auditor = CommandAgentAdapter(
            command_template=(
                f"(kill -0 {escaped} 2>/dev/null && echo ALIVE || echo GONE) > {verdict}; "
                f"cat {workspace}/written.txt >> {verdict} < {{prompt_path}}"
            ),
            prompt_dir=str(run_dir / "tmp" / "prompts"),
            workspace_path=str(workspace),
        )
        auditor.role = "cli_auditor"
        result = asyncio.run(auditor.run_episode("audit", env, EpisodeBudget(max_duration_seconds=60)))
        assert result.status == "done", result.error
        seen = verdict.read_text(encoding="utf-8").split()
        print("auditor saw:", seen)
        assert seen == ["GONE", "written"]
    finally:
        auditor_proc.kill()
        auditor_proc.wait()

    # Run end: nothing of the executor user is left, and its files are gone.
    role_isolation.deactivate()
    assert role_isolation._pids_owned_by(uid) == []
    assert not isolation.executor_run_dir.exists()
    shutil.rmtree(workspace, ignore_errors=True)
