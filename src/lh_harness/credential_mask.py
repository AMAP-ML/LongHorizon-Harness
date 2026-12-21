"""Write-time credential masking for everything a run persists or serves.

easybutt0n-415.  Every byte a run leaves behind -- round transcripts, tool
outputs, the final response, per-round artifacts, the event ledger, the
report, the fleet-admin telemetry -- passes through ONE function,
:func:`mask_credentials`, before it reaches disk or an API.  Masking happens
at write time on purpose: the snapshot API and the Web run view read these
same files back, so a value that never lands cannot be served, and no reader
has to remember to re-mask.

Two rules, applied in order:

(a) the exact value of every secret environment variable the harness holds,
    replaced by ``[REDACTED:<VAR_NAME>]``.  The variable NAMES come from the
    harness's existing list (:data:`lh_harness.experience.redact.SECRET_ENV_VAR_NAMES`,
    which includes ``GH_TOKEN``) plus every ``LH_HARNESS_MCP_GATEWAY_KEY_<ROLE>``
    variable actually present (the role list is open-ended); the values are
    read from ``os.environ`` and from the control-plane secrets
    :mod:`lh_harness.safe_subprocess` sealed into memory at service startup.
    Values shorter than
    :data:`MIN_SECRET_LENGTH` are never masked (a short value would be a
    common word and masking it would mangle every transcript).  The JSON-
    escaped spellings of a value (``\"``, ``\\``, control characters, and the
    ``\\uXXXX`` form ``ensure_ascii=True`` produces) are masked as well, so a
    serialized payload cannot carry a value past the rule.
(b) token-shaped strings, masked whether or not a variable holds them:
    ``gh[pousr]_[A-Za-z0-9]{20,}``, ``github_pat_[A-Za-z0-9_]{20,}``, and the
    ``<value>`` inside ``https://x-access-token:<value>@`` URLs (the URL
    skeleton is kept so the line still reads as a clone URL).  All three use
    the fixed marker ``[REDACTED:GH_TOKEN]``.

Both rules are idempotent: the marker matches neither rule, so masking a
masked text changes nothing.  The function never raises on ``str`` input and
never logs or returns the values it masks.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Iterable, Mapping

from .experience.redact import SECRET_ENV_VAR_NAMES, is_gateway_key_name

__all__ = [
    "GH_TOKEN_MARKER",
    "MIN_SECRET_LENGTH",
    "held_secret_names",
    "mask_credentials",
    "mask_credentials_bytes",
    "mask_credential_value",
    "mask_held_secret_values",
]

# Fixed marker for GH_TOKEN and every GitHub-token shape (rule b).
GH_TOKEN_MARKER = "[REDACTED:GH_TOKEN]"
# Values shorter than this are never masked by rule (a).
MIN_SECRET_LENGTH = 8

# Rule (b) shapes.  Look-behinds keep a longer identifier from being carved
# into a token-looking tail (``xghp_...`` is not a token).
_GH_TOKEN_RE = re.compile(r"(?<![\w])gh[pousr]_[A-Za-z0-9]{20,}")
_GITHUB_PAT_RE = re.compile(r"(?<![\w])github_pat_[A-Za-z0-9_]{20,}")
# https://x-access-token:<value>@host/... -- value runs to the next ``@`` and
# holds no whitespace, so the URL skeleton (scheme, user, host, path) survives.
# A ``${VAR}`` / ``$VAR`` shell reference is a PLACEHOLDER, not a value: a
# task text that says ``git push https://x-access-token:${GH_TOKEN}@...``
# names the credential the node holds, it does not carry one.  Masking it
# wrote ``[REDACTED:GH_TOKEN]`` into the reservation while the worker (rule
# (a) only, marker literal when it holds the variable) kept ``${GH_TOKEN}``,
# so a supervised worker never matched its own reservation and exited 2
# before any agent turn (easybutt0n-207).  The look-ahead exempts ONLY a
# value that is exactly one shell reference (``${VAR}`` or ``$VAR``) run up
# to the ``@``; any further characters make it a value again, masked as a
# unit.  The bare-token rules are unchanged.
_SHELL_REFERENCE = (r"\$\{[A-Za-z_][A-Za-z0-9_]*\}"
                   r"|\$(?:GH_TOKEN|GITHUB_TOKEN|GITHUB_PAT|GHP_TOKEN|TOKEN)")
_X_ACCESS_TOKEN_URL_RE = re.compile(
    r"(https://x-access-token:)(?!(?:%s)@)([^\s/@]{8,})(@)" % _SHELL_REFERENCE
)


def _sealed_secrets() -> Mapping[str, str]:
    """The sealed control-plane store (``caller_auth._CAPTURED_SECRETS``)."""
    from . import caller_auth

    return getattr(caller_auth, "_CAPTURED_SECRETS", {})


def held_secret_names() -> set[str]:
    """Every secret variable name the harness may hold a value for.

    The listed names (:data:`SECRET_ENV_VAR_NAMES`) plus every
    ``LH_HARNESS_MCP_GATEWAY_KEY_<ROLE>`` variable the environment or the
    sealed store actually holds: the role list is open-ended, so a custom
    internal role's key is a held secret even though no list names it.
    """
    names = set(SECRET_ENV_VAR_NAMES)
    for name in (*os.environ, *_sealed_secrets()):
        if is_gateway_key_name(name):
            names.add(name)
    return names


def _held_secret_values() -> list[tuple[str, str]]:
    """``(name, value)`` for every secret the harness currently holds.

    Values come from the environment and from the sealed control-plane store
    (``caller_auth._CAPTURED_SECRETS``, populated by
    :func:`lh_harness.safe_subprocess.seal_process_environment`).  Only names
    in :func:`held_secret_names` are consulted -- the listed names and any
    ``LH_HARNESS_MCP_GATEWAY_KEY_<ROLE>`` variable -- so an unlisted variable
    is never treated as a secret.  Short values are dropped here so rule (a)
    can never mask a common word.  Never log the result.
    """
    sealed = _sealed_secrets()
    held: dict[str, str] = {}
    for name in held_secret_names():
        value = os.environ.get(name) or sealed.get(name)
        if value and len(value) >= MIN_SECRET_LENGTH:
            held[name] = value
    # Longest value first: when one secret is a substring of another, the
    # longer one is replaced whole before the shorter one is looked for.
    return sorted(held.items(), key=lambda item: len(item[1]), reverse=True)


def _json_escaped_forms(secret: str) -> list[str]:
    """Every way ``json.dumps`` can spell ``secret`` inside a serialized payload.

    A write site that masks a mapping recursively (``mask_credential_value``)
    already covers its own fields, but a site that masks an already-serialized
    string -- or a raw trajectory line the provider serialized -- would see the
    escaped spelling, not the raw value.  ``ensure_ascii=False`` escapes only
    ``"`` and ``\\`` (plus control characters); ``ensure_ascii=True`` additionally
    spells every non-ASCII character as ``\\uXXXX``.  Returning both spellings
    means neither serialisation mode can carry a value past rule (a).
    """
    forms = {json.dumps(secret, ensure_ascii=False)[1:-1], json.dumps(secret)[1:-1]}
    return sorted((form for form in forms if form and form != secret), key=len, reverse=True)


def mask_credentials(text: str) -> str:
    """Mask credential values in ``text``.  Idempotent; never raises on ``str``.

    This is the single entry point every run write site calls before disk or
    API.  See the module docstring for the two rules.
    """
    value = str(text)
    if not value:
        return value
    # Rule (a): exact values of held secrets, longest first.  Each value is
    # replaced by its own named marker, so a reader can still tell WHICH
    # credential was in the line without learning it.  The JSON-escaped
    # spellings of a value are masked too, so a serialized payload cannot
    # carry it past this rule.
    for name, secret in _held_secret_values():
        for form in (secret, *_json_escaped_forms(secret)):
            if form in value:
                value = value.replace(form, f"[REDACTED:{name}]")
    # Rule (b): token shapes.  The URL rule runs first so the value inside an
    # x-access-token URL is replaced as a unit; the bare-token rules then
    # catch any remaining gh[pousr]_/github_pat_ shapes.  Lambda replacements
    # keep the marker out of re.sub's backslash processing.
    value = _X_ACCESS_TOKEN_URL_RE.sub(
        lambda match: f"{match.group(1)}{GH_TOKEN_MARKER}{match.group(3)}", value
    )
    value = _GH_TOKEN_RE.sub(lambda _match: GH_TOKEN_MARKER, value)
    value = _GITHUB_PAT_RE.sub(lambda _match: GH_TOKEN_MARKER, value)
    return value


def mask_credential_value(value: Any) -> Any:
    """Mask every string inside a mapping/list/tuple; scalars pass through.

    Internal helper for write sites that persist a structured record (round
    ledgers, event payloads, reports).  Routing through the same
    :func:`mask_credentials` keeps this module the one masking function.
    """
    if isinstance(value, str):
        return mask_credentials(value)
    if isinstance(value, Mapping):
        return {
            mask_credentials(key) if isinstance(key, str) else key: mask_credential_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        cleaned = [mask_credential_value(item) for item in value]
        return tuple(cleaned) if isinstance(value, tuple) else cleaned
    return value


# The marker rule (a) writes: ``[REDACTED:<VAR_NAME>]`` for a listed name.
_HELD_MARKER_RE = re.compile(r"\[REDACTED:([A-Z0-9_]+)\]")


def mask_held_secret_values(text: str, *, names: Iterable[str] | None = None) -> str:
    """Apply rule (a) ONLY: the exact values of held secrets, nothing by shape.

    easybutt0n-415.  :func:`mask_credentials` is for text about to be
    persisted or served, where both rules belong.  This narrower function is
    for COMPARING two texts of which at most one was persisted: the worker's
    reservation check (``cli._adopt_supervised_run_dir``) has the verbatim
    prompt on one side and the masked owner record on the other, and must
    decide whether they are the same prompt.

    Rule (b) must stay out of a comparison.  It masks by SHAPE, so two
    DIFFERENT token-shaped values collapse to the same marker and would read
    as equal: a worker carrying one token would match a reservation made with
    another.  Rule (a) masks only a value this process actually holds, which
    is precisely the part a record is not allowed to keep.

    ``names`` restricts rule (a) to those variable names (default: every
    listed name).  Never raises on ``str``; never logs the values.
    """
    value = str(text)
    if not value:
        return value
    wanted = None if names is None else {str(name) for name in names}
    for name, secret in _held_secret_values():
        if wanted is not None and name not in wanted:
            continue
        for form in (secret, *_json_escaped_forms(secret)):
            if form in value:
                value = value.replace(form, f"[REDACTED:{name}]")
    return value


def mask_credentials_bytes(payload: bytes) -> bytes:
    """Mask credential values in a byte stream line without altering other bytes.

    Internal helper for the live trajectory tee, which writes raw provider
    stdout one line at a time.  UTF-8 lines round-trip exactly (the marker is
    ASCII); a line with invalid UTF-8 is masked through a latin-1 view so every
    original byte outside a match is preserved.
    """
    if not payload:
        return payload
    try:
        return mask_credentials(payload.decode("utf-8")).encode("utf-8")
    except UnicodeDecodeError:
        return mask_credentials(payload.decode("latin-1")).encode("latin-1")
