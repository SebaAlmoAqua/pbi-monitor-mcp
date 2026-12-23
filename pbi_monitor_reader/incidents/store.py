"""Append-only SQLite incident store.

Mirrors the Innova/Synapse incident memory contract:
- incident_case_revisions is append-only (BEFORE UPDATE/DELETE triggers abort)
- confirmed/rejected revisions require cause_code, resolution_code, decided_by='human'
- pending revisions leave cause/resolution/decided_by NULL
- companion pbi_incident_details table is also append-only
"""

from __future__ import annotations

import os
import re
import sqlite3
import tempfile
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .detect import parse_timestamp
from .fixer import scrub_secrets

APPEND_ONLY_MESSAGE = "incident revisions are append-only"
SCHEMA_VERSION = 1


def write_text_atomic(path: str | Path, text: str) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=target.parent, delete=False, suffix=".tmp"
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(text)
            tmp.flush()
        os.replace(tmp_path, target)
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
    return target

SCHEMA_STATEMENTS = [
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
    )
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
    )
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
]


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def dataset_slug(dataset_name: str) -> str:
    text = unicodedata.normalize("NFKD", str(dataset_name or "dataset"))
    text = text.encode("ascii", "ignore").decode("ascii").lower()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text or "dataset"


def build_case_id(detected_at: str, dataset_name: str, cause_code: str) -> str:
    dt = parse_timestamp(detected_at) or datetime.now(timezone.utc)
    return f"pbi_{dt.strftime('%Y%m%d')}_{dataset_slug(dataset_name)}_{cause_code}"


_PREDICTED_CAUSE_RE = re.compile(r"Predicted cause:\s*`([^`]+)`")


def extract_predicted_cause(diagnosis_md: str | None) -> str | None:
    if not diagnosis_md:
        return None
    match = _PREDICTED_CAUSE_RE.search(diagnosis_md)
    return match.group(1).strip() if match else None


class IncidentStore:
    """Thin append-only wrapper over state/incidents.db."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = DELETE")
            conn.execute("PRAGMA synchronous = FULL")
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                for statement in SCHEMA_STATEMENTS:
                    conn.execute(statement)
                existing = {
                    row[1]
                    for row in conn.execute("PRAGMA table_info(pbi_incident_details)").fetchall()
                }
                for column_name, column_type in (
                    ("last_refresh_time", "TEXT"),
                    ("age_hours", "REAL"),
                    ("schedule_summary", "TEXT"),
                ):
                    if column_name not in existing:
                        conn.execute(
                            f"ALTER TABLE pbi_incident_details ADD COLUMN {column_name} {column_type}"
                        )
                if version < SCHEMA_VERSION:
                    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    # -- queries ---------------------------------------------------------

    def case_exists(self, case_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM incident_case_revisions WHERE case_id = ? LIMIT 1", (case_id,)
            ).fetchone()
            return row is not None

    def latest_revision(self, case_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM incident_case_revisions WHERE case_id = ? ORDER BY revision DESC LIMIT 1",
                (case_id,),
            ).fetchone()
            return dict(row) if row else None

    def latest_details(self, case_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pbi_incident_details WHERE case_id = ? ORDER BY revision DESC LIMIT 1",
                (case_id,),
            ).fetchone()
            return dict(row) if row else None

    def _latest_revision_with_conn(self, conn: sqlite3.Connection, case_id: str) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT * FROM incident_case_revisions WHERE case_id = ? ORDER BY revision DESC LIMIT 1",
            (case_id,),
        ).fetchone()
        return dict(row) if row else None

    def _latest_details_with_conn(self, conn: sqlite3.Connection, case_id: str) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT * FROM pbi_incident_details WHERE case_id = ? ORDER BY revision DESC LIMIT 1",
            (case_id,),
        ).fetchone()
        return dict(row) if row else None

    def find_open_case(self, dataset_id: str, cause_code: str) -> str | None:
        """Find a pending case for (dataset_id, cause_code); case_id ends with cause."""
        suffix = f"_{cause_code}"
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT case_id FROM pbi_incident_details WHERE dataset_id = ? ORDER BY case_id",
                (dataset_id,),
            ).fetchall()
            for row in rows:
                case_id = str(row["case_id"])
                if not case_id.endswith(suffix):
                    continue
                latest = self._latest_revision_with_conn(conn, case_id)
                if latest and latest["status"] == "pending":
                    return case_id
        return None

    def list_cases(self, status: str | None = None) -> list[dict[str, Any]]:
        if status == "all":
            status = None
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    r.case_id, r.revision, r.status, r.component, r.operation,
                    r.error_code, r.evidence_ref, r.cause_code, r.resolution_code,
                    r.decided_by, r.recorded_at,
                    d.workspace, d.dataset_id, d.dataset_name, d.detected_at,
                    d.refresh_request_id, d.error_message, d.probe_summary_json,
                    d.diagnosis_md, d.fix_applied, d.verified_at,
                    d.last_refresh_time, d.age_hours, d.schedule_summary
                FROM incident_case_revisions r
                JOIN pbi_incident_details d
                  ON d.case_id = r.case_id AND d.revision = r.revision
                WHERE r.revision = (
                    SELECT MAX(r2.revision) FROM incident_case_revisions r2
                    WHERE r2.case_id = r.case_id
                )
                ORDER BY r.recorded_at DESC, r.case_id ASC
                """
            ).fetchall()
        cases: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            if status and item["status"] != status:
                continue
            item["predicted_cause_code"] = item["cause_code"] or extract_predicted_cause(
                item.get("diagnosis_md")
            )
            cases.append(item)
        return cases

    def get_case(self, case_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            rev_rows = conn.execute(
                "SELECT * FROM incident_case_revisions WHERE case_id = ? ORDER BY revision ASC",
                (case_id,),
            ).fetchall()
            if not rev_rows:
                return None
            detail_rows = conn.execute(
                "SELECT * FROM pbi_incident_details WHERE case_id = ? ORDER BY revision ASC",
                (case_id,),
            ).fetchall()
        return {
            "case_id": case_id,
            "revisions": [dict(row) for row in rev_rows],
            "details": [dict(row) for row in detail_rows],
        }

    def counts(self) -> dict[str, int]:
        result = {"pending": 0, "confirmed": 0, "rejected": 0}
        for case in self.list_cases():
            result[case["status"]] = result.get(case["status"], 0) + 1
        return result

    # -- writes ----------------------------------------------------------

    def record_finding(
        self,
        *,
        dataset_id: str,
        dataset_name: str,
        workspace: str | None,
        detected_at: str,
        cause_code: str,
        component: str = "dataset",
        operation: str = "refresh",
        error_code: str = "",
        evidence_ref: str = "",
        refresh_request_id: str | None = None,
        error_message: str | None = None,
        probe_summary_json: str | None = None,
        diagnosis_md: str | None = None,
        fix_applied: str | None = None,
        last_refresh_time: str | None = None,
        age_hours: float | None = None,
        schedule_summary: str | None = None,
    ) -> dict[str, Any]:
        """Append a pending revision, deduplicating on open (dataset, cause) cases."""
        candidate_id = build_case_id(detected_at, dataset_name, cause_code)
        recorded_at = now_iso()
        scrubbed_error = scrub_secrets(error_message) if error_message is not None else None
        scrubbed_probe = scrub_secrets(probe_summary_json) if probe_summary_json is not None else None
        scrubbed_diagnosis = scrub_secrets(diagnosis_md) if diagnosis_md is not None else None
        scrubbed_fix = scrub_secrets(fix_applied) if fix_applied is not None else None
        scrubbed_schedule = scrub_secrets(schedule_summary) if schedule_summary is not None else None
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                suffix = f"_{cause_code}"
                open_case = None
                for existing in conn.execute(
                    "SELECT DISTINCT case_id FROM pbi_incident_details WHERE dataset_id = ? ORDER BY case_id",
                    (dataset_id,),
                ).fetchall():
                    existing_id = str(existing["case_id"])
                    if not existing_id.endswith(suffix):
                        continue
                    latest = self._latest_revision_with_conn(conn, existing_id)
                    if latest and latest["status"] == "pending":
                        open_case = existing_id
                        break
                created = False
                if open_case:
                    case_id = open_case
                elif conn.execute(
                    "SELECT 1 FROM incident_case_revisions WHERE case_id = ? LIMIT 1",
                    (candidate_id,),
                ).fetchone():
                    case_id = candidate_id
                else:
                    case_id = candidate_id
                    created = True
                row = conn.execute(
                    "SELECT COALESCE(MAX(revision), 0) AS max_rev FROM incident_case_revisions WHERE case_id = ?",
                    (case_id,),
                ).fetchone()
                revision = int(row["max_rev"]) + 1
                conn.execute(
                    """
                    INSERT INTO incident_case_revisions
                        (case_id, revision, status, component, operation, error_code,
                         evidence_ref, cause_code, resolution_code, decided_by, recorded_at)
                    VALUES (?, ?, 'pending', ?, ?, ?, ?, NULL, NULL, NULL, ?)
                    """,
                    (
                        case_id,
                        revision,
                        component,
                        operation,
                        error_code or "",
                        evidence_ref or "",
                        recorded_at,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO pbi_incident_details
                        (case_id, revision, workspace, dataset_id, dataset_name, detected_at,
                         refresh_request_id, error_message, probe_summary_json, diagnosis_md,
                         fix_applied, verified_at, last_refresh_time, age_hours, schedule_summary)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
                    """,
                    (
                        case_id,
                        revision,
                        workspace,
                        dataset_id,
                        dataset_name,
                        detected_at,
                        refresh_request_id,
                        scrubbed_error,
                        scrubbed_probe,
                        scrubbed_diagnosis,
                        scrubbed_fix,
                        last_refresh_time,
                        age_hours,
                        scrubbed_schedule,
                    ),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return {
            "case_id": case_id,
            "revision": revision,
            "created": created,
            "appended": not created,
        }

    def _append_decision(
        self,
        *,
        case_id: str,
        status: str,
        cause_code: str | None,
        resolution_code: str | None,
        notes: str | None,
        verified: bool = False,
    ) -> dict[str, Any]:
        if status not in ("confirmed", "rejected"):
            raise ValueError("decision status must be confirmed or rejected")
        if status in ("confirmed", "rejected"):
            if not cause_code or not resolution_code:
                raise ValueError("cause_code and resolution_code are required for a decision")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                latest_rev = self._latest_revision_with_conn(conn, case_id)
                latest_det = self._latest_details_with_conn(conn, case_id)
                if latest_rev is None or latest_det is None:
                    raise KeyError(f"case not found: {case_id}")
                revision = int(latest_rev["revision"]) + 1
                recorded_at = now_iso()
                scrubbed_notes = scrub_secrets(notes)
                fix_applied = scrubbed_notes
                if verified:
                    previous_fix = latest_det.get("fix_applied")
                    fix_applied = f"{previous_fix} | verified: {scrubbed_notes}" if previous_fix else f"verified: {scrubbed_notes}"
                verified_at = recorded_at if verified else None
                conn.execute(
                    """
                    INSERT INTO incident_case_revisions
                        (case_id, revision, status, component, operation, error_code,
                         evidence_ref, cause_code, resolution_code, decided_by, recorded_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'human', ?)
                    """,
                    (
                        case_id,
                        revision,
                        status,
                        latest_rev["component"],
                        latest_rev["operation"],
                        latest_rev["error_code"],
                        latest_rev["evidence_ref"],
                        cause_code,
                        resolution_code,
                        recorded_at,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO pbi_incident_details
                        (case_id, revision, workspace, dataset_id, dataset_name, detected_at,
                         refresh_request_id, error_message, probe_summary_json, diagnosis_md,
                         fix_applied, verified_at, last_refresh_time, age_hours, schedule_summary)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        case_id,
                        revision,
                        latest_det.get("workspace"),
                        latest_det.get("dataset_id"),
                        latest_det.get("dataset_name"),
                        latest_det.get("detected_at"),
                        latest_det.get("refresh_request_id"),
                        latest_det.get("error_message"),
                        latest_det.get("probe_summary_json"),
                        latest_det.get("diagnosis_md"),
                        fix_applied,
                        verified_at,
                        latest_det.get("last_refresh_time"),
                        latest_det.get("age_hours"),
                        latest_det.get("schedule_summary"),
                    ),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return {"case_id": case_id, "revision": revision, "status": status, "recorded_at": recorded_at}

    def resolve(
        self,
        case_id: str,
        *,
        cause_code: str,
        resolution_code: str,
        notes: str,
    ) -> dict[str, Any]:
        """Append a human-confirmed revision."""
        return self._append_decision(
            case_id=case_id,
            status="confirmed",
            cause_code=cause_code,
            resolution_code=resolution_code,
            notes=notes,
        )

    def reject(
        self,
        case_id: str,
        *,
        cause_code: str,
        resolution_code: str,
        notes: str,
    ) -> dict[str, Any]:
        return self._append_decision(
            case_id=case_id,
            status="rejected",
            cause_code=cause_code,
            resolution_code=resolution_code,
            notes=notes,
        )

    def append_verification(
        self,
        case_id: str,
        *,
        notes: str,
        probe_summary_json: str | None = None,
        diagnosis_md: str | None = None,
    ) -> dict[str, Any]:
        """Append a verification revision re-asserting the human-confirmed resolution."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                latest_rev = self._latest_revision_with_conn(conn, case_id)
                if latest_rev is None:
                    raise KeyError(f"case not found: {case_id}")
                if latest_rev["status"] != "confirmed":
                    raise ValueError(
                        f"only confirmed cases can be verified (latest status: {latest_rev['status']})"
                    )
                latest_det = self._latest_details_with_conn(conn, case_id) or {}
                revision = int(latest_rev["revision"]) + 1
                recorded_at = now_iso()
                scrubbed_notes = scrub_secrets(notes)
                previous_fix = latest_det.get("fix_applied")
                fix_applied = f"{previous_fix} | verified: {scrubbed_notes}" if previous_fix else f"verified: {scrubbed_notes}"
                new_probe = scrub_secrets(probe_summary_json) if probe_summary_json is not None else latest_det.get("probe_summary_json")
                new_diag = scrub_secrets(diagnosis_md) if diagnosis_md is not None else latest_det.get("diagnosis_md")
                conn.execute(
                    """
                    INSERT INTO incident_case_revisions
                        (case_id, revision, status, component, operation, error_code,
                         evidence_ref, cause_code, resolution_code, decided_by, recorded_at)
                    VALUES (?, ?, 'confirmed', ?, ?, ?, ?, ?, ?, 'human', ?)
                    """,
                    (
                        case_id,
                        revision,
                        latest_rev["component"],
                        latest_rev["operation"],
                        latest_rev["error_code"],
                        latest_rev["evidence_ref"],
                        latest_rev["cause_code"],
                        latest_rev["resolution_code"],
                        recorded_at,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO pbi_incident_details
                        (case_id, revision, workspace, dataset_id, dataset_name, detected_at,
                         refresh_request_id, error_message, probe_summary_json, diagnosis_md,
                         fix_applied, verified_at, last_refresh_time, age_hours, schedule_summary)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        case_id,
                        revision,
                        latest_det.get("workspace"),
                        latest_det.get("dataset_id"),
                        latest_det.get("dataset_name"),
                        latest_det.get("detected_at"),
                        latest_det.get("refresh_request_id"),
                        latest_det.get("error_message"),
                        new_probe,
                        new_diag,
                        fix_applied,
                        recorded_at,
                        latest_det.get("last_refresh_time"),
                        latest_det.get("age_hours"),
                        latest_det.get("schedule_summary"),
                    ),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return {
            "case_id": case_id,
            "revision": revision,
            "status": "confirmed",
            "recorded_at": recorded_at,
            "verified_at": recorded_at,
        }
