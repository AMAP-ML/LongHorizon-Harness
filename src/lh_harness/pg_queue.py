"""Postgres-backed store for the fleet task queue.

``PgQueueStore`` mirrors the file-backed ``QueueStore`` surface one-to-one so
the two stores are interchangeable behind ``QueueStore``.  It is selected by
``queue_backend="postgres"`` plus a ``database_url`` in the project config; the
file store remains the default and stays hermetic -- Postgres is never a hard
dependency of the test suite.

The driver is imported lazily so this module (and therefore ``QueueStore``)
imports cleanly on hosts without ``psycopg``.  A missing driver is handled
exactly like a missing connection: every method raises ``OperationalError``.
"""

from __future__ import annotations

import copy
import json
import os
import socket
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING:
    # Import cycle: lh_harness.queue selects PgQueueStore lazily (see
    # _select_queue_store), so this module must not import from .queue at
    # module level. Runtime uses below import the shared names lazily instead.
    from .queue import QueueEntry

# Column names mirror QueueEntry.to_dict() field-for-field; see docs/queue.md.
_COLUMN_QUEUE_ID = "queue_id"
_COLUMN_NAME = "name"
_COLUMN_TASK = "task"
_COLUMN_WORKSPACE = "workspace"
_COLUMN_MAX_ROUNDS = "max_rounds"
_COLUMN_TRIO = "trio"
_COLUMN_PRIORITY = "priority"
_COLUMN_REQUESTED_BY = "requested_by"
_COLUMN_BRANCH = "branch"
_COLUMN_CONTINUE_BRANCH = "continue_branch"
_COLUMN_BASE_CHECK = "base_check"
_COLUMN_STATUS = "status"
_COLUMN_RUN_ID = "run_id"
_COLUMN_REASON = "reason"
_COLUMN_SKIP_REASONS = "skip_reasons"
_COLUMN_CREATED_AT = "created_at"
_COLUMN_UPDATED_AT = "updated_at"
_COLUMN_LAUNCHED_AT = "launched_at"
_COLUMN_LAST_CHECKED_AT = "last_checked_at"
_COLUMN_DEDUP_KEY = "dedup_key"
# Retry lineage and provider-quota backoff (migration 005): persisted like the
# file store persists them, so a requeued entry keeps its attempt count (the
# max_retries cap) and its not_before window across a re-read.
_COLUMN_RETRY_OF = "retry_of"
_COLUMN_ATTEMPT = "attempt"
_COLUMN_FAILURE_CAUSE = "failure_cause"
_COLUMN_NOT_BEFORE = "not_before"
_COLUMN_WAIT_REASON = "wait_reason"
# Per-task wall-clock limit (task fc-H2, migration 006).
_COLUMN_TIME_LIMIT_MINUTES = "time_limit_minutes"
# Per-task launch overrides (LHH-QUEUE-HOTRELOAD R6, persisted in R9): ``model``
# is one validated model id; ``roles`` is the create_fleet_run-shaped per-role
# pin set (a dict; the legacy string form of ``roles`` is the trio alias and
# lands in the ``trio`` column instead).  See _MIGRATION_TASK_OVERRIDES_SQL.
_COLUMN_MODEL = "model"
_COLUMN_ROLES = "roles"
# The go-to-market manager (GTM-MANAGER-G1-a, 2026-10-22): the overseer that
# owns the task -- ``overseer1`` or ``overseer1-op``.  Migration 007 adds the
# column; a row written before it (NULL) reads back as the default manager.
_COLUMN_GTM_MANAGER = "gtm_manager"
# Restart-recovery lineage (task easybutt0n-17, migration 009): the successor's
# ``interrupted_run`` (the run whose worker died with the service), the
# original's ``successor`` (the one entry created for it), and the
# ``needs_review`` flag (set when the interrupted run's effects could not be
# determined, so NO successor is created and a human looks at the entry).
# Same persistence story as the file store's JSON.
_COLUMN_INTERRUPTED_RUN = "interrupted_run"
_COLUMN_SUCCESSOR = "successor"
_COLUMN_NEEDS_REVIEW = "needs_review"
# The record-only work-origin block (task easybutt0n-17, migration 010): where
# the work came from -- a YouTrack ticket, a goal-board item, or an ops chore.
# Stored as JSONB so the file store's JSON and this column hold the SAME
# shape; a row written before the column reads back NULL, exactly how the
# file store loads an entry written before the field existed.
_COLUMN_WORK_ORIGIN = "work_origin"
# ``requester`` (task 300) still has no column; see ``create``.
_QUEUE_COLUMNS = (
    _COLUMN_QUEUE_ID,
    _COLUMN_NAME,
    _COLUMN_TASK,
    _COLUMN_WORKSPACE,
    _COLUMN_MAX_ROUNDS,
    _COLUMN_TRIO,
    _COLUMN_PRIORITY,
    _COLUMN_REQUESTED_BY,
    _COLUMN_BRANCH,
    _COLUMN_CONTINUE_BRANCH,
    _COLUMN_BASE_CHECK,
    _COLUMN_STATUS,
    _COLUMN_RUN_ID,
    _COLUMN_REASON,
    _COLUMN_SKIP_REASONS,
    _COLUMN_CREATED_AT,
    _COLUMN_UPDATED_AT,
    _COLUMN_LAUNCHED_AT,
    _COLUMN_LAST_CHECKED_AT,
    _COLUMN_DEDUP_KEY,
    _COLUMN_RETRY_OF,
    _COLUMN_ATTEMPT,
    _COLUMN_FAILURE_CAUSE,
    _COLUMN_NOT_BEFORE,
    _COLUMN_WAIT_REASON,
    _COLUMN_TIME_LIMIT_MINUTES,
    _COLUMN_MODEL,
    _COLUMN_ROLES,
    _COLUMN_GTM_MANAGER,
    _COLUMN_INTERRUPTED_RUN,
    _COLUMN_SUCCESSOR,
    _COLUMN_NEEDS_REVIEW,
    _COLUMN_WORK_ORIGIN,
)

# LHH-QUEUE-HOTRELOAD R9: the two per-task override columns, applied in-code
# (the round's one-source-file budget keeps the statements next to the column
# list rather than in a migrations/*.sql file).  Same ADD COLUMN IF NOT EXISTS
# pattern as migrations 005/006: a no-op once the columns exist, existing rows
# read back NULL, exactly how the file store loads an entry written before the
# fields existed (both are ``None`` on legacy entries).
_MIGRATION_TASK_OVERRIDES_SQL = """\
-- LHH-QUEUE-HOTRELOAD R9: per-task launch overrides (model/roles) on the
-- Postgres queue backend, mirroring the file store's persistence of
-- QueueEntry.model / QueueEntry.roles (queue.py R6).
ALTER TABLE harness.queue
    ADD COLUMN IF NOT EXISTS model VARCHAR(256),
    ADD COLUMN IF NOT EXISTS roles JSONB;
"""

# Task easybutt0n-17: the restart-recovery lineage columns, applied in-code
# (same pattern and same single committed unit as _MIGRATION_TASK_OVERRIDES_SQL).
# A no-op once the columns exist; a row written before them reads back NULL /
# false, exactly how the file store loads an entry written before the fields
# existed.
#
# Migration NUMBERING: the migrations/*.sql files are numbered 001..008 (008 is
# the queue migration tombstone, PR #173).  This in-code statement continues
# that sequence as 009 so the two do not claim the same number; it is applied
# in the same committed unit as the file migrations above, so a store connect
# can never leave a schema that accepts the old columns but not the new ones.
_MIGRATION_RESTART_RECOVERY_SQL = """\
-- easybutt0n-17 (migration 009): restart-recovery lineage on the Postgres
-- queue backend, mirroring the file store's persistence of
-- QueueEntry.interrupted_run / QueueEntry.successor / QueueEntry.needs_review
-- (queue.py).
ALTER TABLE harness.queue
    ADD COLUMN IF NOT EXISTS interrupted_run VARCHAR(128),
    ADD COLUMN IF NOT EXISTS successor VARCHAR(64),
    ADD COLUMN IF NOT EXISTS needs_review BOOLEAN NOT NULL DEFAULT FALSE;
"""

# easybutt0n-17 (migration 010): the record-only work-origin block on the
# Postgres queue backend, mirroring the file store's persistence of
# QueueEntry.work_origin (queue.py).  JSONB, so the column holds the SAME
# shape as the file store's JSON: {"kind": ..., "ticket": ..., "goal_ref": ...}.
# A no-op once the column exists; a row written before it reads back NULL,
# exactly how the file store loads an entry written before the field existed.
_MIGRATION_WORK_ORIGIN_SQL = """\
-- easybutt0n-17 (migration 010): the optional, record-only work-origin
-- block on the Postgres queue backend, mirroring the file store's
-- persistence of QueueEntry.work_origin (queue.py).
ALTER TABLE harness.queue
    ADD COLUMN IF NOT EXISTS work_origin JSONB;
"""

# Same bound the file store applies in ``QueueStore.requeue``.
_MAX_WAIT_REASON_CHARS = 64


def _entry_values(entry: QueueEntry) -> list[Any]:
    """One row's values in ``_QUEUE_COLUMNS`` order (the single source for
    INSERT and UPDATE, so a new column cannot be written by one and not the
    other)."""
    from .queue import DEFAULT_GTM_MANAGER, GTM_MANAGERS  # lazy: import cycle

    not_before = entry.not_before
    if isinstance(not_before, bool) or not isinstance(not_before, (int, float)):
        not_before = None
    wait_reason = entry.wait_reason
    if not_before is None or not wait_reason:
        wait_reason = None
    else:
        wait_reason = str(wait_reason)[:_MAX_WAIT_REASON_CHARS]
    attempt = entry.attempt
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        attempt = 1
    time_limit = getattr(entry, "time_limit_minutes", None)
    if isinstance(time_limit, bool) or not isinstance(time_limit, int) or time_limit < 1:
        time_limit = None
    # R9 per-task launch overrides.  ``model`` is stored as-validated at
    # enqueue/edit (persistence never re-validates against the live list, so
    # a queued task survives a changing gateway list); the shape guard only
    # keeps a hand-built entry from writing a non-string.  ``roles`` is the
    # dict pin set serialised like ``skip_reasons`` (``json.dumps`` into the
    # JSONB column), ``None`` when the entry carries no pins -- an empty dict
    # is kept verbatim so the file store's on-disk shape round-trips 1:1.
    model = getattr(entry, "model", None)
    if not isinstance(model, str) or not model.strip():
        model = None
    else:
        model = model.strip()
    roles = getattr(entry, "roles", None)
    roles_json = json.dumps(roles) if isinstance(roles, dict) else None
    # The go-to-market manager (GTM-MANAGER-G1-a).  Stored as validated at
    # enqueue (persistence never re-validates, so a queued task survives a
    # change of the known set); the shape guard only keeps a hand-built entry
    # from writing something that is not one of the two managers.  A missing
    # or unknown value falls back to the default manager, so the column is
    # never NULL for a row the store wrote.
    gtm_manager = getattr(entry, "gtm_manager", None)
    if not isinstance(gtm_manager, str) or gtm_manager.strip() not in GTM_MANAGERS:
        gtm_manager = DEFAULT_GTM_MANAGER
    else:
        gtm_manager = gtm_manager.strip()
    # The record-only work-origin block (task easybutt0n-17).  Serialised into
    # the JSONB column exactly like ``skip_reasons``/``roles``: the dict is
    # stored verbatim so the column holds the SAME shape as the file store's
    # JSON and a re-read round-trips it 1:1.  ``None`` when the entry carries
    # no block (a legacy row, or an entry enqueued without one); a non-dict
    # never reaches the column (the enqueue path validated it already, so
    # this only guards a hand-built entry).
    work_origin = getattr(entry, "work_origin", None)
    work_origin_json = json.dumps(work_origin) if isinstance(work_origin, dict) else None
    return [
        entry.queue_id,
        entry.name,
        entry.task,
        entry.workspace,
        entry.max_rounds,
        entry.trio,
        entry.priority,
        entry.requested_by,
        entry.branch,
        entry.continue_branch,
        entry.base_check,
        entry.status,
        entry.run_id,
        entry.reason,
        json.dumps(entry.skip_reasons),
        entry.created_at,
        entry.updated_at,
        entry.launched_at,
        entry.last_checked_at,
        entry.dedup_key,
        entry.retry_of,
        attempt,
        entry.failure_cause,
        float(not_before) if not_before is not None else None,
        wait_reason,
        time_limit,
        model,
        roles_json,
        gtm_manager,
        getattr(entry, "interrupted_run", None),
        getattr(entry, "successor", None),
        bool(getattr(entry, "needs_review", False)),
        work_origin_json,
    ]


class _Txn:
    """One unit of work on the store's connection, shaped like the calls the
    store makes (``execute`` / ``fetchone`` / ``fetchall`` / ``commit``).

    psycopg 3 closes a connection at the end of ``with connection:`` and a
    connection has no ``fetchall``, so the store's ``with self._txn() as txn``
    blocks could never run against a real server (every PG test skipped at
    ``counts()``).  This wrapper runs the block on a cursor, commits on a clean
    exit (which also ends a read's implicit transaction, so the connection is
    never left idle in transaction) and rolls back on an exception.
    """

    def __init__(self, conn: Any) -> None:
        self._conn = conn
        self._cur: Any = None

    def __enter__(self) -> "_Txn":
        self._cur = self._conn.cursor()
        return self

    def execute(self, sql: str, params: Any = None) -> "_Txn":
        self._cur.execute(sql, params)
        return self

    def fetchone(self) -> Any:
        return self._cur.fetchone()

    def fetchall(self) -> list[Any]:
        return self._cur.fetchall()

    def commit(self) -> None:
        self._conn.commit()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        try:
            if exc_type is None:
                self._conn.commit()
            else:
                self._conn.rollback()
        finally:
            try:
                self._cur.close()
            except Exception:
                pass
        return False


class OperationalError(RuntimeError):
    """Raised when the Postgres backend is unavailable or the query fails."""


def _pg_connect(database_url: str) -> Any:
    try:
        # Imported lazily so hosts without psycopg still import this module.
        from psycopg import connect
    except ImportError as exc:  # pragma: no cover - driver absent
        raise OperationalError(
            "psycopg is not installed; install it to use the Postgres queue store"
        ) from exc
    url = _resolve_connection_url(database_url)
    try:
        return connect(url)
    except Exception as exc:  # pragma: no cover - host/credential dependent
        raise OperationalError(f"cannot connect to Postgres: {exc}") from exc


def _resolve_connection_url(database_url: str) -> str:
    """Build the connection URL from the config URL and the env-supplied password.

    The URL (host, schema, database) comes from ``database_url`` in config; the
    password comes only from the ``LH_HARNESS_DB_PASSWORD`` environment variable --
    never baked into config, a migration, a fixture, a doc, or a commit.  If the URL
    already carries a password it wins, so this only supplies the credential when
    the URL is missing one.
    """
    password = os.environ.get("LH_HARNESS_DB_PASSWORD") or None
    if not password:
        return database_url
    if "password=" in database_url:
        return database_url
    parsed = urlsplit(database_url)
    if not parsed.username or not parsed.password:
        return f"{database_url}?password={password}"
    # URL already has a user/password; do not clobber it with the env password.
    return database_url


class PgQueueStore:
    """Postgres-backed store for queue entries.

    The public surface matches :class:`QueueStore` exactly:
    ``create`` / ``list`` / ``get`` / ``update`` / ``delete`` /
    ``set_priority`` / ``mark_launched`` / ``mark_done`` / ``mark_failed`` /
    ``record_skip`` / ``counts``.  ``_normalize_request`` and ``QueueEntry``
    validation live in ``queue.py`` so the two stores reject the same bad input.
    """

    def __init__(self, database_url: str) -> None:
        if not isinstance(database_url, str) or not database_url:
            raise ValueError("database_url is required")
        self.database_url = database_url
        self._conn = _pg_connect(database_url)
        self._migrate()

    def _txn(self) -> _Txn:
        return _Txn(self._conn)

    def _migrate(self) -> None:
        """Apply the queue migrations idempotently on first connect.

        Migrations live under the repository ``migrations/`` directory and are
        ordered by filename.  Each file is a schema statement batch that is a
        no-op if the objects already exist.  Runs inside a transaction so a
        partial file never leaves the schema half-applied.
        """
        try:
            with self._txn() as txn:
                for sql in self._read_migrations():
                    txn.execute(sql)
                # LHH-QUEUE-HOTRELOAD R9: the per-task override columns are
                # applied in-code (see _MIGRATION_TASK_OVERRIDES_SQL) inside
                # the same single committed unit as the file migrations, so a
                # store connect can never leave a schema that accepts the old
                # columns but not the new ones.
                txn.execute(_MIGRATION_TASK_OVERRIDES_SQL)
                # easybutt0n-17: the restart-recovery lineage columns, in the
                # same single committed unit as the migrations above.
                txn.execute(_MIGRATION_RESTART_RECOVERY_SQL)
                # easybutt0n-17: the record-only work-origin column, in the
                # same single committed unit as the migrations above.
                txn.execute(_MIGRATION_WORK_ORIGIN_SQL)
                txn.commit()
        except Exception as exc:
            raise OperationalError(f"migration failed: {exc}") from exc

    @staticmethod
    def _read_migrations() -> list[str]:
        """Return the ordered list of migration SQL strings for the queue schema.

        Migrations live under the repository ``migrations/`` directory (``harness``
        schema), not next to this module, so the search is anchored to the repo root
        and falls back to the in-package location for a fresh checkout.  Ordering is
        by filename so ``001_harness_queue`` runs before ``002_harness_queue_events``.
        """
        import importlib.util

        spec = importlib.util.find_spec("lh_harness.pg_queue")
        if spec is None or spec.origin is None:
            raise OperationalError("could not locate lh_harness.pg_queue for migrations")
        module_dir = os.path.dirname(spec.origin)
        repo_root = os.path.dirname(os.path.dirname(module_dir))
        candidates = (
            os.path.join(repo_root, "migrations"),
            os.path.join(module_dir, "..", "migrations"),
        )
        migrations_dir = next((dir for dir in candidates if os.path.isdir(dir)), None)
        if migrations_dir is None:
            raise OperationalError(
                "migrations directory not found under the repo root or next to lh_harness.pg_queue"
            )
        entries = sorted(
            name for name in os.listdir(migrations_dir) if name.endswith(".sql")
        )
        sqls: list[str] = []
        for name in entries:
            path = os.path.join(migrations_dir, name)
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    sqls.append(fh.read())
            except OSError as exc:
                raise OperationalError(f"could not read migration {name}: {exc}") from exc
        return sqls

    def _row_to_entry(self, row: tuple[Any, ...]) -> QueueEntry | None:
        """Build a QueueEntry from a fetched row, rejecting anything malformed."""
        from .queue import QueueEntry, _VALID_STATUS  # lazy: see TYPE_CHECKING note

        values = [self._cast(row[index], column) for index, column in enumerate(_QUEUE_COLUMNS)]
        try:
            entry = QueueEntry.from_dict(dict(zip(_QUEUE_COLUMNS, values)))
        except (TypeError, ValueError):
            return None
        if entry.status not in _VALID_STATUS:
            return None
        return entry

    # -- create ---------------------------------------------------------------

    def create(
        self,
        body: dict[str, Any],
        *,
        observed_addr: str | None = None,
        verified_caller: str | None = None,
        model_fetch: Any = None,
        settings_runtime: Any = None,
    ) -> QueueEntry:
        """Create a queue entry, de-duplicating by ``dedup_key`` when supplied.

        Idempotent-enqueue semantics mirror the file store exactly.

        Task 300: the requester block is validated (strict/legacy) and stamped
        exactly like the file store, and returned on the entry.  It is NOT yet
        persisted: ``harness.queue`` has no requester column, so a re-read loads
        ``requester=None``.  Adding the column is a schema migration tracked as
        follow-up work; the file store (CT110's backend) persists it fully.

        LHH-QUEUE-HOTRELOAD (R6 enqueues, R9 persistence): the per-task
        ``model``/``roles`` overrides go through the exact file-store
        preflight -- live-list validation for ``model`` and the
        all-or-nothing settings-audit requirement, both BEFORE the dedup
        lookup and the insert, so an unvalidated or unaudited override never
        persists and never resolves to an existing entry -- and one settings
        audit row lands after the insert.  ``model_fetch``/``settings_runtime``
        are the file-store create's own injectable seams (the MCP dispatcher
        passes both), so the two stores now take identical create calls; the
        override columns themselves (see _MIGRATION_TASK_OVERRIDES_SQL) make
        the overrides survive a re-read exactly as the file store's JSON does.
        """
        from .queue import (  # lazy: see TYPE_CHECKING note
            _AUDIT_STORE_UNAVAILABLE,
            _audit_enqueue_overrides,
            _enqueue_audit_store,
            _normalize_request,
            _service_unavailable,
            _stamp_requester,
            _validate_model_live,
        )

        params = _normalize_request(body)
        if params.get("requester") is not None:
            params["requester"] = _stamp_requester(
                params["requester"], observed_addr=observed_addr, verified_caller=verified_caller
            )
        # R6 preflight, copied 1:1 from the file store's create: live-list
        # membership for the model override, and a settings store able to
        # record the audit row -- both before the dedup lookup.
        model = params.get("model")
        roles = params.get("roles")
        if model is not None:
            _validate_model_live(model, model_fetch)
        audit_store = None
        if model is not None or roles is not None:
            audit_store, store_error = _enqueue_audit_store(settings_runtime)
            if audit_store is None:
                raise _service_unavailable(store_error or _AUDIT_STORE_UNAVAILABLE)
        dedup_key = params.get("dedup_key")
        now = time.time()
        queue_id = f"q-{uuid.uuid4().hex[:16]}"
        from .queue import QueueEntry  # lazy: see TYPE_CHECKING note

        entry = QueueEntry.from_dict(
            {
                "queue_id": queue_id,
                "created_at": now,
                "updated_at": now,
                "status": "pending",
                **params,
                "skip_reasons": [],
            }
        )
        values = _entry_values(entry)
        if dedup_key:
            existing = self._find_non_terminal_by_dedup(dedup_key)
            if existing is not None:
                return existing
        # Form-like intake (2026-10-11): refuse a second non-terminal entry
        # with the same normalized task name (see the file store's note).
        from .queue import DuplicateQueueEntryError, normalize_task_name  # lazy: TYPE_CHECKING note

        if entry.name and not dedup_key:
            wanted = normalize_task_name(entry.name)
            if wanted:
                with self._txn() as txn:
                    txn.execute(
                        "SELECT queue_id, name, status FROM harness.queue "
                        "WHERE status IN ('pending', 'launched', 'blocked') "
                        "ORDER BY created_at ASC"
                    )
                    rows = txn.fetchall()
                for row in rows:
                    if normalize_task_name(row[1]) == wanted:
                        from .queue import QueueEntry  # lazy: TYPE_CHECKING note

                        dup = QueueEntry.from_dict(
                            {"queue_id": row[0], "name": row[1], "status": row[2]}
                        )
                        raise DuplicateQueueEntryError(dup)
        try:
            with self._txn() as txn:
                txn.execute(
                    "INSERT INTO harness.queue (" + ", ".join(_QUEUE_COLUMNS) + ") VALUES (" + ", ".join(["%s"] * len(_QUEUE_COLUMNS)) + ")",
                    values,
                )
                txn.commit()
        except Exception as exc:
            raise OperationalError(f"could not create queue entry: {exc}") from exc
        if audit_store is not None:
            _audit_enqueue_overrides(
                audit_store,
                actor=verified_caller or entry.requested_by or "enqueue",
                queue_id=queue_id,
                model=model,
                roles=roles,
            )
        return entry

    def _find_non_terminal_by_dedup(self, dedup_key: str) -> QueueEntry | None:
        """Return the non-terminal entry currently holding ``dedup_key``, if any.

        A non-terminal entry is one whose dedup key stays "in use" -- pending,
        launched, or blocked (see ``_NON_TERMINAL_STATUS`` in queue.py).  The
        whole row is read, so the caller gets the same complete entry the file
        store returns (a partial ``QueueEntry`` cannot even be constructed).
        """
        from .queue import _NON_TERMINAL_STATUS  # lazy: see TYPE_CHECKING note

        try:
            with self._txn() as txn:
                txn.execute(
                    f"SELECT {_comma_select(_QUEUE_COLUMNS)} FROM harness.queue "
                    "WHERE dedup_key = %s AND status IN (%s, %s, %s) "
                    "ORDER BY created_at",
                    (dedup_key, "pending", "launched", "blocked"),
                )
                rows = txn.fetchall()
        except Exception as exc:
            raise OperationalError(f"could not look up dedup entry: {exc}") from exc
        for row in rows:
            entry = self._row_to_entry(row)
            if entry is not None and entry.status in _NON_TERMINAL_STATUS:
                return entry
        return None

    # -- list / get -----------------------------------------------------------

    def list(self) -> list[QueueEntry]:
        entries: list[QueueEntry] = []
        try:
            with self._txn() as txn:
                txn.execute(f"SELECT {_comma_select(_QUEUE_COLUMNS)} FROM harness.queue")
                rows = txn.fetchall()
        except Exception as exc:
            raise OperationalError(f"could not list queue entries: {exc}") from exc
        for row in rows:
            entry = self._row_to_entry(row)
            if entry is not None:
                entries.append(entry)
        entries.sort(key=lambda item: (-item.priority, item.created_at))
        return entries

    def get(self, queue_id: str) -> QueueEntry | None:
        try:
            with self._txn() as txn:
                txn.execute(
                    f"SELECT {_comma_select(_QUEUE_COLUMNS)} FROM harness.queue WHERE queue_id = %s",
                    (queue_id,),
                )
                row = txn.fetchone()
        except Exception as exc:
            raise OperationalError(f"could not read queue entry: {exc}") from exc
        if row is None:
            return None
        return self._row_to_entry(row)

    @staticmethod
    def _cast(value: Any, column: str) -> Any:
        """Coerce a Postgres row value to the type QueueEntry expects.

        ``None`` (SQL NULL) round-trips to the dataclass default: ``None`` for
        the optional string/list columns, and ``0.0`` for the timestamp columns
        so arithmetic never sees a NULL.
        """
        if column == "roles":
            # R9: the JSONB pin set -- psycopg decodes it to a dict itself;
            # a raw string is decoded explicitly.  Anything that is not a
            # dict round-trips to None, the same "entry carries no pins"
            # state NULL models.
            if value is None:
                return None
            if isinstance(value, dict):
                return value
            if isinstance(value, str):
                try:
                    parsed = json.loads(value)
                except (json.JSONDecodeError, TypeError):
                    return None
                return parsed if isinstance(parsed, dict) else None
            return None
        if column == "work_origin":
            # easybutt0n-17: the record-only work-origin block.  psycopg
            # decodes JSONB itself; a raw string is decoded explicitly.
            # Anything that is not a dict round-trips to None -- the same
            # "entry carries no work origin" state a NULL column models.
            if value is None:
                return None
            if isinstance(value, dict):
                return value
            if isinstance(value, str):
                try:
                    parsed = json.loads(value)
                except (json.JSONDecodeError, TypeError):
                    return None
                return parsed if isinstance(parsed, dict) else None
            return None
        if column == "skip_reasons":
            if value is None:
                return []
            if isinstance(value, list):  # psycopg decodes JSONB itself
                return value
            try:
                parsed = json.loads(value)
            except (json.JSONDecodeError, TypeError):
                return []
            return parsed if isinstance(parsed, list) else []
        if column in {"max_rounds", "priority", "created_at", "updated_at", "launched_at", "last_checked_at"}:
            return value if value is not None else 0.0
        if column == "attempt":
            return value if isinstance(value, int) and not isinstance(value, bool) and value >= 1 else 1
        return value

    def _write(self, entry: QueueEntry) -> None:
        values = _entry_values(entry)
        try:
            with self._txn() as txn:
                txn.execute(
                    f"UPDATE harness.queue SET " + ", ".join(f"{column} = %s" for column in _QUEUE_COLUMNS)
                    + " WHERE queue_id = %s",
                    values + [entry.queue_id],
                )
                txn.commit()
        except Exception as exc:
            raise OperationalError(f"could not update queue entry: {exc}") from exc

    def update(self, entry: QueueEntry) -> QueueEntry:
        entry.updated_at = time.time()
        self._write(entry)
        return entry

    def delete(self, queue_id: str) -> QueueEntry | None:
        entry = self.get(queue_id)
        if entry is None:
            return None
        try:
            with self._txn() as txn:
                txn.execute("DELETE FROM harness.queue WHERE queue_id = %s", (queue_id,))
                txn.commit()
        except Exception as exc:
            raise OperationalError(f"could not delete queue entry: {exc}") from exc
        return entry

    def set_priority(self, queue_id: str, priority: int) -> QueueEntry | None:
        entry = self.get(queue_id)
        if entry is None:
            return None
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise ValueError("priority must be an integer")
        entry.priority = priority
        return self.update(entry)

    def mark_launched(self, queue_id: str, run_id: str) -> QueueEntry | None:
        entry = self.get(queue_id)
        if entry is None:
            return None
        if entry.status != "pending":
            raise ValueError("entry is not pending")
        entry.status = "launched"
        entry.run_id = run_id
        entry.launched_at = time.time()
        return self.update(entry)

    def mark_done(self, queue_id: str, *, reason: str | None = None) -> QueueEntry | None:
        from .queue import _MAX_QUEUE_REASON_CHARS  # lazy: see TYPE_CHECKING note

        entry = self.get(queue_id)
        if entry is None:
            return None
        entry.status = "done"
        if reason is not None:
            entry.reason = reason[:_MAX_QUEUE_REASON_CHARS]
        return self.update(entry)

    def mark_failed(self, queue_id: str, reason: str) -> QueueEntry | None:
        from .queue import _MAX_QUEUE_REASON_CHARS  # lazy: see TYPE_CHECKING note

        entry = self.get(queue_id)
        if entry is None:
            return None
        entry.status = "failed"
        entry.reason = reason[:_MAX_QUEUE_REASON_CHARS]
        return self.update(entry)

    def record_skip(self, queue_id: str, reason: str) -> QueueEntry | None:
        from .queue import _MAX_QUEUE_REASON_CHARS  # lazy: see TYPE_CHECKING note

        entry = self.get(queue_id)
        if entry is None:
            return None
        if entry.status != "pending":
            return None
        entry.skip_reasons.append(str(reason)[:_MAX_QUEUE_REASON_CHARS])
        return self.update(entry)

    def record_block(self, queue_id: str) -> QueueEntry | None:
        """Transition an entry from pending to blocked.

        Args:
            queue_id: The ID of the entry to block

        Returns:
            The updated QueueEntry, or None if the entry not found
            or if the transition is invalid
        """
        entry = self.get(queue_id)
        if entry is None:
            return None
        from .queue import _valid_transition  # lazy: see TYPE_CHECKING note

        if not _valid_transition(entry.status, "blocked"):
            return None
        entry.status = "blocked"
        return self.update(entry)

    def record_unblock(self, queue_id: str) -> QueueEntry | None:
        """Transition an entry from blocked to pending.

        Args:
            queue_id: The ID of the entry to unblock

        Returns:
            The updated QueueEntry, or None if the entry not found
            or if the transition is invalid
        """
        entry = self.get(queue_id)
        if entry is None:
            return None
        from .queue import _valid_transition  # lazy: see TYPE_CHECKING note

        if not _valid_transition(entry.status, "pending"):
            return None
        entry.status = "pending"
        return self.update(entry)

    def requeue(
        self,
        queue_id: str,
        cause: str,
        *,
        not_before: float | None = None,
        wait_reason: str | None = None,
        fallback_trio: str | None = None,
        name_suffix: str = "",
        interrupted_run: str | None = None,
        continue_branch: bool | None = None,
    ) -> QueueEntry | None:
        """Create a successor pending entry for a failed entry.

        Args:
            queue_id: The ID of the failed entry to retry
            cause: The failure cause that triggered the retry
            not_before: Optional epoch seconds before which the launcher must
                not launch the successor (provider-quota backoff); persisted
                in the ``not_before`` column (migration 005)
            wait_reason: Optional label for the wait (``wait_reason`` column,
                at most 64 characters, kept only together with ``not_before``)
            name_suffix: Optional suffix appended to the successor's name, so
                a retry that must be distinguishable from the original task
                (the restart second chance's ``-r1``) is visible in the queue
            interrupted_run: The run id whose worker died with the service, so
                the successor records the lineage of what it continues (task
                easybutt0n-17); persisted in the ``interrupted_run`` column
                (migration 009)
            continue_branch: Force the successor's continuation opt-in on (or
                leave it carrying the original's) -- the restart second
                chance sets it when the interrupted run left a pushed branch
                or an open PR behind (task easybutt0n-17)

        Returns:
            The new successor QueueEntry, or None if the original entry not found

        Raises:
            ValueError: If the original entry is not failed, or if attempt would exceed max_retries
        """
        entry = self.get(queue_id)
        if entry is None:
            return None

        # Load config to get max_retries. `queue_config_from_config` (and
        # `_flatten_queue_table` in config.py) both normalize [queue.capacity]
        # into a dict that always carries `max_retries`, so the default only
        # applies when the store was built with no config at all.
        max_retries = 2  # default
        # Note: PgQueueStore doesn't have direct access to project config like QueueStore does
        # For now, we'll use the default max_retries=2, matching the file store's default
        # In a full implementation, this would need to be passed in or retrieved from somewhere

        # An entry's own attempt counts toward the cap: original=attempt 1,
        # first retry=attempt 2, ... so the highest allowed attempt is
        # max_retries + 1.  Refuse when the successor would exceed that cap.
        # Checked before the status guard so a retry loop that keeps asking
        # after exhaustion learns it hit the cap, not just that the successor
        # is (still) pending.
        if entry.attempt > max_retries:
            raise ValueError(f"exceeded max_retries ({max_retries})")

        if entry.status != "failed":
            raise ValueError("can only requeue failed entries")

        # Create successor entry
        from .queue import QueueEntry  # lazy: see TYPE_CHECKING note

        successor = QueueEntry(
            queue_id=f"q-{uuid.uuid4().hex[:16]}",
            name=f"{entry.name}{name_suffix}" if name_suffix else entry.name,
            task=entry.task,
            workspace=entry.workspace,
            max_rounds=entry.max_rounds,
            trio=fallback_trio or entry.trio,
            priority=entry.priority,
            requested_by=entry.requested_by,
            # Like the file store (task 233): a retried continuation task
            # stays a continuation task.
            branch=entry.branch,
            continue_branch=(
                entry.continue_branch if continue_branch is None else bool(continue_branch)
            ),
            base_check=entry.base_check,
            status="pending",
            retry_of=entry.queue_id,
            attempt=entry.attempt + 1,
            failure_cause=cause,
            interrupted_run=interrupted_run,
            created_at=time.time(),
            updated_at=time.time(),
            dedup_key=None,  # retries must not collide with original dedup_key
            time_limit_minutes=entry.time_limit_minutes,
            # The manager carries over: a retry of a task owned by
            # ``overseer1-op`` must not silently fall back to the default
            # manager (GTM-MANAGER-G1-a).
            gtm_manager=entry.gtm_manager,
            # The work-origin block carries over, exactly like the file
            # store's requeue: a retry of ticket work is still that
            # ticket's work (task easybutt0n-17).  Copied, not shared, so a
            # later edit of one never mutates the other.
            work_origin=copy.deepcopy(entry.work_origin),
            not_before=float(not_before) if not_before is not None else None,
            wait_reason=(
                str(wait_reason)[:_MAX_WAIT_REASON_CHARS]
                if (not_before is not None and wait_reason)
                else None
            ),
        )

        # Insert the successor entry and an audit event
        try:
            with self._txn() as txn:
                values = _entry_values(successor)
                txn.execute(
                    "INSERT INTO harness.queue (" + ", ".join(_QUEUE_COLUMNS) + ") VALUES (" + ", ".join(["%s"] * len(_QUEUE_COLUMNS)) + ")",
                    values,
                )
                # Insert queue_events row for the enqueue event
                try:
                    host = socket.gethostname()
                except Exception:
                    host = ''
                # Prepare payload: successor entry data without queue_id and created_at (to avoid duplication with columns)
                succ_data = successor.to_dict()
                succ_data.pop('queue_id', None)
                succ_data.pop('created_at', None)
                payload_json = json.dumps(succ_data)
                txn.execute(
                    "INSERT INTO harness.queue_events (host, queue_id, ts, event, actor, rationale, payload) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (host, successor.queue_id, successor.created_at, "enqueue", "", cause, payload_json),
                )
                txn.commit()
        except Exception as exc:
            raise OperationalError(f"could not create queue entry: {exc}") from exc

        return successor

    def counts(self) -> dict[str, int]:
        from .queue import _VALID_STATUS  # lazy: see TYPE_CHECKING note

        counts: dict[str, int] = {status: 0 for status in _VALID_STATUS}
        for entry in self.list():
            counts[entry.status] = counts.get(entry.status, 0) + 1
        return counts


def _comma_select(columns: tuple[str, ...]) -> str:
    return ", ".join(columns)
