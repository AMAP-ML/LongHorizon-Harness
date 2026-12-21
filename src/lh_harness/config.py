from __future__ import annotations

import importlib
import os
import re
import sys
from pathlib import Path
from typing import Any

from .types import MAX_ROUNDS

try:
    tomllib = importlib.import_module("tomllib")
except ModuleNotFoundError:
    tomllib = importlib.import_module("tomli")

PROJECT_CONFIG_PATH = Path(".lh-harness/config.toml")
# Explicit override for the run config file; wins over both lookups below.
ENV_PROJECT_CONFIG = "LH_HARNESS_PROJECT_CONFIG"


def resolve_run_config_path(argv: list[str] | None = None) -> Path:
    """Pick the config.toml a ``run`` reads its defaults from.

    Queue-launched runs start with cwd = the task workspace, so the relative
    ``PROJECT_CONFIG_PATH`` only finds a file when that workspace carries its
    own ``.lh-harness/config.toml``.  On CT110 (2026-10-11) every q2-*/q3-*
    clone lacked one, and those runs silently fell back to the dataclass
    budgets (manager/auditor 300 s) while the node-level
    ``/home/harness/work/.lh-harness/config.toml`` said 600/900.  Order:

    1. ``LH_HARNESS_PROJECT_CONFIG`` (explicit path);
    2. ``./.lh-harness/config.toml`` (the workspace's own file);
    3. ``<runs-root>/../config.toml``, the node-level file next to the runs
       directory the launcher already passes as ``--runs-root``.

    Returns ``PROJECT_CONFIG_PATH`` when none exists, so callers keep their
    "missing file means no defaults" behaviour.
    """

    explicit = os.environ.get(ENV_PROJECT_CONFIG, "").strip()
    if explicit:
        return Path(explicit).expanduser()
    if PROJECT_CONFIG_PATH.is_file():
        return PROJECT_CONFIG_PATH
    runs_root = _argv_option(argv if argv is not None else sys.argv[1:], "--runs-root")
    if not runs_root:
        runs_root = os.environ.get("LH_HARNESS_RUNS_ROOT", "").strip()
    if runs_root:
        candidate = Path(runs_root).expanduser().resolve().parent / "config.toml"
        if candidate.is_file():
            return candidate
    return PROJECT_CONFIG_PATH


def _argv_option(argv: list[str], flag: str) -> str:
    for index, token in enumerate(argv):
        if token == flag and index + 1 < len(argv):
            return argv[index + 1]
        if token.startswith(flag + "="):
            return token.split("=", 1)[1]
    return ""

_AGENT_CHOICES = {"claude_code", "codex", "deepseek_harness", "opencode"}
_ROLE_NAMES = {
    "manager",
    "executor",
    "gui_executor",
    "cli_executor",
    "auditor",
    "gui_auditor",
    "cli_auditor",
    "final_response",
}
_TIMEOUT_NAMES = {"manager", "gui_executor", "cli_executor", "auditor"}
# Sub-keys of ``[run.context]`` (task T-B): rule-based tool-output trimming.
# The off switch is grouped with its bounds so a single ``[run.context]``
# block carries everything the trimmer needs.
_CONTEXT_KEYS = {
    "tool_output_trimming_enabled",
    "tool_output_keep_last_n",
    "tool_output_max_turns_old",
    "tool_output_truncation_chars",
}
_RUN_KEYS = {
    "agent",
    "model",
    "reasoning_effort",
    "env",
    "runs_root",
    "workspace",
    "harness_dir",
    "log_dir",
    "base_url",
    "prompt_language",
    "claude_mcp_config",
    "codex_mcp_config",
    "mcp_profile",
    "mcp_profiles",
    "mcp_add_dirs",
    "guard_exclude_paths",
    "max_rounds",
    "dashboard",
    "dashboard_port",
    "allow_auditor_write_mcp",
    "experience",
    "worker_memory_max",
    "roles",
    "timeouts",
    "context",
}
# Top-level tables a project config.toml may carry. [experience] is the
# instance's optional MSCE level-3 override (read by lh_harness.experience.seed,
# NOT a run default — it never lands on HarnessConfig and never changes the
# run flow); [run] and [queue] drive run defaults; [callers] carries the
# per-caller tool scoping and budget ceilings (task 174).
_TOP_LEVEL_KEYS = {"run", "queue", "experience", "callers", "asks"}
_QUEUE_TRIOS = {"kimi", "qwen"}
# Trios a config MAY define but that are never filled in by default.
_OPTIONAL_QUEUE_TRIOS = {"glm", "zai", "zaiq", "minimax"}
# Paxton's standing rule (2026-10-12): the kimi (synthetic) and glm (cloud)
# trios and the auditor model are never modified at runtime.  Any caller of
# set_trio_model / PUT /api/queue/trios that targets a protected trio is
# refused with HTTP 409 unless the request carries ``force: true`` AND the
# caller is verified as an SSO admin (then the write goes through and records
# the admin identity as ``updated_by``).  Capacity edits on protected trios
# remain allowed -- caps are operational, not modelling choices.
DEFAULT_PROTECTED_TRIOS = ("kimi", "glm", "qwen")
# Per-role overrides a trio may carry: <role>_agent / <role>_model for the
# three queue roles. A mixed trio (zaiq: manager+auditor on z.ai, executor
# on the local qwen lane) is expressed with these; unset roles use the
# trio-wide agent/model.
_TRIO_ROLES = ("manager", "executor", "auditor")
_TRIO_ROLE_KEYS = {f"{role}_{key}" for role in _TRIO_ROLES for key in ("agent", "model")}
# Per-caller tool scoping and budget ceilings (task 174). The complete set of
# tool names the MCP dispatch exposes; a caller's ``tools`` allowlist is
# validated against it. Granting a tool here is what also unlocks its REST
# twin (the resolve route checks the same allowlist).
_MCP_TOOL_NAMES = frozenset(
    {
        "harness_enqueue_task",
        "harness_list_queue",
        "harness_run_status",
        "harness_resolve_gate",
        "harness_annotate_run_gate",
        "harness_list_contentions",
    }
)
# Task 235: read-only overseer-state tools over the migrated apparatus archive.
# They are known to the dispatcher but deliberately NOT scoping-eligible: the
# overseer calls them from an authenticated loopback session that carries no
# caller identity, so requiring a ``tools`` grant would 401 them.  ``tools``
# allowlists keep validating against _MCP_TOOL_NAMES only (merged with 174).
_OVERSEER_TOOL_NAMES = frozenset(
    {
        "get_queue_entry",
        "list_queue",
        "get_task_history",
        "read_ledger",
        "list_open_asks",
        "get_handoff",
    }
)
# Task A3d: the writable open-asks store tools. Each is gated on ONE scope,
# granted per caller in [asks.grants] (never by the task-174 ``tools`` lists,
# and never by default): a verified caller identity (HMAC over caller+ts) is
# required for every call, whether or not [callers] scoping is ON.
ASK_SCOPES = ("overseer", "overseer:write", "overseer:apply")
ASK_TOOL_SCOPES: dict[str, str] = {
    "raise_open_ask": "overseer",
    "declare_ask_fields": "overseer",
    "respond_open_ask": "overseer:write",
    "clear_ask_secret": "overseer:write",
    "apply_ask_secret": "overseer:apply",
}
_ASK_TOOL_NAMES = frozenset(ASK_TOOL_SCOPES)
# Task A3d (D1): the STATIC allow-list of places ``apply_ask_secret`` may write
# a sealed secret to. It lives in code on purpose: adding a target is a
# reviewed PR, never a config edit. Each entry names the file and the variable
# written and the format the value must match before anything is sent. The
# separate-uid vault helper (scripts/ask-apply/lh-ask-vault) carries an
# identical copy (a test keeps the two equal); only it holds the ssh key.
ASK_APPLY_TARGETS: dict[str, dict[str, str]] = {
    "ct202-mcp-tools-env:GITHUB_MCP_TOKEN": {
        "kind": "ssh-env-file",
        "file": "/opt/cognizioware-mcp-tools/mcp-tools.env",
        "variable": "GITHUB_MCP_TOKEN",
        "value_pattern": r"(github_pat_[A-Za-z0-9_]{20,255}|gh[pousr]_[A-Za-z0-9]{20,255})",
    },
}
# The full dispatcher surface: unknown-tool 404 decisions use this set.
_MCP_DISPATCH_TOOL_NAMES = _MCP_TOOL_NAMES | _OVERSEER_TOOL_NAMES | _ASK_TOOL_NAMES
_CALLER_KEYS = {
    "secret_env",
    "tools",
    "max_entries_per_hour",
    "max_rounds_clamp",
    "rest_run_control",
}
# ``anon`` is synthesized by the auth path whenever the HMAC over (caller, ts)
# is missing or bad; it always has an empty allowlist and must never be
# configurable.
_RESERVED_CALLER = "anon"
_CALLER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
# Defaults from the migration doc's caller table (section 3.4/3.5): chat-agent
# gets the three queue tools and the tight ceilings; operator/overseer/hydra
# get every tool and no ceilings. ``rest_run_control`` marks the overseer's
# extra REST run-control routes (beyond the resolve twin, which follows the
# tools allowlist). Hydra enforces its own rationale + identity on top, so it
# needs no extra REST surface here. ``secret_env`` is derived per name below.
_ALL_TOOLS = sorted(_MCP_TOOL_NAMES)
_CALLER_DEFAULTS: dict[str, dict[str, Any]] = {
    "chat-agent": {
        "tools": ["harness_enqueue_task", "harness_list_queue", "harness_run_status"],
        "max_entries_per_hour": 10,
        "max_rounds_clamp": 50,
        "rest_run_control": False,
    },
    "operator": {
        "tools": _ALL_TOOLS,
        "max_entries_per_hour": None,
        "max_rounds_clamp": None,
        "rest_run_control": False,
    },
    "overseer": {
        "tools": _ALL_TOOLS,
        "max_entries_per_hour": None,
        "max_rounds_clamp": None,
        "rest_run_control": True,
    },
    "hydra": {
        "tools": _ALL_TOOLS,
        "max_entries_per_hour": None,
        "max_rounds_clamp": None,
        "rest_run_control": False,
    },
}


def _caller_secret_env(name: str) -> str:
    return f"LH_HARNESS_CALLER_{name.upper().replace('-', '_')}_SECRET"
_QUEUE_CAPACITY_KEYS = {
    "kimi_max",
    "qwen_max",
    "glm_max",
    "zai_max",
    "zaiq_max",
    "minimax_max",
    "min_healthy_keys",
    "key_health_url",
    "poll_seconds",
    "max_retries",
    "quota_fallbacks",
    "quota_backoff_minutes",
}
# ``[queue] node_max_runs`` — the node-wide active-run ceiling the fleet
# registry advertises (``maxConcurrentRuns``).  It is deliberately NOT in
# ``[queue.capacity]``: every ``<trio>_max`` key there is a PER-TRIO cap, and
# summing those is what let ct110 reach 11 active runs against an advertised
# maximum of 5 (2026-10-22).  One value, one place.
#
# The harness itself had no such value (the advertised number lives in the
# Hydra node registry, a different repo), so this key is new.  The default
# mirrors the value ct110 advertises today (``maxConcurrentRuns: 5``,
# docs/LEDGER.md:5237); a node that advertises something else (ct111: 2,
# docs/nodes/ct111-cfo1.md:54) sets it explicitly.
DEFAULT_NODE_MAX_RUNS = 5

_STRING_KEYS = {
    "model",
    "runs_root",
    "workspace",
    "harness_dir",
    "log_dir",
    "base_url",
    "claude_mcp_config",
    "codex_mcp_config",
    "mcp_profile",
}

CONFIG_TEMPLATE = """# LongHorizon-Harness project defaults.
# Explicit CLI arguments override these values.

[run]
agent = "codex"
model = "gpt-5.6-sol"

# Reasoning depth, forwarded to whichever backend exposes it (Codex through
# `model_reasoning_effort`, Claude Code through `--effort`, OpenCode through
# `--variant`). Any value the backend accepts is allowed, so a newer tier does
# not need a harness release. Leave unset to keep the provider's own setting.
# reasoning_effort = "high"

env = "local"
runs_root = "./.lh-harness/runs"
# Agents work in the directory lh-harness was started from unless set here.
# workspace = "./workspace"
# harness_dir = "./.lh-harness/runs/<run-id>/harness"
# log_dir = "./lh_harness"

# base_url = "https://api.example.com/v1"

prompt_language = "en"
# Each agent reads its own format; installed plugins are loaded automatically.
# claude_mcp_config = "/path/to/mcp.json"
# codex_mcp_config = "/path/to/mcp.toml"
mcp_add_dirs = []

# Build/cache directories the auditor read-only guard should not snapshot,
# e.g. ["target", "node_modules", "build", ".venv"]. Agents can still read
# them. Exclusions must stay inside the workspace; ".git" and harness-owned
# control/state paths are rejected at startup, and the effective list is
# echoed at run start and recorded in each audited episode's metadata.
# Passing --guard-exclude-path replaces this list rather than adding to it.
guard_exclude_paths = []

max_rounds = 25

# Per-run worker memory isolation (TASK 202 + 208). Each run's worker is
# capped at this RESIDENT-memory limit (a per-episode child cgroup's
# memory.max under the service's delegated cgroup subtree, or a systemd
# scope's MemoryMax where a manager is reachable) so one run's memory blowup
# is OOM-killed alone instead of failing the whole lh-harness service. The
# default (2G) is sized from CT110's measured agent-worker RESIDENT use — VmRSS
# 0.26 GiB, high-water 0.29 GiB (2026-09-18), against 6.0 GiB of physical RAM —
# with roughly seven times headroom and still below RAM, which is what lets the
# cgroup limit fire before the kernel OOM-kills globally. (The 9.27 GiB figure
# often quoted for these agents is VmPeak, an ADDRESS-SPACE number, and must
# never size an RSS bound.); a memory.max bound
# counts resident pages only, never the ~5.3 GiB of address space Node 22/V8
# reserves before the worker touches a page. The
# LH_HARNESS_WORKER_MEMORY_MAX environment variable overrides this value.
# worker_memory_max = "2G"

dashboard = true
# Embedded dashboards use an OS-assigned port by default so concurrent runs
# cannot accidentally share or race a fixed listener. Standalone `web` keeps
# its explicit 8799 default for the operator-facing control plane.
dashboard_port = 0

# MSCE experience layer (Phase 1): persist valued L1 traces to
# role_orchestration/experience.jsonl in the run dir at finalization. Off by
# default; LH_HARNESS_EXPERIENCE=1 overrides in either direction.
# experience = false

[run.timeouts]
manager = 300
gui_executor = 1800
cli_executor = 1800
auditor = 300

# Rule-based tool-output trimming (task T-B). After an episode finishes the
# harness walks its parsed trajectory and clears old tool results by rule:
# the last ``tool_output_keep_last_n`` tool results keep their original text;
# any other tool result older than ``tool_output_max_turns_old`` turns AND
# longer than ``tool_output_truncation_chars`` is reduced to its first
# ``tool_output_truncation_chars`` characters plus the one-line stub
# "[tool output cleared: <tool> <bytes> bytes, turn <k>]". Everything else
# outside the kept window becomes the stub alone. No LLM summarisation runs
# before this; any existing summarisation (when configured) runs only after.
# Set ``tool_output_trimming_enabled = false`` to disable end-to-end.
[run.context]
tool_output_trimming_enabled = true
tool_output_keep_last_n = 4
tool_output_max_turns_old = 3
tool_output_truncation_chars = 500

[run.roles.manager]
# agent = "codex"
# model = "gpt-5.6-sol"
# reasoning_effort = "high"

[run.roles.executor]
# agent = "codex"
# model = "gpt-5.6-sol"

[run.roles.gui_executor]
# agent = "codex"
# model = "gpt-5.6-sol"

[run.roles.cli_executor]
# agent = "codex"
# model = "gpt-5.6-sol"

[run.roles.auditor]
# agent = "codex"
# model = "gpt-5.6-sol"

[run.roles.gui_auditor]
# agent = "codex"
# model = "gpt-5.6-sol"

[run.roles.cli_auditor]
# agent = "codex"
# model = "gpt-5.6-sol"

# Writes the closing reply to you; falls back to the manager's agent/model.
[run.roles.final_response]
# agent = "codex"
# model = "gpt-5.6-sol"

# Fleet queue configuration. Trios are named server-side so clients only ask
# for "kimi" or "qwen"; the service resolves the actual agent/model/profile.
# [queue.trios.kimi]
# agent = "claude_code"
# model = "kimi-k2.7-code:cloud"
# mcp_profile = "ops"

# [queue.trios.qwen]
# agent = "codex"
# model = "qwen3.8"
# mcp_profile = "audit"

# Optional: dev work on the direct z.ai coding plan. An ADDITIONAL trio; it never
# replaces kimi, qwen or glm.
# [queue.trios.zai]
# agent = "claude_code"
# model = "glm-5.3:zai"
# mcp_profile = "ops"

# Optional: dev work on the MiniMax M Plan subscription (flat rate), through the
# gateway aliases minimax-m3:minimax / minimax-m2.7-highspeed:minimax. An
# ADDITIONAL trio; it never replaces another.
# [queue.trios.minimax]
# agent = "claude_code"
# model = "minimax-m3:minimax"
# manager_model = "minimax-m2.7-highspeed:minimax"
# auditor_model = "minimax-m2.7-highspeed:minimax"
# mcp_profile = "ops"

# Optional: MIXED trio. Manager and auditor on the direct z.ai coding plan,
# executor on the local qwen lane. Per-role keys override the trio-wide
# agent/model for that role only. Count zaiq_max against the local qwen lanes
# together with qwen_max (CT110: two lanes).
# [queue.trios.zaiq]
# agent = "claude_code"
# model = "glm-5.3:zai"
# executor_model = "qwen3.8"
# mcp_profile = "ops"

# Optional: dev work on Ollama Cloud glm-5.3 (keyed, not the synthetic provider).
# [queue.trios.glm]
# agent = "claude_code"
# model = "glm-5.3:cloud"
# mcp_profile = "ops"

# [queue.capacity]
# kimi_max = 3          # concurrent kimi runs allowed
# qwen_max = 1          # concurrent qwen runs allowed (QA only, one at a time)
# glm_max = 1           # concurrent glm runs (only used when the trio is defined)
# zai_max = 5           # concurrent zai runs (only used when the trio is defined)
# zaiq_max = 1          # concurrent zaiq runs; shares the local qwen lanes with qwen_max
# minimax_max = 2       # concurrent minimax runs (only used when the trio is defined)
# min_healthy_keys = 2  # healthy Ollama Cloud keys required before kimi launches
# key_health_url = "https://litellm.easybutt0n.ai/health"
# poll_seconds = 15
# max_retries = 2       # maximum number of retry attempts for failed entries
# quota_backoff_minutes = [30, 90]  # wait before retrying a provider quota /
#                       # rate-limit (429) failure: 1st retry, 2nd retry, ...
#                       # (later retries reuse the last value). A reset time in
#                       # the provider error wins when it is later.

# [queue]
# node_max_runs = 5     # NODE-level active-run ceiling for this node: the
#                       # launcher refuses to launch once this many runs are
#                       # ACTIVE here, whatever the per-trio caps below say.
#                       # Must match the maximum the fleet registry advertises
#                       # for this node (``maxConcurrentRuns``). The per-trio
#                       # caps still apply; the tighter of the two wins.
# observe = false       # shadow (observe) mode: the launcher computes the full
#                       # launch decision but starts NOTHING -- it appends
#                       # queue.shadow_launch / queue.shadow_skip records to
#                       # runs_root/queue/shadow.jsonl and leaves every entry
#                       # pending. Flip to false to promote the launcher; that
#                       # is the whole code change (migration §5 Step 2).
# occupancy_ignore_dirty = false
#                       # Set true to stop treating a dirty tree (git status
#                       # --porcelain non-empty) or a local branch with commits
#                       # not on origin/main as an OCCUPIED workspace. Per-
#                       # environment overseer override; active-run ownership
#                       # always applies.
# default_time_limit_minutes = 120
#                       # Optional per-task wall-clock limit (1-1440 minutes
#                       # from launch) for entries that set no
#                       # time_limit_minutes of their own. Unset = no limit.
#                       # The launcher stops an expired run and does not
#                       # requeue it (failure cause time_limit).

# MSCE experience levels L2/L3 (Paxton 2026-09-08): instance overrides for the
# seeded defaults shipped in lh_harness.experience.seed. Read-only knowledge —
# never a run default, never changes the run flow. Entries APPEND to the
# built-in L3 environment items; give an entry its own id and set supersedes
# to replace a seeded item (the seed record is kept, marked superseded_by).
# [[experience.environment]]
# id = "l3.host.mynode"
# kind = "host"              # host | constraint | routing_backend | note
# summary = "what this host is for"
# detail = {hostname = "mynode", can_run = ["bash", "docker heads"]}
#
# [[experience.environment]]
# id = "l3.backend.synthetic.packs-4"
# kind = "routing_backend"
# summary = "synthetic pack count raised to 4 on 2026-09-12"
# supersedes = "l3.backend.synthetic"

# Per-caller tool scoping and budget ceilings (task 174; migration doc
# section 3.4-3.5). Every caller presents its name via the X-Harness-Caller
# REST header or the MCP `caller` field, plus an HMAC over (caller, ts) signed
# with the secret stored in the environment variable named by `secret_env`.
# THE CONFIG HOLDS THE ENV VARIABLE NAME ONLY -- never a secret value.
# Missing/bad signatures are treated as the "anon" caller, whose allowlist is
# empty (401). Defaults (used for callers omitted here):
#   chat-agent: tools = [harness_enqueue_task, harness_list_queue,
#                        harness_run_status],
#               max_entries_per_hour = 10, max_rounds_clamp = 50
#   operator:   all tools, no ceilings
#   overseer:   all tools, no ceilings, rest_run_control = true
#   hydra:      all tools, no ceilings
#
# [callers."chat-agent"]
# secret_env = "LH_HARNESS_CALLER_CHAT_AGENT_SECRET"
# tools = ["harness_enqueue_task", "harness_list_queue", "harness_run_status"]
# max_entries_per_hour = 10   # 429 + Retry-After past this many enqueues/hour
# max_rounds_clamp = 50       # enqueue with more rounds -> 422, never truncated
#
# [callers.operator]
# secret_env = "LH_HARNESS_CALLER_OPERATOR_SECRET"
#
# [callers.overseer]
# secret_env = "LH_HARNESS_CALLER_OVERSEER_SECRET"
#
# [callers.hydra]
# secret_env = "LH_HARNESS_CALLER_HYDRA_SECRET"

# Writable open-asks store (task A3d), development only: production keeps
# the grants in the separate-uid vault helper's config (docs/ask-store.md).
# Nobody may write until a caller is granted a scope; the table does NOT turn
# on [callers] scoping and is read only by the ask loader. REMOVE IT before
# rolling back to a build older than PR #100, which rejects the table.
# Each caller signs with LH_HARNESS_CALLER_<NAME>_SECRET (env NAME only).
#   overseer        raise_open_ask, declare_ask_fields
#   overseer:write  respond_open_ask, clear_ask_secret (fleet-admin only)
#   overseer:apply  apply_ask_secret (the overseer's caller only)
# [asks.grants]
# "fleet-admin" = ["overseer:write"]
# overseer = ["overseer", "overseer:apply"]
"""


class ProjectConfigError(ValueError):
    pass


def create_project_config(
    path: str | Path = PROJECT_CONFIG_PATH,
    *,
    force: bool = False,
) -> Path:
    target = Path(path)
    if target.exists() and not force:
        raise FileExistsError(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(CONFIG_TEMPLATE, encoding="utf-8")
    return target


def load_run_defaults(path: str | Path | None = None) -> dict[str, Any]:
    # No explicit path: resolve the workspace file, else the node-level one
    # (see resolve_run_config_path). Callers that pass a path keep it as is.
    source = Path(path) if path is not None else resolve_run_config_path()
    if not source.is_file():
        return {}
    try:
        with source.open("rb") as fh:
            payload = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ProjectConfigError(f"could not read {source}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ProjectConfigError(f"{source} must contain a TOML table")
    unknown_root = set(payload) - _TOP_LEVEL_KEYS
    if unknown_root:
        raise ProjectConfigError(f"unknown top-level key(s): {_names(unknown_root)}")
    experience = payload.get("experience", {})
    if not isinstance(experience, dict):
        raise ProjectConfigError("[experience] must be a TOML table")
    run = payload.get("run", {})
    if not isinstance(run, dict):
        raise ProjectConfigError("[run] must be a TOML table")
    result = _flatten_run_table(run)
    queue = payload.get("queue", {})
    if isinstance(queue, dict):
        result["queue"] = _flatten_queue_table(queue)
    result["callers"] = _flatten_callers_table(payload.get("callers", {}), source)
    # [asks] (task A3d) is deliberately NOT parsed here: it has its own
    # loader (load_ask_grants), so a typo in it can only disable the ask
    # tools, never break run defaults or take the web API down.
    return result


def _flatten_asks_table(asks: Any, source: Path) -> dict[str, list[str]]:
    """Validate ``[asks]`` (task A3d) and return ``{caller: [scope, ...]}``.

    Only ``[asks.grants]`` is accepted. Grants are explicit: there are no
    default grants, so a deployment without the table refuses every ask-store
    write (fail closed). Defining ``[asks]`` does NOT turn on task-174
    ``[callers]`` scoping for the other tools.
    """
    if not isinstance(asks, dict):
        raise ProjectConfigError(f"[asks] in {source} must be a TOML table")
    asks = dict(asks)
    unknown = set(asks) - {"grants"}
    if unknown:
        raise ProjectConfigError(f"unknown [asks] key(s): {_names(unknown)}")
    grants = asks.get("grants", {})
    if not isinstance(grants, dict):
        raise ProjectConfigError("[asks.grants] must be a TOML table")
    result: dict[str, list[str]] = {}
    for name, scopes in grants.items():
        if name == _RESERVED_CALLER or not isinstance(name, str) or not _CALLER_NAME_RE.fullmatch(name):
            raise ProjectConfigError(f"[asks.grants] caller name {name!r} is not allowed")
        if not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes):
            raise ProjectConfigError(f"asks.grants.{name} must be an array of scope names")
        bad = set(scopes) - set(ASK_SCOPES)
        if bad:
            raise ProjectConfigError(f"asks.grants.{name}: unknown scope(s): {_names(bad)}")
        result[name] = sorted(set(scopes))
    return result


def load_ask_grants(path: str | Path = PROJECT_CONFIG_PATH) -> dict[str, list[str]]:
    """Return the ``[asks.grants]`` table of one TOML file, or ``{}``.

    Its own loader: only the ``[asks]`` table is read, so the file may be a
    dedicated grants file (``LH_HARNESS_ASK_GRANTS_FILE``) or the project
    config. Raises ProjectConfigError on a malformed table; callers turn that
    into "ask tools disabled", never a crash.
    """
    source = Path(path)
    if not source.is_file():
        return {}
    try:
        with source.open("rb") as fh:
            payload = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ProjectConfigError(f"could not read {source}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ProjectConfigError(f"{source} must contain a TOML table")
    return _flatten_asks_table(payload.get("asks", {}), source)


def config_defines_callers(path: str | Path) -> bool:
    """True only when the config file explicitly carries a [callers] table.

    Used by the WebAPI to decide whether per-caller scoping (task 174) is
    active: scoping is OFF unless the deployment declares [callers], which
    keeps the pre-174 bearer-only behavior for unconfigured deployments
    (merged decision -- see the server comment and PR).
    """
    source = Path(path)
    if not source.is_file():
        return False
    try:
        with source.open("rb") as handle:
            payload = tomllib.load(handle)
    except Exception:
        return False
    return isinstance(payload.get("callers"), dict)


def load_caller_configs(path: str | Path = PROJECT_CONFIG_PATH) -> dict[str, dict[str, Any]]:
    """Return the merged per-caller authorization table (task 174).

    Every key is a caller name ("anon" is never present: the auth path
    synthesizes it with an empty allowlist). Each value has:

    - ``secret_env``: name of the environment variable holding the caller's
      HMAC secret (name only -- the value is read only when a signature is
      verified, never from config).
    - ``tools``: MCP tool names this caller may dispatch; the REST resolve
      route is gated on ``harness_resolve_gate`` being in this list.
    - ``max_entries_per_hour``: enqueue ceiling, or None for unlimited
      (429 + Retry-After past the ceiling).
    - ``max_rounds_clamp``: highest max_rounds an enqueued entry may request,
      or None for unlimited (over it -> 422, never silently truncated).
    - ``rest_run_control``: True only for callers allowed on the overseer's
      extra REST run-control routes.
    """
    source = Path(path)
    if not source.is_file():
        return _flatten_callers_table({}, source)
    return load_run_defaults(source)["callers"]


def _flatten_callers_table(callers: Any, source: Path) -> dict[str, dict[str, Any]]:
    if not isinstance(callers, dict):
        raise ProjectConfigError(f"[callers] in {source} must be a TOML table")
    # Every configured name overlays the named-caller defaults; unknown names
    # start from deny-all (empty tools, no ceilings, no REST run control).
    merged: dict[str, dict[str, Any]] = {}
    names = set(_CALLER_DEFAULTS) | set(callers)
    for name in sorted(names):
        if name == _RESERVED_CALLER:
            raise ProjectConfigError(
                f"[callers.{name}] is reserved: the auth path always synthesizes "
                "'anon' with an empty allowlist"
            )
        if not isinstance(name, str) or not _CALLER_NAME_RE.match(name):
            raise ProjectConfigError(
                f"caller name {name!r} must match {_CALLER_NAME_RE.pattern!r}"
            )
        base = _CALLER_DEFAULTS.get(
            name,
            {
                "tools": [],
                "max_entries_per_hour": None,
                "max_rounds_clamp": None,
                "rest_run_control": False,
            },
        )
        spec: dict[str, Any] = {
            "secret_env": _caller_secret_env(name),
            "tools": list(base["tools"]),
            "max_entries_per_hour": base["max_entries_per_hour"],
            "max_rounds_clamp": base["max_rounds_clamp"],
            "rest_run_control": base["rest_run_control"],
        }
        overrides = callers.get(name, {})
        if not isinstance(overrides, dict):
            raise ProjectConfigError(f"[callers.{name}] must be a TOML table")
        unknown = set(overrides) - _CALLER_KEYS
        if unknown:
            raise ProjectConfigError(
                f"unknown [callers.{name}] key(s): {_names(unknown)}"
            )
        if "secret_env" in overrides:
            # Env NAME only; refusing empty/whitespace keeps mistakes loud.
            spec["secret_env"] = _string(overrides["secret_env"], f"callers.{name}.secret_env")
        if "tools" in overrides:
            tools = overrides["tools"]
            if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
                raise ProjectConfigError(
                    f"callers.{name}.tools must be an array of tool names"
                )
            unknown_tools = set(tools) - _MCP_TOOL_NAMES
            if unknown_tools:
                raise ProjectConfigError(
                    f"callers.{name}.tools: unknown tool(s): {_names(unknown_tools)}"
                )
            spec["tools"] = sorted(set(tools))
        if "max_entries_per_hour" in overrides:
            value = overrides["max_entries_per_hour"]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ProjectConfigError(
                    f"callers.{name}.max_entries_per_hour must be a non-negative integer"
                )
            spec["max_entries_per_hour"] = value
        if "max_rounds_clamp" in overrides:
            spec["max_rounds_clamp"] = _positive_int(
                overrides["max_rounds_clamp"], f"callers.{name}.max_rounds_clamp"
            )
        if "rest_run_control" in overrides:
            spec["rest_run_control"] = _boolean(
                overrides["rest_run_control"], f"callers.{name}.rest_run_control"
            )
        merged[name] = spec
    return merged


def _flatten_queue_table(queue: dict[str, Any]) -> dict[str, Any]:
    trios = queue.get("trios", {})
    if not isinstance(trios, dict):
        raise ProjectConfigError("[queue.trios] must be a TOML table")
    unknown_trios = set(trios) - _QUEUE_TRIOS - _OPTIONAL_QUEUE_TRIOS
    if unknown_trios:
        raise ProjectConfigError(f"unknown queue trio(s): {_names(unknown_trios)}")
    # ``database_url`` is a legitimate key (``queue.py`` reads it to build the
    # PgQueueStore) and the flattened result carries it onward so
    # ``_select_queue_store`` receives the DSN. The URL itself never contains
    # the password: deployments supply it out-of-band via the
    # ``LH_HARNESS_DB_PASSWORD`` environment variable (name only, never a
    # value), which ``pg_queue._resolve_connection_url`` appends at connect
    # time.
    unknown_queue_keys = set(queue) - {
        "trios",
        "capacity",
        "backend",
        "observe",
        "occupancy_ignore_dirty",
        "database_url",
        "default_time_limit_minutes",
        "protected_trios",
        "node_max_runs",
    }
    if unknown_queue_keys:
        raise ProjectConfigError(f"unknown [queue] key(s): {_names(unknown_queue_keys)}")
    observe = queue.get("observe", False)
    if not isinstance(observe, bool):
        raise ProjectConfigError("[queue].observe must be a boolean")
    # Occupancy override (task 173, scope 4): some environments (e.g. one
    # workspace shared by sequential operators) legitimately keep dirty trees;
    # the overseer flips this to true to disable only the dirty-tree and
    # unpushed-branch occupancy probes, never the active-run rule.
    occupancy_ignore_dirty = queue.get("occupancy_ignore_dirty", False)
    if not isinstance(occupancy_ignore_dirty, bool):
        raise ProjectConfigError("[queue].occupancy_ignore_dirty must be a boolean")

    # ``backend`` selects the storage engine. The file store is the default and
    # stays hermetic; only ``postgres`` reaches PgQueueStore.
    backend = str(queue.get("backend", "file")).strip().lower()
    if backend not in {"file", "postgres"}:
        raise ProjectConfigError(f"unknown [queue.backend]: {backend!r}")
    normalized_backend = backend

    normalized_trios: dict[str, dict[str, Any]] = {}
    for name, spec in trios.items():
        if not isinstance(spec, dict):
            raise ProjectConfigError(f"[queue.trios.{name}] must be a TOML table")
        unknown_trio_keys = set(spec) - {"agent", "model", "mcp_profile"} - _TRIO_ROLE_KEYS
        if unknown_trio_keys:
            raise ProjectConfigError(
                f"unknown [queue.trios.{name}] key(s): {_names(unknown_trio_keys)}"
            )
        agent = str(spec.get("agent", "")).strip()
        if not agent:
            raise ProjectConfigError(f"[queue.trios.{name}].agent is required")
        normalized_trios[name] = {
            "agent": agent,
            "model": str(spec.get("model", "")).strip() or None,
            "mcp_profile": str(spec.get("mcp_profile", "")).strip() or None,
        }
        for role_key in sorted(_TRIO_ROLE_KEYS & set(spec)):
            role_value = str(spec.get(role_key, "")).strip()
            if role_value:
                normalized_trios[name][role_key] = role_value
    for required in _QUEUE_TRIOS:
        if required not in normalized_trios:
            normalized_trios[required] = {
                "agent": "claude_code" if required == "kimi" else "codex",
                "model": None,
                "mcp_profile": None,
            }

    capacity = queue.get("capacity", {})
    if not isinstance(capacity, dict):
        raise ProjectConfigError("[queue.capacity] must be a TOML table")
    unknown_capacity = set(capacity) - _QUEUE_CAPACITY_KEYS
    if unknown_capacity:
        raise ProjectConfigError(
            f"unknown [queue.capacity] key(s): {_names(unknown_capacity)}"
        )
    normalized_capacity: dict[str, Any] = {
        "kimi_max": 3,
        "qwen_max": 1,
        "glm_max": 1,
        "zai_max": 5,
        "zaiq_max": 1,
        "minimax_max": 2,
        "min_healthy_keys": 2,
        "key_health_url": "",
        "poll_seconds": 15,
        "max_retries": 2,
        "quota_backoff_minutes": [30.0, 90.0],
    }
    if isinstance(capacity.get("kimi_max"), int):
        normalized_capacity["kimi_max"] = max(0, capacity["kimi_max"])
    if isinstance(capacity.get("qwen_max"), int):
        normalized_capacity["qwen_max"] = max(0, capacity["qwen_max"])
    if isinstance(capacity.get("glm_max"), int):
        normalized_capacity["glm_max"] = max(0, capacity["glm_max"])
    if isinstance(capacity.get("zai_max"), int):
        normalized_capacity["zai_max"] = max(0, capacity["zai_max"])
    if isinstance(capacity.get("zaiq_max"), int):
        normalized_capacity["zaiq_max"] = max(0, capacity["zaiq_max"])
    if isinstance(capacity.get("minimax_max"), int):
        normalized_capacity["minimax_max"] = max(0, capacity["minimax_max"])
    if isinstance(capacity.get("min_healthy_keys"), int):
        normalized_capacity["min_healthy_keys"] = max(0, capacity["min_healthy_keys"])
    if isinstance(capacity.get("key_health_url"), str):
        normalized_capacity["key_health_url"] = capacity["key_health_url"].strip()
    if isinstance(capacity.get("poll_seconds"), (int, float)):
        normalized_capacity["poll_seconds"] = max(1.0, float(capacity["poll_seconds"]))
    if isinstance(capacity.get("max_retries"), int):
        if capacity["max_retries"] < 0:
            raise ProjectConfigError("[queue.capacity].max_retries must be non-negative")
        normalized_capacity["max_retries"] = capacity["max_retries"]
    else:
        # If present but not int, raise error
        if "max_retries" in capacity:
            raise ProjectConfigError("[queue.capacity].max_retries must be an integer")
    if "quota_fallbacks" in capacity:
        routes = capacity["quota_fallbacks"]
        if not isinstance(routes, dict) or any(
            not isinstance(dst, str) or not dst.strip() or not src.strip() or src == dst
            for src, dst in routes.items()
        ):
            raise ProjectConfigError("[queue.capacity].quota_fallbacks must map distinct trio names")
        normalized_capacity["quota_fallbacks"] = dict(routes)
    if "quota_backoff_minutes" in capacity:
        raw_backoff = capacity["quota_backoff_minutes"]
        backoff_ok = (
            isinstance(raw_backoff, list)
            and bool(raw_backoff)
            and all(
                isinstance(item, (int, float)) and not isinstance(item, bool) and item >= 0
                for item in raw_backoff
            )
        )
        if not backoff_ok:
            raise ProjectConfigError(
                "[queue.capacity].quota_backoff_minutes must be a non-empty list of "
                "non-negative numbers (minutes)"
            )
        normalized_capacity["quota_backoff_minutes"] = [float(item) for item in raw_backoff]
    database_url = queue.get("database_url", "")
    if not isinstance(database_url, str):
        raise ProjectConfigError("[queue].database_url must be a string")
    # Per-task wall-clock limit default (task fc-H2): applies to entries that
    # carry no time_limit_minutes of their own. Unset = no limit.
    default_time_limit = queue.get("default_time_limit_minutes")
    if default_time_limit is not None and (
        isinstance(default_time_limit, bool)
        or not isinstance(default_time_limit, int)
        or not 1 <= default_time_limit <= 1440
    ):
        raise ProjectConfigError(
            "[queue].default_time_limit_minutes must be an integer between 1 and 1440"
        )
    # NODE-level active-run ceiling (the value the fleet registry advertises as
    # ``maxConcurrentRuns``).  Distinct from every per-trio ``<trio>_max``: the
    # per-trio caps bound one lane each and their sum can exceed this.  Unset
    # keeps the deployment on the default; a configured value must be a
    # positive integer (0 would freeze the node's queue entirely, so a
    # deliberate pause belongs in the drain flag, not here).
    node_max_runs = queue.get("node_max_runs", DEFAULT_NODE_MAX_RUNS)
    if isinstance(node_max_runs, bool) or not isinstance(node_max_runs, int) or node_max_runs < 1:
        raise ProjectConfigError("[queue].node_max_runs must be a positive integer")
    # Paxton's standing rule (2026-10-12): the kimi (synthetic) and glm
    # (cloud) trios and the auditor model are never modified at runtime.
    # A protected trio refuses writes from PUT /api/queue/trios and the
    # set_trio_model MCP tool with HTTP 409 unless ``force: true`` arrives
    # from a verified SSO admin (then the write proceeds and records the
    # admin identity). Capacity edits stay allowed: caps are operational.
    # Default = ["kimi", "glm", "qwen"]; an empty list disables the rule.
    protected_raw = queue.get("protected_trios", list(DEFAULT_PROTECTED_TRIOS))
    if not isinstance(protected_raw, list) or not all(
        isinstance(item, str) and item.strip() for item in protected_raw
    ):
        raise ProjectConfigError(
            "[queue].protected_trios must be an array of non-empty trio names"
        )
    protected_trios = tuple(dict.fromkeys(item.strip() for item in protected_raw))
    return {
        "trios": normalized_trios,
        "capacity": normalized_capacity,
        "backend": normalized_backend,
        "node_max_runs": node_max_runs,
        "observe": observe,
        "occupancy_ignore_dirty": occupancy_ignore_dirty,
        "database_url": database_url.strip(),
        "default_time_limit_minutes": default_time_limit,
        "protected_trios": protected_trios,
    }


def _flatten_run_table(run: dict[str, Any]) -> dict[str, Any]:
    unknown = set(run) - _RUN_KEYS
    if unknown:
        raise ProjectConfigError(f"unknown [run] key(s): {_names(unknown)}")

    defaults: dict[str, Any] = {}
    for key in _STRING_KEYS:
        if key in run:
            defaults[key] = _string(run[key], f"run.{key}")

    if "agent" in run:
        defaults["agent"] = _choice(run["agent"], "run.agent", _AGENT_CHOICES)
    if "reasoning_effort" in run:
        defaults["reasoning_effort"] = _reasoning_effort(
            run["reasoning_effort"], "run.reasoning_effort"
        )
    if "env" in run:
        defaults["env"] = _choice(run["env"], "run.env", {"local"})
    if "prompt_language" in run:
        defaults["prompt_language"] = _choice(
            run["prompt_language"], "run.prompt_language", {"en", "zh"}
        )
    if "max_rounds" in run:
        defaults["max_rounds"] = _positive_int(run["max_rounds"], "run.max_rounds")
    if "dashboard" in run:
        defaults["dashboard"] = _boolean(run["dashboard"], "run.dashboard")
    if "dashboard_port" in run:
        defaults["dashboard_port"] = _port(run["dashboard_port"], "run.dashboard_port")
    if "mcp_add_dirs" in run:
        value = run["mcp_add_dirs"]
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            raise ProjectConfigError("run.mcp_add_dirs must be an array of non-empty strings")
        defaults["mcp_add_dir"] = list(value)
    if "guard_exclude_paths" in run:
        value = run["guard_exclude_paths"]
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            raise ProjectConfigError("run.guard_exclude_paths must be an array of non-empty strings")
        defaults["guard_exclude_path"] = list(value)
    if "mcp_profile" in run:
        defaults["mcp_profile"] = _string(run["mcp_profile"], "run.mcp_profile")
    if "allow_auditor_write_mcp" in run:
        defaults["allow_auditor_write_mcp"] = _boolean(
            run["allow_auditor_write_mcp"], "run.allow_auditor_write_mcp"
        )
    if "experience" in run:
        defaults["experience"] = _boolean(run["experience"], "run.experience")
    if "worker_memory_max" in run:
        defaults["worker_memory_max"] = _worker_memory_max(run["worker_memory_max"])

    roles = run.get("roles", {})
    if not isinstance(roles, dict):
        raise ProjectConfigError("[run.roles] must be a TOML table")
    unknown_roles = set(roles) - _ROLE_NAMES
    if unknown_roles:
        raise ProjectConfigError(f"unknown role(s): {_names(unknown_roles)}")
    for role, values in roles.items():
        if not isinstance(values, dict):
            raise ProjectConfigError(f"[run.roles.{role}] must be a TOML table")
        unknown_role_keys = set(values) - {"agent", "model", "reasoning_effort", "mcp_profile"}
        if unknown_role_keys:
            raise ProjectConfigError(
                f"unknown [run.roles.{role}] key(s): {_names(unknown_role_keys)}"
            )
        if "agent" in values:
            defaults[f"{role}_agent"] = _choice(
                values["agent"], f"run.roles.{role}.agent", _AGENT_CHOICES
            )
        if "model" in values:
            defaults[f"{role}_model"] = _string(
                values["model"], f"run.roles.{role}.model"
            )
        if "reasoning_effort" in values:
            defaults[f"{role}_reasoning_effort"] = _reasoning_effort(
                values["reasoning_effort"], f"run.roles.{role}.reasoning_effort"
            )
        if "mcp_profile" in values:
            defaults[f"{role}_mcp_profile"] = _string(
                values["mcp_profile"], f"run.roles.{role}.mcp_profile"
            )

    timeouts = run.get("timeouts", {})
    if not isinstance(timeouts, dict):
        raise ProjectConfigError("[run.timeouts] must be a TOML table")
    unknown_timeouts = set(timeouts) - _TIMEOUT_NAMES
    if unknown_timeouts:
        raise ProjectConfigError(f"unknown timeout role(s): {_names(unknown_timeouts)}")
    for role, value in timeouts.items():
        defaults[f"{role}_timeout"] = _positive_int(value, f"run.timeouts.{role}")

    # T-B: rule-based tool-output trimming. The four keys live under
    # ``[run.context]`` (a sub-table so the off switch sits next to its
    # bounds). Defaults match the task description (N=4, M=3, 500 chars,
    # enabled=true) and are the values ``TrimmingConfig`` itself uses when
    # callers build it without a payload, so omitting the table is
    # equivalent to leaving the keys unset.
    context = run.get("context", {})
    if not isinstance(context, dict):
        raise ProjectConfigError("[run.context] must be a TOML table")
    unknown_context = set(context) - _CONTEXT_KEYS
    if unknown_context:
        raise ProjectConfigError(f"unknown [run.context] key(s): {_names(unknown_context)}")
    if "tool_output_keep_last_n" in context:
        defaults["tool_output_keep_last_n"] = _non_negative_int(
            context["tool_output_keep_last_n"], "run.context.tool_output_keep_last_n"
        )
    if "tool_output_max_turns_old" in context:
        defaults["tool_output_max_turns_old"] = _non_negative_int(
            context["tool_output_max_turns_old"], "run.context.tool_output_max_turns_old"
        )
    if "tool_output_truncation_chars" in context:
        defaults["tool_output_truncation_chars"] = _positive_int(
            context["tool_output_truncation_chars"],
            "run.context.tool_output_truncation_chars",
        )
    if "tool_output_trimming_enabled" in context:
        defaults["tool_output_trimming_enabled"] = _boolean(
            context["tool_output_trimming_enabled"],
            "run.context.tool_output_trimming_enabled",
        )
    return defaults


def _string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProjectConfigError(f"{name} must be a non-empty string")
    return value


def _choice(value: Any, name: str, choices: set[str]) -> str:
    result = _string(value, name)
    if result not in choices:
        raise ProjectConfigError(f"{name} must be one of: {_names(choices)}")
    return result


def _reasoning_effort(value: Any, name: str) -> str:
    from .agent_registry import normalise_reasoning_effort

    try:
        return normalise_reasoning_effort(_string(value, name))
    except ValueError as exc:
        raise ProjectConfigError(f"{name}: {exc}") from exc


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ProjectConfigError(f"{name} must be an integer of at least 1")
    if name.endswith("max_rounds") and value > MAX_ROUNDS:
        raise ProjectConfigError(f"{name} must be at most {MAX_ROUNDS}")
    return value


def _non_negative_int(value: Any, name: str) -> int:
    """Like ``_positive_int`` but zero is allowed.

    Used by ``[run.context]`` where a zero ``keep_last_n`` is a legitimate
    "trim everything" choice and a zero ``max_turns_old`` is "always
    consider results old enough for the truncation path".
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ProjectConfigError(f"{name} must be a non-negative integer")
    return value


def _port(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 65535:
        raise ProjectConfigError(f"{name} must be an integer from 0 to 65535")
    return value


def _boolean(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ProjectConfigError(f"{name} must be true or false")
    return value


def _worker_memory_max(value: Any) -> str:
    from .worker_isolation import parse_memory_limit

    try:
        return parse_memory_limit(value)
    except ValueError as exc:
        raise ProjectConfigError(f"run.worker_memory_max: {exc}") from exc


def _names(values: set[str]) -> str:
    return ", ".join(sorted(values))
