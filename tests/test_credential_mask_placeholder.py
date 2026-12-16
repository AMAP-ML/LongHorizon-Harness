"""easybutt0n-207: a ``${VAR}`` / ``$VAR`` reference is a placeholder, not a value.

Rule (b)'s x-access-token URL shape masked the PLACEHOLDER in the push
instruction every enqueue spec carries::

    git push https://x-access-token:${GH_TOKEN}@github.com/org/repo.git

``${GH_TOKEN}`` is 11 characters with no whitespace, slash or ``@``, so the
reservation was written as ``x-access-token:[REDACTED:GH_TOKEN]@``.  The
worker side (``mask_held_secret_values``, rule (a) only) keeps the marker
LITERAL when the worker itself holds ``GH_TOKEN``, so a supervised worker on
such a node could never match its own reservation and exited 2 before any
agent turn (ct111 runs 20261216T115638Z_dda0a10d / _8b89afec / _309b76eb).

Every value here is SYNTHETIC and built at runtime by concatenation so no
full token-shaped literal appears in this file (the PR gate's gitleaks job is
blocking).  The tests set and clear only the variables they name, through
``monkeypatch``, and never print a value.
"""

from __future__ import annotations

import os

import pytest

from lh_harness import cli
from lh_harness.credential_mask import GH_TOKEN_MARKER, mask_credentials
from lh_harness.credential_mask import mask_held_secret_values
from lh_harness.supervisor.service import RunSupervisor

SYN = "ghp_" + "SYNTHETICplaceholder" + "0" * 20

PLACEHOLDER_URL = "https://x-access-token:${GH_TOKEN}@github.com/org/repo.git"
PUSH_LINE = f"git push {PLACEHOLDER_URL}"


@pytest.fixture
def clean_secret_env(monkeypatch):
    from lh_harness.experience.redact import SECRET_ENV_VAR_NAMES
    from lh_harness import caller_auth

    for name in SECRET_ENV_VAR_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(caller_auth, "_CAPTURED_SECRETS", {})

    def set(name: str, value: str) -> None:
        monkeypatch.setenv(name, value)

    return set


# --- rule (b): a shell reference is a placeholder, never a value -------------


@pytest.mark.parametrize(
    "url",
    [
        "https://x-access-token:${GH_TOKEN}@github.com/org/repo.git",
        "https://x-access-token:$GH_TOKEN@github.com/org/repo.git",
        "https://x-access-token:${GITHUB_TOKEN}@github.com/org/repo.git",
        "https://x-access-token:$TOKEN@github.com/org/repo.git",
    ],
)
def test_x_access_token_url_placeholder_is_untouched(clean_secret_env, url) -> None:
    # Nothing held: the shape rule alone must leave a shell reference alone.
    out = mask_credentials(f"git push {url} upstream")
    assert GH_TOKEN_MARKER not in out
    assert out == f"git push {url} upstream"


def test_x_access_token_url_placeholder_survives_a_held_variable(clean_secret_env) -> None:
    # The ct111 shape: the service holds GH_TOKEN (rule (a) fires on the VALUE)
    # while the task text carries the placeholder.  Supervisor and worker must
    # then see the same text, which is what the adoption comparator requires.
    clean_secret_env("GH_TOKEN", SYN)
    sup = mask_credentials(PUSH_LINE)
    wrk = mask_held_secret_values(PUSH_LINE)
    assert SYN not in sup and SYN not in wrk
    assert GH_TOKEN_MARKER not in sup
    assert sup == wrk == PUSH_LINE


def test_x_access_token_url_real_value_still_masked_after_placeholder(clean_secret_env) -> None:
    # A REAL value following a shell reference is still a value: the look-ahead
    # exempts only a value that is exactly one reference.  Which rule consumes
    # it depends on whether the value is held (rule (a) runs first and the
    # URL rule then masks the whole remainder as a unit) or not held (the URL
    # rule masks the real part on its own).  Assert the invariant, not the
    # spelling: the value never survives, the marker is present, the skeleton does.
    url = f"https://x-access-token:${{GH_TOKEN}}{SYN}@github.com/org/repo.git"
    for held in (None, SYN):
        if held is None:
            clean_secret_env("GH_TOKEN", "unrelated-short")  # below MIN_SECRET_LENGTH
        else:
            clean_secret_env("GH_TOKEN", held)
        out = mask_credentials(url)
        assert SYN not in out
        assert GH_TOKEN_MARKER in out
        assert out.startswith("https://x-access-token:") and out.endswith("@github.com/org/repo.git")
    # Nothing glued in front of a reference is sheltered either: the whole
    # value is one unit.
    front = f"https://x-access-token:{SYN}${{GH_TOKEN}}@github.com/org/repo.git"
    clean_secret_env("GH_TOKEN", "unrelated-short")
    out = mask_credentials(front)
    assert SYN not in out
    assert out == f"https://x-access-token:{GH_TOKEN_MARKER}@github.com/org/repo.git"


def test_x_access_token_url_real_value_still_masked(clean_secret_env) -> None:
    # The original guarantee is unchanged: a real token in that URL is masked
    # as a unit, with and without the variable held.
    url = f"https://x-access-token:{SYN}@github.com/org/repo.git"
    for held in (None, SYN):
        if held is None:
            clean_secret_env("GH_TOKEN", "unrelated-short")  # below MIN_SECRET_LENGTH
        else:
            clean_secret_env("GH_TOKEN", held)
        out = mask_credentials(url)
        assert SYN not in out
        assert out == f"https://x-access-token:{GH_TOKEN_MARKER}@github.com/org/repo.git"


def test_x_access_token_bare_literal_value_still_masked(clean_secret_env) -> None:
    # Existing behaviour pinned: a non-variable literal value (no ``$``) is
    # masked by the shape rule alone.
    url = "https://x-access-token:placeholder-value-0001@github.com/a/b"
    out = mask_credentials(url)
    assert "placeholder-value-0001" not in out
    assert out == f"https://x-access-token:{GH_TOKEN_MARKER}@github.com/a/b"


def test_bare_token_shapes_next_to_placeholder_still_masked(clean_secret_env) -> None:
    # The narrowed URL rule must not shelter a bare token elsewhere in the line.
    line = f"push {PUSH_LINE} or use {SYN} directly"
    out = mask_credentials(line)
    assert SYN not in out
    assert GH_TOKEN_MARKER in out


# --- the free-position refusal in cli reuses the same shape -------------------


def test_free_position_accepts_a_shell_reference(clean_secret_env) -> None:
    clean_secret_env("GH_TOKEN", SYN)
    # A single-line span that is only a placeholder URL holds no credential.
    assert cli._span_is_innocuous(PLACEHOLDER_URL) is True


def test_free_position_still_refuses_real_value_after_placeholder(clean_secret_env) -> None:
    # Defends the narrowed rule: ``${GH_TOKEN}`` must not become a prefix that
    # lets a REAL credential through the free-position check.  The bare-token
    # rule catches it whatever the URL rule does.
    clean_secret_env("GH_TOKEN", SYN)
    crafted = f"https://x-access-token:${{GH_TOKEN}}{SYN}@github.com/org/repo.git"
    assert cli._span_is_innocuous(crafted) is False
    # A long non-token literal after the reference is refused by the URL rule.
    plain = "https://x-access-token:${GH_TOKEN}" + "literal-credential-value-0001" + "@github.com/o/r"
    assert cli._span_is_innocuous(plain) is False


# --- F1 fence (op2 review ovf-review-lhh273-20261216): a bare reference is
# a closed name set, so nothing can glue onto it ---------------------------------


@pytest.mark.parametrize("ref", ["$GH_TOKEN", "$GITHUB_TOKEN", "$TOKEN"])
@pytest.mark.parametrize("shape", ["ghp", "hex"])
def test_bare_reference_glued_to_a_real_value_is_masked(clean_secret_env, ref, shape) -> None:
    # Before the closed name set the bare branch had no terminator, so
    # ``$TOKEN<value>`` read as ONE reference and a real value leaked unmasked.
    value = SYN if shape == "ghp" else ("f" * 32)
    url = f"https://x-access-token:{ref}{value}@github.com/org/repo.git"
    out = mask_credentials(f"git push {url} upstream")
    assert value not in out, "a real value glued after a bare reference leaked"
    assert GH_TOKEN_MARKER in out or "[REDACTED" in out


def test_bare_reference_glued_to_a_real_value_is_refused_at_free_position(clean_secret_env) -> None:
    crafted = "https://x-access-token:$TOKEN" + SYN + "@github.com/org/repo.git"
    assert cli._span_is_innocuous(crafted) is False


def test_bare_reference_glued_to_a_real_value_is_refused_when_held(clean_secret_env) -> None:
    # held by the worker: rule (a) masks the whole unit and adoption must refuse
    clean_secret_env("GH_TOKEN", SYN)
    crafted = "https://x-access-token:$TOKEN" + SYN + "@github.com/org/repo.git"
    assert SYN not in mask_credentials(crafted)


# --- end to end: the worker adopts its own reservation -----------------------


def _create_reserved_run(tmp_path, task: str) -> tuple[RunSupervisor, str, dict]:
    root = tmp_path / "runs"
    supervisor = RunSupervisor(root, workspace_root=tmp_path / "workspace")
    created = supervisor.create_run(task=task)
    run_id = created["id"]
    bus = supervisor._bus(run_id)
    bus.write_owner({**bus.read_owner(), "pid": os.getpid(), "pgid": os.getpid()})
    return supervisor, run_id, created


def test_placeholder_push_line_is_adopted_when_worker_holds_gh_token(tmp_path, monkeypatch) -> None:
    # The ct111 fault, red at e725db4: reservation masked by SHAPE, worker
    # literal -> "supervised run task does not match its reservation" -> exit 2.
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "LH_HARNESS_WEB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GH_TOKEN", SYN)
    task = f"Open one PR against main. Push with: {PUSH_LINE}. Do not merge."
    _supervisor, run_id, created = _create_reserved_run(tmp_path, task)

    record = _supervisor._bus(run_id).read_owner()["task"]
    assert SYN not in record
    assert cli._reservation_task_matches(record, task) is True
    adopted, _ = cli._adopt_supervised_run_dir(
        tmp_path / "runs",
        run_id,
        task=task,
        agent=created["owner"]["agent"],
        model=None,
        workspace=created["owner"]["workspace"],
        max_rounds=created["owner"]["max_rounds"],
    )
    assert adopted == run_id
