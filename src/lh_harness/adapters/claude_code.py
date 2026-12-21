from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import shlex
from pathlib import Path
from typing import Any

from .. import role_isolation
from ..agent_logs import visible_output as extract_claude_visible_output
from ..agent_registry import normalise_reasoning_effort
from ..auditor_env import build_auditor_subprocess_env
from ..mcp_profiles import (
    GRAPHIFY_PROFILE,
    gateway_configured,
    render_mcp_config,
    resolve_profile,
    with_graphify,
)
from .claude_permissions import (
    ClaudeRole,
    is_auditor_role,
    path_deny_rules,
    policy_for_role,
    snapshot_workspace,
    workspace_snapshot_diff,
)
from .cli_agent import CommandAgentAdapter, _episode_prompt_label
from ..environment.base import Environment
from ..provider_errors import GUARD_REJECTION_MESSAGE
from ..types import (
    DEFAULT_CLAUDE_MODEL,
    DEFAULT_TMP_DIR,
    DEFAULT_WORKSPACE_PATH,
    EpisodeBudget,
    EpisodeResult,
)


class ClaudeCodeAdapter(CommandAgentAdapter):
    def __init__(
        self,
        *,
        model: str = DEFAULT_CLAUDE_MODEL,
        api_key: str | None = None,
        base_url: str | None = None,
        workspace_path: str = DEFAULT_WORKSPACE_PATH,
        prompt_dir: str = f"{DEFAULT_TMP_DIR}/prompts",
        mcp_config: str | None = None,
        mcp_profile: str | None = None,
        add_dirs: list[str] | None = None,
        role: ClaudeRole = "cli_executor",
        hidden_paths: tuple[str, ...] = (),
        guard_exclude_paths: tuple[str, ...] = (),
        reasoning_effort: str | None = None,
        run_id: str | None = None,
        run_dir: str | None = None,
        allow_auditor_write_mcp: bool = False,
        task: str = "",
        queue_id: str | None = None,
        trio: str | None = None,
    ) -> None:
        policy = policy_for_role(role)
        effort = normalise_reasoning_effort(reasoning_effort)
        env_parts: list[str] = []
        if api_key:
            quoted_key = shlex.quote(api_key)
            env_parts.append(f"ANTHROPIC_API_KEY={quoted_key}")
            env_parts.append(f"ANTHROPIC_AUTH_TOKEN={quoted_key}")
        if base_url:
            raw_url = base_url.rstrip("/")
            if raw_url.endswith("/v1"):
                raw_url = raw_url[:-3]
            env_parts.append(f"ANTHROPIC_BASE_URL={shlex.quote(raw_url)}")
        env_parts.extend(
            [
                "CLAUDE_CODE_DISABLE_AUTO_MEMORY=1",
                "CLAUDE_CODE_SKIP_PROMPT_HISTORY=1",
                f"LH_HARNESS_CLAUDE_ROLE={shlex.quote(role)}",
            ]
        )

        # MCP support remains opt-in. --strict-mcp-config keeps unrelated
        # user/project MCP servers out of every role. Per-episode generated
        # configs live under the harness-owned run directory, outside the agent
        # workspace, so they cannot be read by the agent but are picked up by
        # the adapter's --mcp-config path below.
        self.mcp_profile_name = mcp_profile
        self.run_dir = run_dir
        mcp_config = mcp_config or os.getenv("LH_HARNESS_CLAUDECODE_MCP_CONFIG")
        if mcp_config:
            candidate = Path(mcp_config).expanduser()
            if candidate.is_file():
                mcp_config = str(candidate.resolve())
        generated_mcp_path: str | None = None
        self.mcp_profile_resolved = {}
        self.mcp_profile_reason = ""
        # Graphify registration (task: graphify in every run): a run with
        # run_id/run_dir and a gateway key gets the graphify aliases merged
        # into whatever profile it resolves, so every run that registers with
        # fleet-admin carries the read-only graphify tools.  When no profile
        # was requested, the built-in "graphify" profile is used.  An explicit
        # mcp_config path still wins over the generated config, exactly as
        # before.
        if run_id and run_dir and gateway_configured(role):
            profile_name = mcp_profile or GRAPHIFY_PROFILE
            try:
                profile = resolve_profile(
                    role,
                    role_profile=profile_name,
                    run_profile=profile_name,
                    allow_auditor_write_mcp=allow_auditor_write_mcp,
                )
                if profile.name != "none":
                    profile = with_graphify(profile, task)
                rendered = render_mcp_config(
                    profile,
                    run_id=run_id,
                    role=role,
                    run_dir=run_dir,
                    session_id=episode_session_id(run_id, "round_unknown", role),
                )
                if rendered is not None:
                    generated_mcp_path = str(rendered)
                self.mcp_profile_resolved = {
                    "name": profile.name,
                    "reason": profile.reason,
                    "read_only": profile.read_only,
                    "source": profile.source,
                }
                self.mcp_profile_reason = profile.reason
                _record_profile_resolution(run_dir, role, profile)
            except ValueError as exc:
                # An auditor assigned a non-read-only profile is a configuration
                # error; fail fast so the operator sees a clear message.
                raise
            except Exception:
                # Other rendering failures leave the adapter without generated
                # MCP config; the run proceeds with whatever was explicitly
                # supplied or none at all.
                generated_mcp_path = None
                self.mcp_profile_resolved = {}
                self.mcp_profile_reason = ""
        resolved_add_dirs = list(add_dirs or [])
        env_add_dirs = os.getenv("LH_HARNESS_CLAUDECODE_ADD_DIRS") or os.getenv(
            "LH_HARNESS_MCP_ADD_DIRS"
        )
        if env_add_dirs:
            resolved_add_dirs.extend(part for part in env_add_dirs.split(os.pathsep) if part)
        if resolved_add_dirs:
            raise ValueError(
                "Claude Code role isolation does not allow additional directories; "
                "put task files inside the run workspace instead."
            )

        isolation = role_isolation.current()
        # With an executor user, the executor reads its own MCP config from a
        # copy in its per-run directory (the run directory is private to the
        # harness); prepare_executor_files refreshes the copy per episode.
        self._executor_mcp_source: str | None = None
        if (
            isolation is not None
            and generated_mcp_path
            and role_isolation.is_workspace_writer_role(role)
        ):
            self._executor_mcp_source = generated_mcp_path
            generated_mcp_path = isolation.executor_path("mcp", f"{role}.mcp.json")

        if is_auditor_role(role):
            env_parts.extend(
                [
                    "GIT_OPTIONAL_LOCKS=0",
                    "GIT_PAGER=cat",
                    "PAGER=cat",
                ]
            )
            auditor_env_overrides = dict(policy.env_overrides)
            if isolation is not None:
                # The workspace belongs to the executor user; git run by the
                # auditor must still accept it.
                auditor_env_overrides = role_isolation.git_safe_directory_overrides(
                    auditor_env_overrides, [str(isolation.workspace)]
                )
            for key, value in auditor_env_overrides.items():
                if value is not None:
                    env_parts.append(f"{key}={shlex.quote(value)}")

        # Variables that must be removed from the subprocess environment are
        # deleted from the env dict passed to Popen (see run_episode); they must
        # never be rendered as shell arguments such as --unsetenvvar=..., which
        # /bin/sh treats as a command name and fails with "not found".
        self._env_unset_keys = (
            tuple(
                key
                for key, value in policy.env_overrides.items()
                if value is None
            )
            if is_auditor_role(role)
            else ()
        )

        env_prefix = (" ".join(env_parts) + " ") if env_parts else ""
        command_parts = [
            "claude",
            "--print",
            "--output-format",
            "stream-json",
            "--verbose",
            "--dangerously-skip-permissions",
            # Honor the role-isolation contract described above: without this
            # flag Claude Code auto-loads the workspace's .mcp.json, and large
            # MCP tool inventories can push built-in tool schemas out of the
            # context window on local models. Only an explicit mcp_config
            # (--mcp-config below) is ever loaded.
            "--strict-mcp-config",
        ]
        deny_tools = [*policy.disallowed_tools, *path_deny_rules(hidden_paths)]
        if deny_tools:
            command_parts.append("--disallowedTools")
            command_parts.extend(shlex.quote(tool) for tool in deny_tools)
        self.computer_mcp_configured = bool(policy.load_computer_mcp and (mcp_config or generated_mcp_path))
        effective_mcp_config = generated_mcp_path or mcp_config
        if self.computer_mcp_configured and effective_mcp_config:
            command_parts.extend(["--mcp-config", shlex.quote(effective_mcp_config)])
        command_parts.extend(["--model", shlex.quote(model)])
        # Claude Code warns and continues at its default when the value is not
        # one it knows, so an unusable effort will not fail the run here.
        if effort:
            command_parts.extend(["--effort", shlex.quote(effort)])

        self.role = role
        self.policy = policy
        self.reasoning_effort = effort
        self.run_id = run_id
        # Queue provenance for request metadata (reporting slice B): the
        # launcher stamps the entry's queue id and trio onto the worker, and
        # every LLM request below carries them for per-trio reporting.
        self.queue_id = queue_id
        self.trio = trio
        # Snapshot-only exclusions: unlike hidden_paths these are not denied
        # to the agent — the guard just refrains from walking directories that
        # legitimately churn (build outputs) during an audit window.
        self.guard_exclude_paths = tuple(guard_exclude_paths)
        super().__init__(
            command_template=f"{env_prefix}{' '.join(command_parts)} < {{prompt_path}}",
            prompt_dir=prompt_dir,
            workspace_path=workspace_path,
            visible_output_parser=extract_claude_visible_output,
            hidden_paths=hidden_paths,
        )

    async def prepare_executor_files(self, isolation) -> None:
        source = self._executor_mcp_source
        if not source or not self.computer_mcp_configured:
            return
        data = Path(source).read_bytes()
        await asyncio.to_thread(
            isolation.write_as_executor,
            isolation.executor_path("mcp", f"{self.role}.mcp.json"),
            data,
        )

    def episode_env(self, label: str) -> dict[str, str]:
        # Stamp run/round/role onto every proxied request as LiteLLM tags so
        # proxy-side observability (Langfuse per-key logging) can group traces
        # by harness run. Claude Code forwards ANTHROPIC_CUSTOM_HEADERS
        # ("Name: value") on each API call; the tag values carry no secrets.
        session_id = episode_session_id(self.run_id, label, self.role)
        if not session_id or session_id == "unknown":
            return {}
        tags = f"lh-run/{self.run_id},{_extract_round_tag(label)},{self.role},lh-session/{session_id}"
        # Langfuse v4 aggregates and filters on the observation, so the run must
        # be a real session on every cost-bearing generation, not only a tag.
        # LiteLLM maps x-litellm-session-id to the Langfuse session (one session
        # per harness run; the episode stays in the lh-session/ tag). Headers
        # are newline-separated, one "Name: value" per line.
        #
        # Reporting slice B: the five reporting metadata keys (run_id,
        # queue_id, trio, role, round) ride the same header channel. The task
        # assumed the LiteLLM request-body "metadata" field, but Claude Code
        # owns its HTTP body and exposes no body hook, so the single attach
        # point uses the documented header convention instead: LiteLLM's
        # Langfuse integration merges request headers named "langfuse_*" into
        # the logged generation metadata (docs.litellm.ai/docs/proxy/logging,
        # "Logging Metadata to Langfuse"; litellm <= v1.100.x
        # integrations/langfuse/langfuse.py add_metadata_from_header). Values
        # are the same non-secret ids the tags already carry.
        metadata_headers = [
            f"langfuse_run_id: {self.run_id}",
            f"langfuse_queue_id: {_metadata_value(self.queue_id)}",
            f"langfuse_trio: {_metadata_value(self.trio)}",
            f"langfuse_role: {self.role}",
            f"langfuse_round: {_extract_round_tag(label)}",
        ]
        return {
            "ANTHROPIC_CUSTOM_HEADERS": "\n".join(
                [
                    f"x-litellm-tags: {tags}",
                    f"x-litellm-session-id: {self.run_id}",
                    *metadata_headers,
                ]
            )
        }

    def episode_session_id(self, label: str) -> str:
        """Derived session id used to join a run's episodes in the proxy logs."""
        return episode_session_id(self.run_id, label, self.role)

    async def run_episode(
        self,
        prompt: str,
        env: Environment,
        budget: EpisodeBudget,
        live_trajectory_path: str | None = None,
    ) -> EpisodeResult:
        before = (
            snapshot_workspace(
                self.workspace_path,
                (*self.hidden_paths, *self.guard_exclude_paths),
            )
            if is_auditor_role(self.role)
            else None
        )
        self.mcp_profile_resolved = {}
        self.mcp_profile_reason = ""

        # Carry per-episode env into the subprocess, removing auditor-unset keys.
        label = _episode_prompt_label(live_trajectory_path)
        if is_auditor_role(self.role):
            # The auditor's child gets an environment built FROM SCRATCH: no
            # inherited GH_TOKEN / GITHUB_TOKEN, no inherited gh login, and
            # GH_TOKEN set only from the auditor's own token variable.  This
            # supersedes the per-key unsetting below, which the scrubbed
            # environment already implies.  The episode id ({run}.{round}.
            # {role}) is stamped on top so the read-only PR verifier's
            # verification-step budget is keyed to this structured episode
            # boundary -- one three-pass budget per auditor episode.
            env = _AuditorEnvWrapper(env, episode_id=self.episode_session_id(label))
        elif self._env_unset_keys:
            env = _EnvUnsetWrapper(env, self._env_unset_keys)
        result = await super().run_episode(
            prompt,
            env,
            budget,
            live_trajectory_path=live_trajectory_path,
        )
        label = _episode_prompt_label(live_trajectory_path)
        result.metadata.update(
            {
                "claude_role": self.role,
                "claude_permission_mode": self.policy.permission_mode,
                "claude_dangerously_skip_permissions": True,
                "claude_hooks_enabled": False,
                "claude_native_sandbox_enabled": False,
                "claude_tool_policy": "default-minus-disallowed",
                "claude_disallowed_tools": list(self.policy.disallowed_tools),
                "claude_computer_mcp_loaded": self.computer_mcp_configured,
                "claude_workspace_read_only": self.policy.workspace_read_only,
                "claude_reasoning_effort": self.reasoning_effort,
                "lh_session_id": episode_session_id(self.run_id, label, self.role),
                "mcp_profile": self.mcp_profile_name,
                "mcp_profile_resolved": self.mcp_profile_resolved,
            }
        )
        _inject_session_header_into_mcp_config(
            self.run_id,
            label,
            self.role,
            self.run_dir,
            mcp_profile_name=self.mcp_profile_name,
        )
        if before is not None:
            after = snapshot_workspace(
                self.workspace_path,
                (*self.hidden_paths, *self.guard_exclude_paths),
            )
            diff = workspace_snapshot_diff(before, after)
            result.metadata.update(diff)
            # Record the effective exclusions with every audited episode so
            # the guard's reduced coverage is visible in the run artifacts.
            result.metadata["verifier_guard_exclude_paths"] = list(self.guard_exclude_paths)
            snapshot_errors = diff.get("verifier_workspace_snapshot_errors")
            if snapshot_errors:
                # Escalate only a successful status: a real timeout (or
                # cancellation) is stronger evidence and must stay visible to the
                # runtime-failure classifier.
                if result.status == "done":
                    result.status = "error"
                guard_error = GUARD_REJECTION_MESSAGE
                result.error = f"{result.error}\n{guard_error}".strip() if result.error else guard_error
        return result


class _EnvUnsetWrapper:
    """Wrap an Environment so that exec() drops named keys from the child env."""

    def __init__(self, env: Environment, keys: tuple[str, ...]) -> None:
        self._env = env
        self._keys = keys

    def __getattr__(self, name: str) -> Any:
        # Delegate all other Environment attributes (upload, download,
        # staging_dir, etc.) to the wrapped environment unchanged.
        return getattr(self._env, name)

    async def exec(
        self,
        command: str,
        timeout: int = 30,
        tee_path: str | None = None,
    ) -> Any:
        # LocalEnvironment copies os.environ in the child process. We cannot
        # pass a custom env dict through the Environment protocol, so we curate
        # the parent process's os.environ in place for the duration of the call.
        # This is safe here because the wrapper is only used for single-threaded
        # local agent runs and the keys are restored immediately after exec.
        import os as _os

        saved: dict[str, str | None] = {}
        for key in self._keys:
            saved[key] = _os.environ.pop(key, None)
        try:
            return await self._env.exec(command, timeout=timeout, tee_path=tee_path)
        finally:
            for key, value in saved.items():
                if value is not None:
                    _os.environ[key] = value


class AuditorEnvUnsupported(RuntimeError):
    """An Environment cannot host the auditor's scrubbed child env.

    Raised fail-closed by :class:`_AuditorEnvWrapper` when the wrapped
    environment's ``exec`` does not accept ``child_env``.  The auditor must
    never fall back to mutating the parent's process-global ``os.environ``:
    see :class:`_AuditorEnvWrapper` for why that cannot be safe across an
    ``await``.
    """


class _AuditorEnvWrapper:
    """Wrap an Environment so the auditor's child gets a FROM-SCRATCH env.

    The auditor must not inherit the executor's authority.  An inherited
    ``GH_TOKEN`` / ``GITHUB_TOKEN``, or an inherited ``gh`` login under
    ``$HOME/.config/gh``, would let a ``gh auth token`` or ``gh config get
    oauth_token`` print a write-capable credential into the auditor's
    context.

    So the child environment is not "the parent environment, minus a few
    names": it is built from scratch by
    :func:`lh_harness.auditor_env.build_auditor_subprocess_env`, with
    ``GH_CONFIG_DIR`` pointing at a fresh empty directory and ``GH_TOKEN``
    set only from the auditor's own token variable.

    Where the environment supports an explicit child env
    (:meth:`lh_harness.environment.local.LocalEnvironment.exec`), it is
    passed through directly.  Where it does not, the wrapper FAILS CLOSED:
    it raises :class:`AuditorEnvUnsupported` rather than mutating the
    parent's process-global ``os.environ``.  Curating ``os.environ`` in
    place cannot be made safe across an ``await`` -- any other coroutine in
    the same process (the executor's git/gh calls, a second auditor exec)
    would run with the scrubbed environment during that window, and two
    overlapping auditor execs could each restore the other's snapshot and
    leave the process permanently without its own credentials.  There is
    currently exactly one concrete ``Environment`` (``LocalEnvironment``)
    and it accepts ``child_env``; a new implementation that does not must
    opt in before it can host an auditor.
    """

    def __init__(self, env: Environment, *, episode_id: str = "") -> None:
        self._env = env
        self._episode_id = str(episode_id or "")
        self.child_env: dict[str, str] = {}

    def __getattr__(self, name: str) -> Any:
        # Delegate all other Environment attributes (upload, download,
        # staging_dir, etc.) to the wrapped environment unchanged.
        return getattr(self._env, name)

    async def exec(
        self,
        command: str,
        timeout: int = 30,
        tee_path: str | None = None,
    ) -> Any:
        self.child_env = build_auditor_subprocess_env(episode_id=self._episode_id)
        exec_fn = getattr(self._env, "exec", None)
        params = inspect.signature(exec_fn).parameters
        if "child_env" in params:
            return await exec_fn(
                command,
                timeout=timeout,
                tee_path=tee_path,
                child_env=self.child_env,
            )

        # Fail closed.  The previous fallback curated the parent's
        # process-global os.environ in place across the awaited exec, which
        # leaks the scrubbed environment into every concurrent coroutine in
        # this process and can corrupt the env permanently when two auditor
        # execs overlap.  The auditor must not run on that path.
        raise AuditorEnvUnsupported(
            "the auditor's scrubbed child environment cannot be applied: "
            f"{type(self._env).__name__}.exec does not accept child_env; "
            "the environment must opt in to child_env (see "
            "_AuditorEnvWrapper) -- refusing to mutate the process-global "
            "os.environ across an await"
        )


def episode_session_id(run_id: str | None, label: str, role: str) -> str:
    """Derived session id used to join a run's episodes in the proxy logs."""
    if not run_id:
        return "unknown"
    round_tag = _extract_round_tag(label)
    return f"{run_id}.{round_tag}.{role}"


def _extract_round_tag(label: str) -> str:
    match = re.match(r"round_\d+", label)
    return match.group(0) if match else "round_unknown"


def _metadata_value(value: str | None) -> str:
    """Queue-sourced metadata values keep a stable placeholder when unset.

    Direct (non-queue) launches have no queue id or trio; the reporting side
    reads empty strings as NULL, so an explicit marker keeps the header count
    (and therefore the request shape) identical on every launch path.
    """
    return value if value else "unknown"


def _record_profile_resolution(
    run_dir: str | None,
    role: str,
    profile: "McpProfile",
) -> None:
    """Write a durable record of the resolved MCP profile for snapshot provenance."""

    if not run_dir:
        return
    target_dir = Path(run_dir) / "harness"
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    target = target_dir / "mcp_profile_resolution.json"
    data: dict[str, Any] = {}
    try:
        if target.is_file():
            data = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    data[role] = {
        "name": profile.name,
        "reason": profile.reason,
        "read_only": profile.read_only,
        "source": profile.source,
    }
    try:
        target.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _inject_session_header_into_mcp_config(
    run_id: str | None,
    label: str,
    role: str,
    run_dir: str | None,
    mcp_profile_name: str | None = None,
) -> None:
    """If a generated MCP config exists for this role, inject the session header.

    When mcp_profile_name is "none", no config was generated and injection is
    skipped.  This keeps the adapter usable for deployments without a gateway.
    """
    if not run_dir or mcp_profile_name == "none":
        return
    config_path = Path(run_dir) / "harness" / "mcp" / f"{role}.mcp.json"
    if not config_path.is_file():
        return
    try:
        data = json.loads(config_path.read_text())
        servers = data.get("mcpServers", {})
        session_id = episode_session_id(run_id, label, role)
        for server in servers.values():
            headers = server.setdefault("headers", {})
            headers["X-LH-Session"] = session_id
        config_path.write_text(json.dumps(data, indent=2))
    except Exception:
        pass
