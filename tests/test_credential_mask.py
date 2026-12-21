"""easybutt0n-415: unit tests for the one write-time masking function.

Every value here is SYNTHETIC and built at runtime by concatenation so no
full token-shaped literal appears in this file (the PR gate's gitleaks job is
blocking).  The tests set and clear only the variables they name, through
``monkeypatch``, and never print a value.
"""

from __future__ import annotations

import pytest

from lh_harness.credential_mask import (
    GH_TOKEN_MARKER,
    MIN_SECRET_LENGTH,
    mask_credentials,
    mask_credentials_bytes,
    mask_credential_value,
)

# Synthetic stand-ins.  "ghp_" + 36 chars is the classic shape; the test
# asserts on these exact strings only.
SYN_GH = "ghp_" + "SYNTHETICunit" + "0" * 24
SYN_PAT = "github_pat_" + "S" + "y" * 29
SYN_OTHER = "unit-test-other-secret-value-0123456789"


@pytest.fixture
def clean_secret_env(monkeypatch):
    """Remove every listed secret variable, then yield a setter.

    Rule (a) consults the harness's whole secret-env list, so a developer
    machine's real ``ANTHROPIC_API_KEY`` would otherwise be masked in the
    "untouched" assertions below.  Clearing them keeps the unit under test
    exactly the variables each test sets.
    """
    from lh_harness.experience.redact import SECRET_ENV_VAR_NAMES
    from lh_harness import caller_auth

    for name in SECRET_ENV_VAR_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(caller_auth, "_CAPTURED_SECRETS", {})

    def set(name: str, value: str) -> None:
        monkeypatch.setenv(name, value)

    return set


# --- rule (a): exact values of held secret env vars -------------------------


def test_env_value_is_masked_with_its_own_name(clean_secret_env) -> None:
    clean_secret_env("GH_TOKEN", SYN_GH)
    out = mask_credentials(f"token={SYN_GH} done")
    assert SYN_GH not in out
    assert out == "token=[REDACTED:GH_TOKEN] done"


def test_short_env_value_is_never_masked(clean_secret_env) -> None:
    # 7 chars is below MIN_SECRET_LENGTH even though it is a listed variable.
    clean_secret_env("GH_TOKEN", "hunter2")
    assert "hunter2" in mask_credentials("password hunter2 is common")
    assert MIN_SECRET_LENGTH == 8


def test_short_env_value_in_url_form_is_untouched(clean_secret_env) -> None:
    # Rule (b)'s URL shape also requires >= 8 chars, so a short value survives.
    clean_secret_env("GH_TOKEN", "abcdefgh")  # exactly 8 -> masked
    url = "https://x-access-token:abcdefgh@github.com/x/y"
    assert mask_credentials(url) == f"https://x-access-token:[REDACTED:GH_TOKEN]@github.com/x/y"
    clean_secret_env("GH_TOKEN", "abcdefg")  # 7 -> untouched
    short = "https://x-access-token:abcdefg@github.com/x/y"
    assert mask_credentials(short) == short


def test_short_value_does_not_mangle_common_words(clean_secret_env) -> None:
    clean_secret_env("GITHUB_TOKEN", "token")
    text = "the token checker accepted the token"
    assert mask_credentials(text) == text


def test_overlapping_env_values_longest_first(clean_secret_env) -> None:
    # SYN_OTHER is a strict substring of LONG; both must be fully replaced,
    # and the longer one must win so no fragment of LONG is left behind.
    long = SYN_OTHER + "-extended-tail-9876"
    clean_secret_env("GITHUB_TOKEN", long)
    clean_secret_env("OPENAI_API_KEY", SYN_OTHER)
    out = mask_credentials(f"a={long} b={SYN_OTHER}")
    assert SYN_OTHER not in out
    assert long not in out
    assert out == "a=[REDACTED:GITHUB_TOKEN] b=[REDACTED:OPENAI_API_KEY]"


def test_value_only_masked_when_listed(clean_secret_env) -> None:
    # An unlisted variable holding a long value is not a secret to rule (a).
    clean_secret_env("PATH", "/usr/local/bin:/usr/bin")
    text = "export PATH=/usr/local/bin:/usr/bin"
    assert mask_credentials(text) == text


def test_sealed_control_plane_secret_is_masked(clean_secret_env, monkeypatch) -> None:
    # seal_process_environment moves secrets out of os.environ into
    # caller_auth._CAPTURED_SECRETS; the harness still "holds" them.
    from lh_harness import caller_auth

    captured = {"LH_HARNESS_WEB_TOKEN": "sealed-web-token-value-0000"}
    monkeypatch.setattr(caller_auth, "_CAPTURED_SECRETS", captured)
    out = mask_credentials("Authorization: Bearer sealed-web-token-value-0000")
    assert "sealed-web-token-value-0000" not in out
    assert out == "Authorization: Bearer [REDACTED:LH_HARNESS_WEB_TOKEN]"


# --- LH_HARNESS_MCP_GATEWAY_KEY_<ROLE>: every role name, listed or not ---------

CUSTOM_ROLE_KEY = "LH_HARNESS_MCP_GATEWAY_KEY_SECURITY_AUDITOR"
CUSTOM_ROLE_VALUE = "custom-role-gateway-key-placeholder-value"


def test_custom_role_gateway_key_value_is_masked(clean_secret_env) -> None:
    # The role list is open-ended; a variable the known-names list has never
    # heard of is still a held secret when the harness holds its value.
    from lh_harness.experience.redact import SECRET_ENV_VAR_NAMES

    assert CUSTOM_ROLE_KEY not in SECRET_ENV_VAR_NAMES
    clean_secret_env(CUSTOM_ROLE_KEY, CUSTOM_ROLE_VALUE)
    out = mask_credentials(f"child printed {CUSTOM_ROLE_VALUE} in its trajectory")
    assert CUSTOM_ROLE_VALUE not in out
    assert out == f"child printed [REDACTED:{CUSTOM_ROLE_KEY}] in its trajectory"


def test_custom_role_gateway_key_sealed_value_is_masked(clean_secret_env, monkeypatch) -> None:
    # Sealed out of os.environ into the control-plane store: still held, still masked.
    from lh_harness import caller_auth

    monkeypatch.setattr(caller_auth, "_CAPTURED_SECRETS", {CUSTOM_ROLE_KEY: CUSTOM_ROLE_VALUE})
    out = mask_credentials(f"env {CUSTOM_ROLE_KEY}={CUSTOM_ROLE_VALUE}")
    assert CUSTOM_ROLE_VALUE not in out
    assert out == f"env {CUSTOM_ROLE_KEY}=[REDACTED:{CUSTOM_ROLE_KEY}]"


def test_gateway_key_name_discovery_keeps_the_word_boundary(clean_secret_env, monkeypatch) -> None:
    # Only a name that IS a gateway key variable is discovered; one that
    # merely contains the prefix mid-word stays an ordinary variable.
    from lh_harness import caller_auth
    from lh_harness.credential_mask import held_secret_names

    clean_secret_env("MY_LH_HARNESS_MCP_GATEWAY_KEY_SECURITY_AUDITOR", "mid-word-value-0123456789")
    monkeypatch.setattr(caller_auth, "_CAPTURED_SECRETS", {})
    assert "MY_LH_HARNESS_MCP_GATEWAY_KEY_SECURITY_AUDITOR" not in held_secret_names()
    assert "mid-word-value-0123456789" in mask_credentials("v=mid-word-value-0123456789")
    clean_secret_env(CUSTOM_ROLE_KEY, CUSTOM_ROLE_VALUE)
    assert CUSTOM_ROLE_KEY in held_secret_names()


# --- rule (b): token shapes, with or without an env var ---------------------


def test_gh_token_shape_masked_when_absent_from_env(clean_secret_env) -> None:
    out = mask_credentials(f"saw {SYN_GH} in a log line")
    assert SYN_GH not in out
    assert out == f"saw {GH_TOKEN_MARKER} in a log line"


def test_github_pat_shape_masked(clean_secret_env) -> None:
    out = mask_credentials(f"pat {SYN_PAT} end")
    assert SYN_PAT not in out
    assert out == f"pat {GH_TOKEN_MARKER} end"


def test_gh_token_prefix_variants(clean_secret_env) -> None:
    for prefix in ("ghp_", "gho_", "ghu_", "ghs_", "ghr_"):
        token = prefix + "Z" * 22
        assert token not in mask_credentials(f"x {token} y")


def test_short_gh_shaped_string_is_not_a_token(clean_secret_env) -> None:
    # Below the {20,} length bar the shape is not masked (could be a word).
    short = "ghp_" + "Z" * 10
    assert mask_credentials(f"x {short} y") == f"x {short} y"


def test_x_access_token_url_keeps_skeleton(clean_secret_env) -> None:
    url = f"git clone https://x-access-token:{SYN_GH}@github.com/org/repo.git upstream"
    out = mask_credentials(url)
    assert SYN_GH not in out
    assert out == (
        f"git clone https://x-access-token:{GH_TOKEN_MARKER}@github.com/org/repo.git upstream"
    )


def test_x_access_token_url_value_absent_from_env(clean_secret_env) -> None:
    # A URL credential that is neither in env nor gh-shaped is still masked
    # by the URL rule alone (value >= 8 chars).  The value is a synthetic
    # stand-in, not a credential.
    url = "https://x-access-token:placeholder-value-0001@github.com/a/b"
    out = mask_credentials(url)
    assert "placeholder-value-0001" not in out
    assert out == f"https://x-access-token:{GH_TOKEN_MARKER}@github.com/a/b"


def test_url_with_short_value_untouched(clean_secret_env) -> None:
    url = "https://x-access-token:abc@github.com/a/b"
    assert mask_credentials(url) == url


def test_token_embedded_in_json_is_masked(clean_secret_env) -> None:
    import json

    payload = json.dumps({"token": SYN_GH, "nested": {"pat": SYN_PAT, "n": 1}})
    out = mask_credentials(payload)
    assert SYN_GH not in out and SYN_PAT not in out
    parsed = json.loads(out)
    assert parsed["token"] == GH_TOKEN_MARKER
    assert parsed["nested"]["pat"] == GH_TOKEN_MARKER
    assert parsed["nested"]["n"] == 1


def test_multiline_text_is_fully_masked(clean_secret_env) -> None:
    clean_secret_env("GH_TOKEN", SYN_GH)
    text = "\n".join(
        (
            f"line one has {SYN_GH}",
            "line two has nothing",
            f"line three https://x-access-token:{SYN_GH}@github.com/x/y",
            f'line four {{"token": "{SYN_PAT}"}}',
        )
    )
    out = mask_credentials(text)
    assert SYN_GH not in out and SYN_PAT not in out
    assert out.splitlines()[1] == "line two has nothing"
    # lines one, three and four each carry exactly one marker
    assert out.count(GH_TOKEN_MARKER) == 3


def test_multiline_crlf_text_is_fully_masked(clean_secret_env) -> None:
    # Windows-style line endings: every line is masked and the CRLF pairs survive.
    clean_secret_env("GH_TOKEN", SYN_GH)
    lines = (
        f"first {SYN_GH}",
        "plain line",
        f'{{"pat": "{SYN_PAT}"}}',
        f"clone https://x-access-token:{SYN_GH}@github.com/a/b",
    )
    out = mask_credentials("\r\n".join(lines))
    assert SYN_GH not in out and SYN_PAT not in out
    assert out == "\r\n".join(
        (
            f"first {GH_TOKEN_MARKER}",
            "plain line",
            f'{{"pat": "{GH_TOKEN_MARKER}"}}',
            f"clone https://x-access-token:{GH_TOKEN_MARKER}@github.com/a/b",
        )
    )


def test_env_value_that_spans_lines_is_masked(clean_secret_env) -> None:
    # A multi-line value is still one exact value and must vanish whole.
    multi = "part-one-1234\npart-two-5678"
    clean_secret_env("GH_TOKEN", multi)
    out = mask_credentials(f"before {multi} after")
    assert "part-one-1234" not in out and "part-two-5678" not in out
    assert out == "before [REDACTED:GH_TOKEN] after"


# --- rule (a): serialized payloads cannot evade -------------------------------


def test_json_escaped_env_value_is_masked(clean_secret_env) -> None:
    # ensure_ascii=False escapes only " and \ -- both spellings must vanish.
    import json

    quoted = 'ab"cd\\efgh'
    clean_secret_env("GH_TOKEN", quoted)
    serialized = json.dumps({"token": quoted})
    assert quoted not in serialized  # the raw form is not what is on the wire
    out = mask_credentials(serialized)
    assert 'ab\\"cd' not in out
    assert 'cd\\\\efgh' not in out
    assert json.loads(out) == {"token": "[REDACTED:GH_TOKEN]"}


def test_non_ascii_env_value_is_masked_in_ascii_json(clean_secret_env) -> None:
    # ensure_ascii=True spells every non-ASCII char as \uXXXX; the value must
    # still be recognised in that spelling.
    import json

    value = "tökén-valüe-1234"
    clean_secret_env("GH_TOKEN", value)
    serialized = json.dumps({"v": value}, ensure_ascii=True)
    assert value not in serialized
    out = mask_credentials(serialized)
    assert "\\u00f6" not in out and "\\u00fc" not in out
    assert json.loads(out) == {"v": "[REDACTED:GH_TOKEN]"}
    # the raw spelling is masked in plain text and in non-ascii JSON as well
    assert mask_credentials(f"GH_TOKEN={value}") == "GH_TOKEN=[REDACTED:GH_TOKEN]"
    assert mask_credentials(json.dumps({"v": value}, ensure_ascii=False)) == '{"v": "[REDACTED:GH_TOKEN]"}'


def test_control_character_env_value_is_masked_in_json(clean_secret_env) -> None:
    # \n and \t inside a value are escaped as two-character sequences by JSON.
    import json

    value = "line1\nline2\tend"
    clean_secret_env("GH_TOKEN", value)
    out = mask_credentials(json.dumps({"v": value}))
    assert "line1\\nline2" not in out
    assert json.loads(out) == {"v": "[REDACTED:GH_TOKEN]"}


def test_masking_before_serialization_and_after_agree(clean_secret_env) -> None:
    # The two write-site styles -- mask the mapping, or mask the serialized
    # text -- must leave the same masked JSON.
    import json

    clean_secret_env("GH_TOKEN", 'ab"cd\\efgh')
    payload = {"cmd": ['export GH_TOKEN=ab"cd\\efgh'], "n": 2}
    before = json.dumps(mask_credential_value(payload), ensure_ascii=False)
    after = mask_credentials(json.dumps(payload, ensure_ascii=False))
    assert before == after
    assert 'ab\\"cd' not in after
    assert json.loads(before)["cmd"][0] == "export GH_TOKEN=[REDACTED:GH_TOKEN]"


# --- idempotence and structure ---------------------------------------------


def test_idempotent(clean_secret_env) -> None:
    clean_secret_env("GH_TOKEN", SYN_GH)
    text = f"{SYN_GH} {SYN_PAT} https://x-access-token:{SYN_GH}@github.com/x/y"
    once = mask_credentials(text)
    assert mask_credentials(once) == once
    assert mask_credentials(mask_credentials(once)) == once


def test_marker_is_not_itself_a_match(clean_secret_env) -> None:
    # The marker must never grow or be re-masked into something else.
    for marker in (GH_TOKEN_MARKER, "[REDACTED:GITHUB_TOKEN]", "[REDACTED:OPENAI_API_KEY]"):
        assert mask_credentials(marker) == marker


def test_empty_and_non_secret_passthrough(clean_secret_env) -> None:
    assert mask_credentials("") == ""
    plain = "plain text with no secrets, sha 0123456789abcdef0123456789abcdef0123456789"
    assert mask_credentials(plain) == plain


def test_mask_credential_value_recurses_structures(clean_secret_env) -> None:
    clean_secret_env("GH_TOKEN", SYN_GH)
    value = {
        "cmd": f"export GH_TOKEN={SYN_GH}",
        "items": [SYN_GH, 1, None, True, (f"url https://x-access-token:{SYN_GH}@github.com/x/y",)],
        "nested": {"k": {"deep": [SYN_GH]}},
    }
    out = mask_credential_value(value)
    assert SYN_GH not in str(out)
    assert out["items"][0] == GH_TOKEN_MARKER
    assert out["items"][1:4] == [1, None, True]
    assert isinstance(out["items"][4], tuple)
    assert out["nested"]["k"]["deep"] == [GH_TOKEN_MARKER]
    # the input is not mutated
    assert value["items"][0] == SYN_GH


def test_mask_credential_value_masks_string_keys(clean_secret_env) -> None:
    clean_secret_env("GH_TOKEN", SYN_GH)
    out = mask_credential_value({SYN_GH: "v"})
    assert list(out) == [GH_TOKEN_MARKER]


def test_mask_credentials_bytes_preserves_non_utf8(clean_secret_env) -> None:
    clean_secret_env("GH_TOKEN", SYN_GH)
    raw = b"x \xff\xfe tok " + SYN_GH.encode() + b"\n" + b"\xff\xfe plain\n"
    out = mask_credentials_bytes(raw)
    assert SYN_GH.encode() not in out
    assert out == b"x \xff\xfe tok " + GH_TOKEN_MARKER.encode() + b"\n" + b"\xff\xfe plain\n"
    assert mask_credentials_bytes(b"") == b""
    assert mask_credentials_bytes(b"hello\n") == b"hello\n"


def test_non_str_input_is_stringified_never_raised(clean_secret_env) -> None:
    # Write sites pass ``str``; if one passes something else the function must
    # not raise.  Scalars are stringified (str()), bytes use their repr, None
    # becomes the literal "None".  A value carried in any of them is masked.
    clean_secret_env("GH_TOKEN", SYN_GH)
    assert mask_credentials(None) == "None"
    assert mask_credentials(123) == "123"
    assert mask_credentials(1.5) == "1.5"
    assert mask_credentials(True) == "True"
    assert mask_credentials([]) == "[]"
    assert SYN_GH not in mask_credentials(f"{SYN_GH}")
    assert SYN_GH not in mask_credentials([SYN_GH, 1])
    assert mask_credentials(SYN_GH) == GH_TOKEN_MARKER
    # bytes: str(b) is a repr, so the token still appears as text and is masked
    assert SYN_GH not in mask_credentials(SYN_GH.encode())
    # structured helper: non-str scalars pass through unchanged, not stringified
    assert mask_credential_value(None) is None
    assert mask_credential_value(7) == 7
    assert mask_credential_value(2.5) == 2.5
    assert mask_credential_value(True) is True
    assert mask_credential_value(b"abc") == b"abc"
    assert mask_credential_value(set()) == set()


# --- write-site coverage: approval ledger ------------------------------------


def test_persist_approval_masks_gate_record(tmp_path, clean_secret_env, monkeypatch) -> None:
    # dashboard/state.py::DashboardState._persist_approval bypasses the
    # manager's _write_local; it must mask the gate record itself.
    from lh_harness.dashboard.state import DashboardState

    clean_secret_env("GH_TOKEN", SYN_GH)
    log_dir = tmp_path / "logs"
    state = DashboardState(log_dir, runs_root=tmp_path / "runs")
    role_dir = log_dir / "role_orchestration"
    role_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "approval_id": "abc123",
        "title": "Continue?",
        "message": f"Manager question:\n{SYN_GH}",
        "context": {
            "final_response": f"https://x-access-token:{SYN_GH}@github.com/x/y",
            "question": f"{SYN_PAT}",
            "task_state": "clean",
        },
        "user_input": SYN_GH,
        "reason": f"ok {SYN_GH}",
    }
    state._persist_approval(record)
    written = (role_dir / "approvals.jsonl").read_text(encoding="utf-8")
    assert SYN_GH not in written and SYN_PAT not in written
    assert written.count(GH_TOKEN_MARKER) == 5
    assert "task_state\": \"clean\"" in written
    # the in-memory record handed to the caller is not mutated
    assert record["user_input"] == SYN_GH

