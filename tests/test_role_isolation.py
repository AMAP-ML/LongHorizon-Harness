"""Per-role gateway keys and executor-user isolation: unit tests (any platform).

Every key below is a synthetic placeholder assembled at runtime; none is a
real credential.  The Linux-only, root-only proof that an executor-user shell
cannot read the auditor's secrets lives in ``test_role_isolation_linux.py``.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
from pathlib import Path

import pytest

from lh_harness import role_isolation
from lh_harness.adapters.claude_code import ClaudeCodeAdapter
from lh_harness.adapters.cli_agent import CommandAgentAdapter
from lh_harness.adapters.codex import CodexAdapter
from lh_harness.experience.redact import SECRET_ENV_VAR_NAMES, redact_text
from lh_harness.mcp_profiles import (
    GATEWAY_KEY_ENV,
    _gateway_key,
    foreign_gateway_key_env_names,
    gateway_configured,
    gateway_key_env_name,
    render_mcp_config,
    resolve_profile,
    role_gateway_key_env_names,
    scrub_foreign_gateway_keys,
)
from lh_harness.settings_store import CATALOG_BY_NAME
from lh_harness.types import EpisodeBudget, ExecResult
from lh_harness.utils import process_group

ALL_ROLES = (
    "manager",
    "gui_executor",
    "cli_executor",
    "gui_auditor",
    "cli_auditor",
    "auditor_format_repair",
    "final_response",
)


def _dummy(label: str) -> str:
    # Synthetic, recognisable, and never shaped like a real token.
    return "-".join(("dummy", label, "placeholder", "value"))


SHARED = _dummy("shared")
AUDITOR = _dummy("auditor")
EXECUTOR = _dummy("executor")
MANAGER = _dummy("manager")
CLI_AUDITOR = _dummy("cliauditor")


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(GATEWAY_KEY_ENV) or name.startswith("LH_HARNESS_WEB_DEFAULT"):
            monkeypatch.delenv(name, raising=False)
    for name in (
        "LH_HARNESS_MCP_GATEWAY_URL",
        "LH_HARNESS_MCP_GATEWAY_HEADERS_JSON",
        "LH_HARNESS_CLAUDECODE_MCP_CONFIG",
        "LH_HARNESS_CODEX_MCP_CONFIG",
        role_isolation.EXECUTOR_USER_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(role_isolation, "_ACTIVE", None)


@pytest.fixture
def role_keys(clean_env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(GATEWAY_KEY_ENV, SHARED)
    monkeypatch.setenv(f"{GATEWAY_KEY_ENV}_AUDITOR", AUDITOR)
    monkeypatch.setenv(f"{GATEWAY_KEY_ENV}_EXECUTOR", EXECUTOR)
    monkeypatch.setenv(f"{GATEWAY_KEY_ENV}_MANAGER", MANAGER)


# ---------------------------------------------------------------------------
# Key routing
# ---------------------------------------------------------------------------


def test_role_key_names_most_specific_first() -> None:
    assert role_gateway_key_env_names("cli_auditor") == (
        f"{GATEWAY_KEY_ENV}_CLI_AUDITOR",
        f"{GATEWAY_KEY_ENV}_AUDITOR",
    )
    assert role_gateway_key_env_names("auditor_format_repair")[-1] == f"{GATEWAY_KEY_ENV}_AUDITOR"
    assert role_gateway_key_env_names("gui_executor")[-1] == f"{GATEWAY_KEY_ENV}_EXECUTOR"
    assert role_gateway_key_env_names("final_response")[-1] == f"{GATEWAY_KEY_ENV}_MANAGER"
    assert role_gateway_key_env_names("manager") == (f"{GATEWAY_KEY_ENV}_MANAGER",)
    assert role_gateway_key_env_names(None) == ()


def test_shared_key_only_is_unchanged_default(clean_env, monkeypatch) -> None:
    monkeypatch.setenv(GATEWAY_KEY_ENV, SHARED)
    for role in ALL_ROLES:
        assert _gateway_key(role) == SHARED
        assert gateway_key_env_name(role) == GATEWAY_KEY_ENV
    assert _gateway_key() == SHARED


def test_role_key_overrides_shared_for_that_role_only(role_keys) -> None:
    assert _gateway_key("cli_auditor") == AUDITOR
    assert _gateway_key("gui_auditor") == AUDITOR
    assert _gateway_key("auditor_format_repair") == AUDITOR
    assert _gateway_key("cli_executor") == EXECUTOR
    assert _gateway_key("manager") == MANAGER
    assert _gateway_key() == SHARED


def test_internal_role_key_beats_public_role_key(role_keys, monkeypatch) -> None:
    monkeypatch.setenv(f"{GATEWAY_KEY_ENV}_CLI_AUDITOR", CLI_AUDITOR)
    assert _gateway_key("cli_auditor") == CLI_AUDITOR
    assert _gateway_key("gui_auditor") == AUDITOR


def test_role_key_alone_configures_gateway_for_that_role(clean_env, monkeypatch) -> None:
    monkeypatch.setenv(f"{GATEWAY_KEY_ENV}_AUDITOR", AUDITOR)
    assert gateway_configured("cli_auditor")
    assert not gateway_configured("cli_executor")
    assert not gateway_configured()


@pytest.mark.parametrize("role", ALL_ROLES)
def test_rendered_config_carries_only_the_roles_own_key(role_keys, tmp_path: Path, role: str) -> None:
    profile = resolve_profile(role, run_profile="default" if "auditor" not in role else "audit")
    path = render_mcp_config(profile, run_id="r1", role=role, run_dir=tmp_path, session_id="s")
    assert path is not None
    text = path.read_text(encoding="utf-8")
    own = _gateway_key(role)
    assert f"Bearer {own}" in text
    for other in {SHARED, AUDITOR, EXECUTOR, MANAGER} - {own}:
        assert other not in text, f"{role} config leaks another role's key"


def test_auditor_key_never_in_any_other_roles_config(role_keys, tmp_path: Path) -> None:
    for role in ALL_ROLES:
        if "auditor" in role:
            continue
        profile = resolve_profile(role, run_profile="default")
        path = render_mcp_config(profile, run_id="r1", role=role, run_dir=tmp_path, session_id="s")
        assert AUDITOR not in path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Environment scrubbing
# ---------------------------------------------------------------------------


def _env_with_all_keys() -> dict[str, str]:
    return {
        "PATH": "/usr/bin",
        GATEWAY_KEY_ENV: SHARED,
        f"{GATEWAY_KEY_ENV}_AUDITOR": AUDITOR,
        f"{GATEWAY_KEY_ENV}_CLI_AUDITOR": CLI_AUDITOR,
        f"{GATEWAY_KEY_ENV}_EXECUTOR": EXECUTOR,
        f"{GATEWAY_KEY_ENV}_MANAGER": MANAGER,
    }


@pytest.mark.parametrize("role", ALL_ROLES)
def test_scrub_keeps_only_own_role_keys(role: str) -> None:
    env = scrub_foreign_gateway_keys(_env_with_all_keys(), role)
    own = set(role_gateway_key_env_names(role))
    for name in env:
        if name.startswith(GATEWAY_KEY_ENV + "_"):
            assert name in own, f"{role} child env keeps {name}"
    # Every role has its own override in this environment, so the shared key
    # -- which may be another role's credential -- is dropped as well.
    assert GATEWAY_KEY_ENV not in env
    assert env["PATH"] == "/usr/bin"


def test_scrub_keeps_shared_key_when_the_role_has_no_override() -> None:
    env = scrub_foreign_gateway_keys({GATEWAY_KEY_ENV: SHARED, "PATH": "/usr/bin"}, "cli_executor")
    assert env == {GATEWAY_KEY_ENV: SHARED, "PATH": "/usr/bin"}


def test_executor_never_sees_any_auditor_key() -> None:
    for role in ("cli_executor", "gui_executor"):
        env = scrub_foreign_gateway_keys(_env_with_all_keys(), role)
        assert AUDITOR not in env.values()
        assert CLI_AUDITOR not in env.values()


def test_scrub_without_role_drops_every_role_key() -> None:
    env = scrub_foreign_gateway_keys(_env_with_all_keys(), None)
    assert sorted(k for k in env if k.startswith(GATEWAY_KEY_ENV)) == [GATEWAY_KEY_ENV]


# --- partial configuration: shared key + executor override, no auditor override
#
# With shared=S and only LH_HARNESS_MCP_GATEWAY_KEY_EXECUTOR=E set, S is the
# key the auditor authenticates with.  The executor child must never receive
# it, on either the run_as path or the plain child_env path.


def _partial_config_env() -> dict[str, str]:
    return {"PATH": "/usr/bin", GATEWAY_KEY_ENV: SHARED, f"{GATEWAY_KEY_ENV}_EXECUTOR": EXECUTOR}


@pytest.fixture
def partial_config(clean_env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(GATEWAY_KEY_ENV, SHARED)
    monkeypatch.setenv(f"{GATEWAY_KEY_ENV}_EXECUTOR", EXECUTOR)


def test_partial_config_shared_key_is_the_auditors_credential(partial_config) -> None:
    # The premise of the finding: without an auditor override, the auditor
    # authenticates with the shared key.
    assert _gateway_key("cli_auditor") == SHARED
    assert _gateway_key("cli_executor") == EXECUTOR


def test_partial_config_scrub_drops_shared_key_for_the_executors_own_env() -> None:
    env = scrub_foreign_gateway_keys(_partial_config_env(), "cli_executor")
    assert GATEWAY_KEY_ENV not in env, "the executor's own override is selected; the shared key must go"
    assert SHARED not in env.values()
    assert env[f"{GATEWAY_KEY_ENV}_EXECUTOR"] == EXECUTOR
    assert env["PATH"] == "/usr/bin"


def test_partial_config_executor_child_env_drops_shared_key() -> None:
    env = role_isolation.executor_child_env(
        "cli_executor", _partial_config_env(), home="/home/exec", user="exec", tmp_dir="/home/exec/t"
    )
    assert GATEWAY_KEY_ENV not in env
    assert SHARED not in env.values()
    assert env[f"{GATEWAY_KEY_ENV}_EXECUTOR"] == EXECUTOR


def test_partial_config_run_as_executor_child_never_receives_shared_key(partial_config, monkeypatch, tmp_path) -> None:
    fake = _FakeIsolation(tmp_path)
    monkeypatch.setattr(role_isolation, "_ACTIVE", fake)
    kwargs = _run_adapter_episode(tmp_path, "cli_executor")
    assert kwargs["run_as"] is fake.identity
    child_env = kwargs["child_env"]
    assert child_env is not None
    assert GATEWAY_KEY_ENV not in child_env
    assert SHARED not in child_env.values()
    assert child_env[f"{GATEWAY_KEY_ENV}_EXECUTOR"] == EXECUTOR


def test_partial_config_non_run_as_executor_child_never_receives_shared_key(partial_config, tmp_path) -> None:
    # No active isolation: the adapter must still build a scrubbed child env,
    # even though no FOREIGN role key is present to trigger the old scrub.
    kwargs = _run_adapter_episode(tmp_path, "cli_executor")
    assert kwargs["run_as"] is None
    child_env = kwargs["child_env"]
    assert child_env is not None, "the non-run_as path must scrub the executor's child env"
    assert GATEWAY_KEY_ENV not in child_env
    assert SHARED not in child_env.values()
    assert child_env[f"{GATEWAY_KEY_ENV}_EXECUTOR"] == EXECUTOR


def test_only_own_override_builds_scrubbed_child_env_on_the_non_run_as_path(clean_env, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv(f"{GATEWAY_KEY_ENV}_EXECUTOR", EXECUTOR)
    kwargs = _run_adapter_episode(tmp_path, "cli_executor")
    child_env = kwargs["child_env"]
    assert child_env is not None, "the non-run_as path must build a scrubbed env when only the role's override exists"
    assert GATEWAY_KEY_ENV not in child_env
    assert child_env[f"{GATEWAY_KEY_ENV}_EXECUTOR"] == EXECUTOR


def test_executor_child_env_drops_harness_credentials() -> None:
    source = {
        **_env_with_all_keys(),
        "LH_HARNESS_WEB_TOKEN": _dummy("web"),
        "LH_HARNESS_CALLER_OVERSEER_SECRET": _dummy("caller"),
        "LH_HARNESS_AUDITOR_GITHUB_TOKEN": _dummy("auditor-gh"),
        "LH_HARNESS_FLEET_KEY": _dummy("fleet"),
        "LH_HARNESS_SETTINGS_KEY": _dummy("settings"),
        "GH_TOKEN": _dummy("executor-gh"),
        "ANTHROPIC_API_KEY": _dummy("model"),
        "HOME": "/root",
        "TMPDIR": "/harness/scratch",
    }
    env = role_isolation.executor_child_env(
        "cli_executor", source, home="/home/exec", user="exec", tmp_dir="/home/exec/t"
    )
    for name in (
        "LH_HARNESS_WEB_TOKEN",
        "LH_HARNESS_CALLER_OVERSEER_SECRET",
        "LH_HARNESS_AUDITOR_GITHUB_TOKEN",
        "LH_HARNESS_FLEET_KEY",
        "LH_HARNESS_SETTINGS_KEY",
        f"{GATEWAY_KEY_ENV}_AUDITOR",
        f"{GATEWAY_KEY_ENV}_CLI_AUDITOR",
        f"{GATEWAY_KEY_ENV}_MANAGER",
    ):
        assert name not in env
    # What the executor legitimately uses stays.
    assert env["GH_TOKEN"] == source["GH_TOKEN"]
    assert env["ANTHROPIC_API_KEY"] == source["ANTHROPIC_API_KEY"]
    assert env[f"{GATEWAY_KEY_ENV}_EXECUTOR"] == EXECUTOR
    assert env["HOME"] == "/home/exec"
    assert env["USER"] == env["LOGNAME"] == "exec"
    assert env["TMPDIR"] == env["TMP"] == env["TEMP"] == "/home/exec/t"


class _RecordingEnv:
    """An Environment whose exec records its keyword arguments."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def exec(self, command, timeout=30, tee_path=None, no_output_stall_seconds=None,
                   child_env=None, run_as=None):
        self.calls.append((command, {"child_env": child_env, "run_as": run_as}))
        return ExecResult(stdout="", stderr="", exit_code=0, duration_ms=1)

    async def upload(self, local_path, remote_path):
        Path(remote_path).parent.mkdir(parents=True, exist_ok=True)
        Path(remote_path).write_bytes(Path(local_path).read_bytes())

    @property
    def staging_dir(self):
        return Path(os.environ.get("LH_TEST_STAGING", "."))


def _run_adapter_episode(tmp_path: Path, role: str) -> dict:
    adapter = CommandAgentAdapter(
        command_template="true < {prompt_path}",
        prompt_dir=str(tmp_path / "prompts"),
        workspace_path=str(tmp_path),
    )
    adapter.role = role
    env = _RecordingEnv()
    os.environ["LH_TEST_STAGING"] = str(tmp_path / "staging")
    try:
        asyncio.run(adapter.run_episode("hi", env, EpisodeBudget(max_duration_seconds=5)))
    finally:
        os.environ.pop("LH_TEST_STAGING", None)
    return env.calls[-1][1]


def test_episode_child_env_unchanged_without_role_keys(clean_env, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv(GATEWAY_KEY_ENV, SHARED)
    kwargs = _run_adapter_episode(tmp_path, "cli_executor")
    # Default behaviour: no explicit child env; the environment copies os.environ.
    assert kwargs["child_env"] is None
    assert kwargs["run_as"] is None


@pytest.mark.parametrize("role", ["cli_executor", "gui_executor", "manager", "final_response"])
def test_episode_child_env_drops_other_roles_keys(role_keys, tmp_path, role) -> None:
    kwargs = _run_adapter_episode(tmp_path, role)
    child_env = kwargs["child_env"]
    assert child_env is not None
    assert f"{GATEWAY_KEY_ENV}_AUDITOR" not in child_env
    assert AUDITOR not in child_env.values()
    # The role's own override is selected, so the shared key is not its
    # credential and is dropped with the foreign ones.
    assert GATEWAY_KEY_ENV not in child_env
    assert SHARED not in child_env.values()


def test_codex_references_the_roles_own_key_variable(role_keys, monkeypatch, tmp_path) -> None:
    import lh_harness.adapters.codex as codex_module

    monkeypatch.setattr(codex_module, "resolve_codex_binary", lambda: "codex")
    executor = CodexAdapter(model=None, gateway_mcp_servers=("graphify",), role="cli_executor")
    auditor = CodexAdapter(model=None, gateway_mcp_servers=("graphify",), role="cli_auditor")
    legacy = CodexAdapter(model=None, gateway_mcp_servers=("graphify",))
    assert f'bearer_token_env_var = "{GATEWAY_KEY_ENV}_EXECUTOR"' in executor.command_template
    assert f"{GATEWAY_KEY_ENV}_AUDITOR" not in executor.command_template
    assert f'bearer_token_env_var = "{GATEWAY_KEY_ENV}_AUDITOR"' in auditor.command_template
    assert f'bearer_token_env_var = "{GATEWAY_KEY_ENV}"' in legacy.command_template
    for adapter in (executor, auditor, legacy):
        for value in (SHARED, AUDITOR, EXECUTOR, MANAGER):
            assert value not in adapter.command_template


def test_claude_role_configs_hold_only_their_own_key(role_keys, tmp_path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    for role in ("cli_executor", "cli_auditor"):
        ClaudeCodeAdapter(role=role, run_id="r1", run_dir=str(run_dir))
    executor_cfg = (run_dir / "harness" / "mcp" / "cli_executor.mcp.json").read_text(encoding="utf-8")
    auditor_cfg = (run_dir / "harness" / "mcp" / "cli_auditor.mcp.json").read_text(encoding="utf-8")
    assert AUDITOR not in executor_cfg and EXECUTOR in executor_cfg
    assert EXECUTOR not in auditor_cfg and AUDITOR in auditor_cfg


# ---------------------------------------------------------------------------
# Redaction and settings
# ---------------------------------------------------------------------------


def test_role_key_names_are_redacted() -> None:
    for suffix in ("AUDITOR", "EXECUTOR", "MANAGER", "CLI_AUDITOR", "GUI_EXECUTOR"):
        name = f"{GATEWAY_KEY_ENV}_{suffix}"
        assert name in SECRET_ENV_VAR_NAMES
        value = _dummy(suffix.lower())
        assert value not in redact_text(f"{name}={value}")


def test_settings_catalog_lists_the_new_settings() -> None:
    for suffix in ("AUDITOR", "EXECUTOR", "MANAGER"):
        spec = CATALOG_BY_NAME[f"{GATEWAY_KEY_ENV}_{suffix}"]
        assert spec.secret and spec.kind == "credential"
    assert not CATALOG_BY_NAME[role_isolation.EXECUTOR_USER_ENV].secret


# ---------------------------------------------------------------------------
# Executor-user isolation: configuration surface
# ---------------------------------------------------------------------------


def test_writer_roles() -> None:
    assert role_isolation.is_workspace_writer_role("cli_executor")
    assert role_isolation.is_workspace_writer_role("gui_executor")
    # Unknown roles are writers: the safe direction.
    assert role_isolation.is_workspace_writer_role("some_new_role")
    for role in ("manager", "final_response", "gui_auditor", "cli_auditor", "auditor_format_repair"):
        assert not role_isolation.is_workspace_writer_role(role)
    assert not role_isolation.is_workspace_writer_role(None)


def test_unset_executor_user_is_inactive(clean_env) -> None:
    assert role_isolation.configured_executor_user() is None
    assert role_isolation.current() is None
    assert role_isolation.activate(run_id="r", workspace=".", private_paths=()) is None


def test_current_fails_closed_when_set_but_not_activated(clean_env, monkeypatch) -> None:
    monkeypatch.setenv(role_isolation.EXECUTOR_USER_ENV, "someone")
    with pytest.raises(role_isolation.ExecutorIsolationError, match="not activated"):
        role_isolation.current()


def test_activate_refuses_non_linux(clean_env, monkeypatch) -> None:
    monkeypatch.setenv(role_isolation.EXECUTOR_USER_ENV, "someone")
    monkeypatch.setattr(role_isolation.sys, "platform", "win32")
    with pytest.raises(role_isolation.ExecutorIsolationError, match="Linux only"):
        role_isolation.activate(run_id="r", workspace=".", private_paths=())


def test_episode_refuses_to_run_when_set_but_not_activated(clean_env, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv(role_isolation.EXECUTOR_USER_ENV, "someone")
    with pytest.raises(role_isolation.ExecutorIsolationError):
        _run_adapter_episode(tmp_path, "cli_executor")


def test_git_safe_directory_appends_after_existing_entries() -> None:
    base = {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "a", "GIT_CONFIG_VALUE_0": "",
            "GIT_CONFIG_KEY_1": "b", "GIT_CONFIG_VALUE_1": "", "SSH_AUTH_SOCK": None}
    out = role_isolation.git_safe_directory_overrides(base, ["/ws"])
    assert out["GIT_CONFIG_COUNT"] == "3"
    assert out["GIT_CONFIG_KEY_2"] == "safe.directory"
    assert out["GIT_CONFIG_VALUE_2"] == "/ws"
    assert out["SSH_AUTH_SOCK"] is None
    assert base["GIT_CONFIG_COUNT"] == "2"


class _FakeIsolation:
    """Stands in for an activated isolation in adapter-construction tests."""

    def __init__(self, tmp_path: Path) -> None:
        self.workspace = tmp_path / "ws"
        self.executor_run_dir = tmp_path / "exec-home" / "run"
        self.identity = role_isolation.ExecutorIdentity("exec", 4242, 4242, (), str(tmp_path / "exec-home"))
        self.writes: list[tuple[str, bytes]] = []
        self.sweeps = 0
        self.prepared = 0

    def executor_path(self, *parts: str) -> str:
        return str(self.executor_run_dir.joinpath(*parts))

    def write_as_executor(self, path: str, data: bytes, *, mode: int = 0o600) -> None:
        self.writes.append((path, data))

    def child_env(self, role, source=None):
        return role_isolation.executor_child_env(
            role, os.environ, home=self.identity.home, user="exec", tmp_dir=self.executor_path("tmp")
        )

    def sweep(self) -> int:
        self.sweeps += 1
        return 0

    def prepare_executor_episode(self) -> None:
        self.prepared += 1


def test_active_isolation_routes_roles(role_keys, monkeypatch, tmp_path) -> None:
    fake = _FakeIsolation(tmp_path)
    monkeypatch.setattr(role_isolation, "_ACTIVE", fake)
    monkeypatch.setenv("LH_HARNESS_WEB_TOKEN", _dummy("web"))

    executor_kwargs = _run_adapter_episode(tmp_path, "cli_executor")
    assert fake.prepared == 1
    assert executor_kwargs["run_as"] is fake.identity
    child_env = executor_kwargs["child_env"]
    assert "LH_HARNESS_WEB_TOKEN" not in child_env
    assert f"{GATEWAY_KEY_ENV}_AUDITOR" not in child_env
    assert child_env["HOME"] == fake.identity.home
    # The executor's prompt is written by the executor user into its own dir.
    assert fake.writes and fake.writes[-1][0].startswith(str(fake.executor_run_dir))

    auditor_kwargs = _run_adapter_episode(tmp_path, "cli_auditor")
    assert fake.sweeps == 1, "the executor user must be swept before an auditor episode"
    assert auditor_kwargs["run_as"] is None


def test_active_isolation_claude_paths(role_keys, monkeypatch, tmp_path) -> None:
    fake = _FakeIsolation(tmp_path)
    monkeypatch.setattr(role_isolation, "_ACTIVE", fake)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    executor = ClaudeCodeAdapter(role="cli_executor", run_id="r1", run_dir=str(run_dir))
    auditor = ClaudeCodeAdapter(role="cli_auditor", run_id="r1", run_dir=str(run_dir))
    # The executor reads a copy in its own directory, never the run directory.
    assert fake.executor_path("mcp", "cli_executor.mcp.json") in executor.command_template
    assert str(run_dir) not in executor.command_template
    asyncio.run(executor.prepare_executor_files(fake))
    path, data = fake.writes[-1]
    assert path == fake.executor_path("mcp", "cli_executor.mcp.json")
    assert EXECUTOR.encode() in data and AUDITOR.encode() not in data
    # The auditor keeps its run-directory config and accepts the executor's workspace.
    assert str(run_dir / "harness" / "mcp" / "cli_auditor.mcp.json") in auditor.command_template
    assert "safe.directory" in auditor.command_template
    assert str(fake.workspace) in auditor.command_template


def test_exit_sweeps_run_after_tracked_groups(monkeypatch) -> None:
    calls: list[str] = []

    def sweep() -> None:
        calls.append("swept")

    def broken() -> None:
        raise RuntimeError("boom")

    process_group.register_exit_sweep(broken)
    process_group.register_exit_sweep(sweep)
    try:
        process_group.kill_all_tracked()
    finally:
        process_group.unregister_exit_sweep(broken)
        process_group.unregister_exit_sweep(sweep)
    assert calls == ["swept"]


def test_kill_user_processes_refuses_root_and_self() -> None:
    for uid in {0, getattr(os, "geteuid", lambda: 0)()}:
        identity = role_isolation.ExecutorIdentity("x", uid, uid, (), "/")
        with pytest.raises(role_isolation.ExecutorIsolationError):
            role_isolation.kill_user_processes(identity)


# ---------------------------------------------------------------------------
# Finding 2 (review 7883461221): a failed /proc scan is UNKNOWN, never "zero".
# ---------------------------------------------------------------------------

_SWEEP_UID = 4242


def _sweep_identity() -> role_isolation.ExecutorIdentity:
    return role_isolation.ExecutorIdentity("exec", _SWEEP_UID, _SWEEP_UID, (), "/home/exec")


def _proc_entry(pid: int, uid: int | None = None, state: str = "S") -> str:
    """A ``/proc/<pid>/status`` body owned by ``uid`` (or by root when None)."""
    owner = _SWEEP_UID if uid is None else uid
    return f"Name:\tsleep\nState:\t{state} (sleeping)\nUid:\t{owner}\t{owner}\t{owner}\t{owner}\n"


def _patch_proc(monkeypatch: pytest.MonkeyPatch, entries: dict[str, str | Exception]) -> list[str]:
    """Serve a synthetic ``/proc``: ``entries`` maps ``<pid>`` to a status body.

    The harness's own pid is always present (and always skipped) so the scan
    exercises its self-exclusion without depending on the real ``/proc``.
    """
    opened: list[str] = []
    table = {"self": "x", str(os.getpid()): _proc_entry(os.getpid(), uid=0), **entries}

    def fake_listdir(path: str) -> list[str]:
        assert path == "/proc"
        return list(table)

    def fake_open(path: str, *args, **kwargs):
        opened.append(path)
        body = table[path.split("/")[2]]
        if isinstance(body, Exception):
            raise body
        return io.StringIO(body)

    monkeypatch.setattr(role_isolation.os, "listdir", fake_listdir)
    monkeypatch.setattr("builtins.open", fake_open)
    return opened


def _no_kill_helper(monkeypatch: pytest.MonkeyPatch, returncode: int = 0) -> list[str]:
    """Replace the ``kill -9 -1`` helper with a recording no-op."""
    scripts: list[str] = []

    def fake_run_as(identity, script, *args, **kwargs):
        scripts.append(script)
        return subprocess.CompletedProcess([script], returncode, b"", b"")

    monkeypatch.setattr(role_isolation, "_run_as", fake_run_as)
    monkeypatch.setattr(role_isolation.time, "sleep", lambda _s: None)
    return scripts


@pytest.mark.parametrize(
    "error",
    [
        PermissionError(13, "Permission denied"),
        OSError(5, "Input/output error"),
    ],
    ids=["PermissionError", "OSError"],
)
def test_proc_enumeration_failure_is_an_error_not_zero(monkeypatch, error: OSError) -> None:
    def failing_listdir(_path: str) -> list[str]:
        raise error

    monkeypatch.setattr(role_isolation.os, "listdir", failing_listdir)
    with pytest.raises(role_isolation.ExecutorSweepError, match="proc"):
        role_isolation._pids_owned_by(_SWEEP_UID)
    with pytest.raises(role_isolation.ExecutorSweepError):
        role_isolation.kill_user_processes(_sweep_identity())


def test_proc_status_permission_denied_is_an_error_not_zero(monkeypatch) -> None:
    # pid 10 is readable and owned by root; pid 11 belongs to the executor
    # user but its status is unreadable.  Skipping it would report a clean
    # sweep beside a live executor process.
    _patch_proc(monkeypatch, {"10": _proc_entry(10, uid=0), "11": PermissionError(13, "denied")})
    _no_kill_helper(monkeypatch)
    with pytest.raises(role_isolation.ExecutorSweepError, match="/proc/11/status"):
        role_isolation._pids_owned_by(_SWEEP_UID)
    with pytest.raises(role_isolation.ExecutorSweepError):
        role_isolation.kill_user_processes(_sweep_identity())


def test_proc_status_vanished_process_is_tolerated(monkeypatch) -> None:
    # ENOENT / ESRCH between listdir and open: the process is gone, which is
    # the one failure that does not hide a survivor.
    for gone in (FileNotFoundError(2, "No such file"), ProcessLookupError(3, "No such process")):
        opened = _patch_proc(monkeypatch, {"10": _proc_entry(10, uid=0), "11": gone})
        assert role_isolation._pids_owned_by(_SWEEP_UID) == []
        assert "/proc/11/status" in opened
    _patch_proc(monkeypatch, {"10": _proc_entry(10, uid=0), "11": FileNotFoundError(2, "gone")})
    _no_kill_helper(monkeypatch)
    assert role_isolation.kill_user_processes(_sweep_identity()) == 0


def test_proc_scan_still_reports_a_real_survivor(monkeypatch) -> None:
    # Guard for the fix: a readable executor-owned process is still found, is
    # SIGKILLed directly on every pass, and the nonzero count reaches the
    # caller once the deadline passes (it is never turned into an error).
    _patch_proc(monkeypatch, {"10": _proc_entry(10, uid=0), "11": _proc_entry(11)})
    _no_kill_helper(monkeypatch)
    killed: list[int] = []
    monkeypatch.setattr(role_isolation.os, "kill", lambda pid, sig: killed.append(pid))
    # deadline = t0 + 1.0; pass 1 sees t0 (retry), pass 2 sees t0 + 100 (stop).
    monkeypatch.setattr(role_isolation.time, "monotonic", _FrozenClock([0.0, 0.0, 100.0]))
    assert role_isolation._pids_owned_by(_SWEEP_UID) == [11]
    assert role_isolation.kill_user_processes(_sweep_identity(), timeout=1.0) == 1
    assert killed and set(killed) == {11}
    assert len(killed) == 2, "one direct SIGKILL per pass: the initial sweep and the retry"


def test_kill_helper_failure_is_an_error_not_zero(monkeypatch) -> None:
    # kill(-1, SIGKILL) by the executor user is the only thing that reaches
    # setsid descendants; if it fails, a scan cannot vouch for them.
    _patch_proc(monkeypatch, {})
    seen: list[str] = []

    def failing_helper(identity, script, *args, **kwargs):
        seen.append(script)
        return subprocess.CompletedProcess([script], 127, b"", b"sh: kill: not found")

    monkeypatch.setattr(role_isolation, "_run_as", failing_helper)
    monkeypatch.setattr(role_isolation.time, "sleep", lambda _s: None)
    with pytest.raises(role_isolation.ExecutorSweepError, match="kill"):
        role_isolation.kill_user_processes(_sweep_identity())
    assert seen == [role_isolation._KILL_ALL_SCRIPT]


def test_kill_helper_exception_is_an_error_not_zero(monkeypatch) -> None:
    _patch_proc(monkeypatch, {})

    def raising_helper(identity, script, *args, **kwargs):
        raise subprocess.TimeoutExpired([script], 10)

    monkeypatch.setattr(role_isolation, "_run_as", raising_helper)
    with pytest.raises(role_isolation.ExecutorSweepError, match="kill"):
        role_isolation.kill_user_processes(_sweep_identity())


class _FrozenClock:
    """``time.monotonic`` stub: returns ``ticks`` in order, then the last one."""

    def __init__(self, ticks: list[float]) -> None:
        self._ticks = list(ticks)

    def __call__(self) -> float:
        return self._ticks.pop(0) if len(self._ticks) > 1 else self._ticks[0]


def test_sweep_after_failed_scan_does_not_raise_beyond_isolation_error(monkeypatch) -> None:
    # Callers catch ExecutorIsolationError; the new error must stay inside that
    # family so prepare_executor_episode / close keep failing closed on it.
    assert issubclass(role_isolation.ExecutorSweepError, role_isolation.ExecutorIsolationError)


# ---------------------------------------------------------------------------
# Finding 4 (review 7883461221): run-end close() must not report a clean
# close, nor release the executor-user lock, on an unverified cleanup.
# ---------------------------------------------------------------------------


def _lock_fd() -> int:
    return os.pipe()[0]


def _fd_open(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError:
        return False
    return True


def _closeable_isolation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, survivors: int = 0):
    """An ExecutorIsolation whose sweep and helpers are fully synthetic.

    ``helpers`` records every (script, args) the close path runs; each helper
    returns ``rmtree_rc`` for the rmtree script and 0 otherwise.
    """
    helpers: list[tuple[str, tuple[str, ...]]] = []
    state = {"survivors": survivors, "rmtree_rc": 0, "rmtree_raises": None, "sweep_raises": None}

    def fake_run_as(identity, script, *args, **kwargs):
        helpers.append((script, args))
        if script == role_isolation._RMTREE_SCRIPT:
            if state["rmtree_raises"] is not None:
                raise state["rmtree_raises"]
            return subprocess.CompletedProcess([script], state["rmtree_rc"], b"", b"rm: busy")
        return subprocess.CompletedProcess([script], 0, b"", b"")

    def fake_sweep(self) -> int:
        if state["sweep_raises"] is not None:
            raise state["sweep_raises"]
        return state["survivors"]

    monkeypatch.setattr(role_isolation, "_run_as", fake_run_as)
    monkeypatch.setattr(role_isolation.ExecutorIsolation, "sweep", fake_sweep)
    isolation = role_isolation.ExecutorIsolation(
        role_isolation.ExecutorIdentity("exec", _SWEEP_UID, _SWEEP_UID, (), str(tmp_path / "home")),
        run_id="r-close",
        workspace=tmp_path / "ws",
        private_paths=(),
        lock_fd=_lock_fd(),
    )
    return isolation, helpers, state


def test_close_clean_path_removes_run_dir_and_releases_lock(monkeypatch, tmp_path) -> None:
    isolation, helpers, _state = _closeable_isolation(monkeypatch, tmp_path)
    lock_fd = isolation._lock_fd
    isolation.close()
    assert [script for script, _ in helpers] == [role_isolation._RMTREE_SCRIPT]
    assert helpers[0][1] == (str(isolation.executor_run_dir),)
    assert isolation._lock_fd is None
    assert not _fd_open(lock_fd), "a verified clean close releases the executor-user lock"


def test_close_with_survivors_is_a_cleanup_failure_and_keeps_the_lock(monkeypatch, tmp_path) -> None:
    isolation, helpers, _state = _closeable_isolation(monkeypatch, tmp_path, survivors=2)
    lock_fd = isolation._lock_fd
    with pytest.raises(role_isolation.ExecutorIsolationError, match="survived|left"):
        isolation.close()
    # The files of a uid that still has processes are not trusted as cleaned.
    assert role_isolation._RMTREE_SCRIPT not in [script for script, _ in helpers]
    assert _fd_open(lock_fd), "the lock must be retained so the next worker fails fast"
    # The retained lock can still be released explicitly once it is no longer
    # needed; close() itself must stay idempotent.
    isolation.release_lock()
    assert not _fd_open(lock_fd)
    isolation.close()


def test_close_rmtree_nonzero_is_a_cleanup_failure(monkeypatch, tmp_path) -> None:
    isolation, _helpers, state = _closeable_isolation(monkeypatch, tmp_path)
    state["rmtree_rc"] = 1
    lock_fd = isolation._lock_fd
    with pytest.raises(role_isolation.ExecutorIsolationError, match="executor_run_dir|remove"):
        isolation.close()
    assert _fd_open(lock_fd)


def test_close_rmtree_helper_exception_is_a_cleanup_failure(monkeypatch, tmp_path) -> None:
    isolation, _helpers, state = _closeable_isolation(monkeypatch, tmp_path)
    state["rmtree_raises"] = subprocess.TimeoutExpired(["sh"], 30)
    lock_fd = isolation._lock_fd
    with pytest.raises(role_isolation.ExecutorIsolationError, match="TimeoutExpired|remove"):
        isolation.close()
    assert _fd_open(lock_fd)


def test_close_rmtree_that_leaves_the_dir_behind_is_a_cleanup_failure(monkeypatch, tmp_path) -> None:
    # rc 0 but the directory is still there (a mount point, a stale NFS
    # handle, a helper that lied): prompts and MCP configs would remain
    # under the executor home for a later run on that UID.
    isolation, _helpers, _state = _closeable_isolation(monkeypatch, tmp_path)
    isolation.executor_run_dir.mkdir(parents=True)
    lock_fd = isolation._lock_fd
    with pytest.raises(role_isolation.ExecutorIsolationError, match="still exists"):
        isolation.close()
    assert _fd_open(lock_fd)


def test_close_unknown_sweep_is_a_cleanup_failure(monkeypatch, tmp_path) -> None:
    isolation, helpers, state = _closeable_isolation(monkeypatch, tmp_path)
    sweep_error = role_isolation.ExecutorSweepError("cannot enumerate /proc")
    state["sweep_raises"] = sweep_error
    lock_fd = isolation._lock_fd
    with pytest.raises(role_isolation.ExecutorIsolationError, match="could not verify") as caught:
        isolation.close()
    # The caller can still tell an UNKNOWN sweep from a verified nonzero one.
    assert caught.value.__cause__ is sweep_error
    assert helpers == [], "nothing is removed on an unverified sweep"
    assert _fd_open(lock_fd)


def test_close_without_lock_fd_still_verifies_cleanup(monkeypatch, tmp_path) -> None:
    isolation, _helpers, _state = _closeable_isolation(monkeypatch, tmp_path, survivors=1)
    os.close(isolation._lock_fd)
    isolation._lock_fd = None
    with pytest.raises(role_isolation.ExecutorIsolationError):
        isolation.close()


def test_close_keep_files_skips_rmtree_but_still_requires_a_clean_sweep(monkeypatch, tmp_path) -> None:
    isolation, helpers, _state = _closeable_isolation(monkeypatch, tmp_path)
    lock_fd = isolation._lock_fd
    isolation.close(remove_files=False)
    assert helpers == []
    assert not _fd_open(lock_fd)


def test_settings_json_is_parseable_for_mcp_config(role_keys, tmp_path) -> None:
    profile = resolve_profile("cli_auditor", run_profile="audit")
    path = render_mcp_config(profile, run_id="r", role="cli_auditor", run_dir=tmp_path, session_id="s")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["mcpServers"]["cognizioware"]["headers"]["Authorization"] == f"Bearer {AUDITOR}"
    assert foreign_gateway_key_env_names("cli_auditor", _env_with_all_keys()) == (
        f"{GATEWAY_KEY_ENV}_EXECUTOR",
        f"{GATEWAY_KEY_ENV}_MANAGER",
    )
