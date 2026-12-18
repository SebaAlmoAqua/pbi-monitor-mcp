"""Append-only SQLite incident memory. Searches never initialize storage."""

from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from .contracts import MemoryStoreError, MemoryValidationError
from .incident_memory import (
    MEMORY_WARNING,
    now_utc_iso,
    validate_store_path_str,
)

APPEND_ONLY_MESSAGE = "incident revisions are append-only"
_REVISION_FIELDS = (
    "case_id, revision, status, component, operation, error_code, evidence_ref, "
    "cause_code, resolution_code, decided_by, recorded_at"
)
_DETAIL_FIELDS = (
    "case_id, revision, workspace, dataset_id, dataset_name, detected_at, "
    "refresh_request_id, error_message, probe_summary_json, diagnosis_md, "
    "fix_applied, verified_at, last_refresh_time, age_hours, schedule_summary"
)

SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS incident_case_revisions (
        case_id TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK (revision >= 1),
        status TEXT NOT NULL CHECK (status IN ('pending', 'confirmed', 'rejected')),
        component TEXT NOT NULL,
        operation TEXT NOT NULL,
        error_code TEXT NOT NULL,
        evidence_ref TEXT NOT NULL,
        cause_code TEXT,
        resolution_code TEXT,
        decided_by TEXT,
        recorded_at TEXT NOT NULL,
        PRIMARY KEY (case_id, revision),
        CHECK (
            (status = 'pending'
                AND cause_code IS NULL
                AND resolution_code IS NULL
                AND decided_by IS NULL)
            OR
            (status IN ('confirmed', 'rejected')
                AND cause_code IS NOT NULL
                AND resolution_code IS NOT NULL
                AND decided_by = 'human')
        )
    ) WITHOUT ROWID
    """,
    """
    CREATE TRIGGER IF NOT EXISTS incident_case_revisions_no_update
    BEFORE UPDATE ON incident_case_revisions
    BEGIN
        SELECT RAISE(ABORT, 'incident revisions are append-only');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS incident_case_revisions_no_delete
    BEFORE DELETE ON incident_case_revisions
    BEGIN
        SELECT RAISE(ABORT, 'incident revisions are append-only');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS incident_case_revisions_no_replace
    BEFORE INSERT ON incident_case_revisions
    WHEN EXISTS (
        SELECT 1 FROM incident_case_revisions
        WHERE case_id = NEW.case_id AND revision = NEW.revision
    )
    BEGIN
        SELECT RAISE(ABORT, 'incident revisions are append-only');
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS pbi_incident_details (
        case_id TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK (revision >= 1),
        workspace TEXT,
        dataset_id TEXT NOT NULL,
        dataset_name TEXT NOT NULL,
        detected_at TEXT NOT NULL,
        refresh_request_id TEXT,
        error_message TEXT,
        probe_summary_json TEXT,
        diagnosis_md TEXT,
        fix_applied TEXT,
        verified_at TEXT,
        last_refresh_time TEXT,
        age_hours REAL,
        schedule_summary TEXT,
        PRIMARY KEY (case_id, revision)
    ) WITHOUT ROWID
    """,
    """
    CREATE TRIGGER IF NOT EXISTS pbi_incident_details_no_update
    BEFORE UPDATE ON pbi_incident_details
    BEGIN
        SELECT RAISE(ABORT, 'incident revisions are append-only');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS pbi_incident_details_no_delete
    BEFORE DELETE ON pbi_incident_details
    BEGIN
        SELECT RAISE(ABORT, 'incident revisions are append-only');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS pbi_incident_details_no_replace
    BEFORE INSERT ON pbi_incident_details
    WHEN EXISTS (
        SELECT 1 FROM pbi_incident_details
        WHERE case_id = NEW.case_id AND revision = NEW.revision
    )
    BEGIN
        SELECT RAISE(ABORT, 'incident revisions are append-only');
    END
    """,
    "CREATE INDEX IF NOT EXISTS incident_latest ON incident_case_revisions(case_id, revision DESC)",
    """
    CREATE INDEX IF NOT EXISTS incident_filters
        ON incident_case_revisions(status, component, operation, error_code)
    """,
)


def _unsafe_path() -> MemoryStoreError:
    return MemoryStoreError("source_error", "Incident memory store is unreadable")


def _validate_store_path(db_path: Path, *, message: str) -> bool:
    if not isinstance(db_path, Path):
        raise MemoryStoreError("source_error", message)
    try:
        validate_store_path_str(db_path)
    except MemoryValidationError:
        raise MemoryStoreError("source_error", message) from None
    isjunction = getattr(os.path, "isjunction", None)
    try:
        for path in (*reversed(db_path.parents), db_path):
            if path.is_symlink() or (isjunction and isjunction(path)):
                raise MemoryStoreError("source_error", message)
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                return False
            if path == db_path:
                if not stat.S_ISREG(mode):
                    raise MemoryStoreError("source_error", message)
            elif not stat.S_ISDIR(mode):
                raise MemoryStoreError("source_error", message)
    except OSError:
        raise MemoryStoreError("source_error", message) from None
    return True


def _table_exists(db: sqlite3.Connection, table: str) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        is not None
    )


def _require_without_rowid(db: sqlite3.Connection, table: str, message: str) -> None:
    try:
        db.execute(f"SELECT rowid FROM {table} LIMIT 0")
    except sqlite3.OperationalError as error:
        if "no such column: rowid" in str(error):
            return
        raise
    raise MemoryStoreError("source_error", message)


def _strict_row(cursor: sqlite3.Cursor, values: tuple[Any, ...]) -> sqlite3.Row:
    if any(isinstance(value, (bytes, bytearray)) for value in values):
        raise MemoryStoreError("source_error", "Incident memory store is unreadable")
    return sqlite3.Row(cursor, values)


@contextmanager
def _reader(db_path: Path) -> Iterator[sqlite3.Connection | None]:
    message = "Incident memory store is unreadable"
    try:
        if not _validate_store_path(db_path, message=message):
            yield None
            return
    except MemoryStoreError:
        raise
    except (OSError, UnicodeError):
        raise MemoryStoreError("source_error", message) from None
    try:
        db = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5.0)
        db.row_factory = _strict_row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if not _table_exists(db, "incident_case_revisions"):
            raise MemoryStoreError("source_error", message)
    except MemoryStoreError:
        raise
    except (OSError, sqlite3.Error, UnicodeError):
        raise MemoryStoreError("source_error", message) from None
    try:
        yield db
    finally:
        try:
            db.close()
        except Exception:
            pass


def _like(text: str) -> str:
    escaped = text.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def search_memory_readonly(db_path: Path, request: dict[str, Any]) -> dict[str, Any]:
    """Search incident memory without ever creating or mutating the database."""
    with _reader(db_path) as db:
        items: list[dict[str, Any]] = []
        history: list[dict[str, Any]] = []
        truncated = False
        if db is not None:
            has_details = _table_exists(db, "pbi_incident_details")
            detail_columns = (
                "d.workspace, d.dataset_id, d.dataset_name, d.detected_at, "
                "d.refresh_request_id, d.error_message, d.probe_summary_json, "
                "d.diagnosis_md, d.fix_applied, d.verified_at, d.last_refresh_time, "
                "d.age_hours, d.schedule_summary"
                if has_details
                else "NULL AS workspace, NULL AS dataset_id, NULL AS dataset_name, "
                "NULL AS detected_at, NULL AS refresh_request_id, NULL AS error_message, "
                "NULL AS probe_summary_json, NULL AS diagnosis_md, NULL AS fix_applied, "
                "NULL AS verified_at, NULL AS last_refresh_time, NULL AS age_hours, "
                "NULL AS schedule_summary"
            )
            join = (
                "LEFT JOIN pbi_incident_details d "
                "ON d.case_id = r.case_id AND d.revision = r.revision"
                if has_details
                else ""
            )
            base = f"""
                SELECT r.case_id, r.revision, r.status, r.component, r.operation,
                       r.error_code, r.evidence_ref, r.cause_code, r.resolution_code,
                       r.decided_by, r.recorded_at, {detail_columns}
                FROM incident_case_revisions r {join}
                WHERE r.revision = (
                    SELECT MAX(r2.revision) FROM incident_case_revisions r2
                    WHERE r2.case_id = r.case_id
                )
            """
            predicates: list[str] = []
            params: list[Any] = []
            if request.get("case_id"):
                predicates.append("r.case_id = ?")
                params.append(request["case_id"])
            if request.get("status"):
                predicates.append("r.status = ?")
                params.append(request["status"])
            if request.get("cause_code"):
                predicates.append("r.cause_code = ?")
                params.append(request["cause_code"])
            if request.get("dataset"):
                needle = _like(request["dataset"])
                if has_details:
                    predicates.append(
                        "(lower(COALESCE(d.dataset_id, '')) LIKE ? ESCAPE '\\' "
                        "OR lower(COALESCE(d.dataset_name, '')) LIKE ? ESCAPE '\\')"
                    )
                    params.extend([needle, needle])
                else:
                    predicates.append("0")
            if request.get("query"):
                needle = _like(request["query"])
                search_cols = [
                    "r.case_id",
                    "r.component",
                    "r.operation",
                    "r.error_code",
                    "r.evidence_ref",
                    "COALESCE(r.cause_code, '')",
                    "COALESCE(r.resolution_code, '')",
                ]
                if has_details:
                    search_cols.extend(
                        [
                            "COALESCE(d.dataset_id, '')",
                            "COALESCE(d.dataset_name, '')",
                            "COALESCE(d.error_message, '')",
                            "COALESCE(d.diagnosis_md, '')",
                        ]
                    )
                predicates.append(
                    "("
                    + " OR ".join(f"lower({col}) LIKE ? ESCAPE '\\'" for col in search_cols)
                    + ")"
                )
                params.extend([needle] * len(search_cols))
            where = (" AND " + " AND ".join(predicates)) if predicates else ""
            order = " ORDER BY r.recorded_at DESC, r.case_id ASC LIMIT ?"
            rows = db.execute(
                base + where + order,
                (*params, request["max_rows"] + 1),
            ).fetchall()
            truncated = len(rows) > request["max_rows"]
            items = [dict(row) for row in rows[: request["max_rows"]]]

            if request.get("include_history") and request.get("case_id"):
                history_join = (
                    "LEFT JOIN pbi_incident_details d "
                    "ON d.case_id = r.case_id AND d.revision = r.revision"
                    if has_details
                    else ""
                )
                history_rows = db.execute(
                    f"""
                    SELECT r.case_id, r.revision, r.status, r.component, r.operation,
                           r.error_code, r.evidence_ref, r.cause_code, r.resolution_code,
                           r.decided_by, r.recorded_at, {detail_columns}
                    FROM incident_case_revisions r {history_join}
                    WHERE r.case_id = ? ORDER BY r.revision ASC LIMIT 201
                    """,
                    (request["case_id"],),
                ).fetchall()
                if len(history_rows) > 200:
                    truncated = True
                history = [dict(row) for row in history_rows[:200]]

    return {
        "status": "ok" if items or history else "no_matching_evidence",
        "items": items,
        "history": history,
        "truncated": truncated,
    }


def load_open_incidents(db_path: Path, *, dataset_id: str | None = None) -> list[dict[str, Any]]:
    """Read open (latest status pending) cases for dashboard/dossier use."""
    with _reader(db_path) as db:
        if db is None:
            return []
        has_details = _table_exists(db, "pbi_incident_details")
        detail_columns = (
            "d.workspace, d.dataset_id, d.dataset_name, d.detected_at, "
            "d.error_message, d.diagnosis_md, d.fix_applied, d.last_refresh_time, "
            "d.age_hours, d.schedule_summary"
            if has_details
            else "NULL AS workspace, NULL AS dataset_id, NULL AS dataset_name, "
            "NULL AS detected_at, NULL AS error_message, NULL AS diagnosis_md, "
            "NULL AS fix_applied, NULL AS last_refresh_time, NULL AS age_hours, "
            "NULL AS schedule_summary"
        )
        join = (
            "LEFT JOIN pbi_incident_details d "
            "ON d.case_id = r.case_id AND d.revision = r.revision"
            if has_details
            else ""
        )
        predicates = ["r.status = 'pending'"]
        params: list[Any] = []
        if dataset_id:
            predicates.append("d.dataset_id = ?")
            params.append(dataset_id)
        rows = db.execute(
            f"""
            SELECT r.case_id, r.revision, r.status, r.recorded_at, r.evidence_ref,
                   r.cause_code, r.resolution_code, {detail_columns}
            FROM incident_case_revisions r {join}
            WHERE r.revision = (
                SELECT MAX(r2.revision) FROM incident_case_revisions r2
                WHERE r2.case_id = r.case_id
            ) AND {' AND '.join(predicates)}
            ORDER BY r.recorded_at DESC, r.case_id ASC LIMIT 100
            """,
            params,
        ).fetchall()
        return [dict(row) for row in rows]


def record_memory_revision(db_path: Path, request: dict[str, Any]) -> dict[str, Any]:
    """Append one incident revision and its companion detail row atomically."""
    message = "Incident memory store is unwritable"
    try:
        if not _validate_store_path(db_path, message=message):
            db_path.parent.mkdir(parents=True, exist_ok=True)
            _validate_store_path(db_path, message=message)
        with closing(
            sqlite3.connect(db_path, isolation_level=None, timeout=5.0)
        ) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("PRAGMA synchronous=FULL")
            for statement in SCHEMA_STATEMENTS:
                db.execute(statement)
            db.commit()
            with db:
                db.execute("BEGIN IMMEDIATE")
                latest_rev = db.execute(
                    "SELECT * FROM incident_case_revisions WHERE case_id = ? "
                    "ORDER BY revision DESC LIMIT 1",
                    (request["case_id"],),
                ).fetchone()
                latest_det = db.execute(
                    "SELECT * FROM pbi_incident_details WHERE case_id = ? "
                    "ORDER BY revision DESC LIMIT 1",
                    (request["case_id"],),
                ).fetchone()
                revision = int(latest_rev["revision"]) + 1 if latest_rev else 1
                recorded_at = now_utc_iso()

                def pick(key: str, default: Any = None) -> Any:
                    value = request.get(key)
                    if value is not None:
                        return value
                    if latest_det is not None and key in latest_det.keys():
                        return latest_det[key]
                    return default

                dataset_id = pick("dataset_id") or request["case_id"]
                dataset_name = pick("dataset_name") or dataset_id
                detected_at = pick("detected_at") or recorded_at
                row = {
                    "case_id": request["case_id"],
                    "revision": revision,
                    "status": request["status"],
                    "component": request["component"],
                    "operation": request["operation"],
                    "error_code": request["error_code"],
                    "evidence_ref": request["evidence_ref"],
                    "cause_code": request["cause_code"],
                    "resolution_code": request["resolution_code"],
                    "decided_by": request["decided_by"],
                    "recorded_at": recorded_at,
                    "workspace": pick("workspace"),
                    "dataset_id": dataset_id,
                    "dataset_name": dataset_name,
                    "detected_at": detected_at,
                    "refresh_request_id": pick("refresh_request_id"),
                    "error_message": pick("error_message"),
                    "probe_summary_json": pick("probe_summary_json"),
                    "diagnosis_md": pick("diagnosis_md"),
                    "fix_applied": pick("fix_applied"),
                    "verified_at": None,
                    "last_refresh_time": pick("last_refresh_time"),
                    "age_hours": pick("age_hours"),
                    "schedule_summary": pick("schedule_summary"),
                }
                db.execute(
                    f"INSERT INTO incident_case_revisions ({_REVISION_FIELDS}) "
                    "VALUES (:case_id, :revision, :status, :component, :operation, "
                    ":error_code, :evidence_ref, :cause_code, :resolution_code, "
                    ":decided_by, :recorded_at)",
                    row,
                )
                db.execute(
                    f"INSERT INTO pbi_incident_details ({_DETAIL_FIELDS}) "
                    "VALUES (:case_id, :revision, :workspace, :dataset_id, "
                    ":dataset_name, :detected_at, :refresh_request_id, :error_message, "
                    ":probe_summary_json, :diagnosis_md, :fix_applied, :verified_at, "
                    ":last_refresh_time, :age_hours, :schedule_summary)",
                    row,
                )
            return {
                "case_id": row["case_id"],
                "revision": row["revision"],
                "status": row["status"],
                "component": row["component"],
                "operation": row["operation"],
                "error_code": row["error_code"],
                "evidence_ref": row["evidence_ref"],
                "cause_code": row["cause_code"],
                "resolution_code": row["resolution_code"],
                "decided_by": row["decided_by"],
                "recorded_at": row["recorded_at"],
                "dataset_id": row["dataset_id"],
                "dataset_name": row["dataset_name"],
                "workspace": row["workspace"],
                "detected_at": row["detected_at"],
                "error_message": row["error_message"],
                "fix_applied": row["fix_applied"],
                "warning": MEMORY_WARNING,
            }
    except MemoryStoreError:
        raise
    except (OSError, sqlite3.Error, UnicodeError):
        raise MemoryStoreError("source_error", message) from None
