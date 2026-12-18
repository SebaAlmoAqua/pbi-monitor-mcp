"""Append-only SQLite playbook store. Searches never initialize storage."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from .contracts import MemoryValidationError, PlaybookStoreError, PlaybookValidationError
from .incident_memory import now_utc_iso, validate_store_path_str
from .playbook import parse_playbook_record_request, search_match, seed_requests

_FIELDS = (
    "playbook_key, revision, status, title, source_kind, cause_codes, summary, "
    "body_md, evidence_ref, decided_by, recorded_at"
)
_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS playbooks (
        playbook_key TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK (revision >= 1),
        status TEXT NOT NULL CHECK (status IN ('pending', 'confirmed', 'rejected')),
        title TEXT NOT NULL,
        source_kind TEXT NOT NULL,
        cause_codes TEXT NOT NULL,
        summary TEXT NOT NULL,
        body_md TEXT NOT NULL,
        evidence_ref TEXT NOT NULL,
        decided_by TEXT NOT NULL CHECK (decided_by IN ('agent', 'human')),
        recorded_at TEXT NOT NULL,
        PRIMARY KEY (playbook_key, revision),
        CHECK (
            (status = 'pending' AND decided_by = 'agent')
            OR (status IN ('confirmed', 'rejected') AND decided_by = 'human')
        )
    ) WITHOUT ROWID
    """,
    """
    CREATE TRIGGER IF NOT EXISTS playbooks_no_update BEFORE UPDATE ON playbooks
    BEGIN SELECT RAISE(ABORT, 'playbook revisions are append-only'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS playbooks_no_delete BEFORE DELETE ON playbooks
    BEGIN SELECT RAISE(ABORT, 'playbook revisions are append-only'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS playbooks_no_replace BEFORE INSERT ON playbooks
    WHEN EXISTS (
        SELECT 1 FROM playbooks
        WHERE playbook_key = NEW.playbook_key AND revision = NEW.revision
    )
    BEGIN SELECT RAISE(ABORT, 'playbook revisions are append-only'); END
    """,
    "CREATE INDEX IF NOT EXISTS playbooks_latest ON playbooks(playbook_key, revision DESC)",
    "CREATE INDEX IF NOT EXISTS playbooks_filters ON playbooks(status, source_kind)",
)


def _validate_store_path(db_path: Path, *, message: str) -> bool:
    if not isinstance(db_path, Path):
        raise PlaybookStoreError("source_error", message)
    try:
        validate_store_path_str(db_path)
    except MemoryValidationError:
        raise PlaybookStoreError("source_error", message) from None
    isjunction = getattr(os.path, "isjunction", None)
    try:
        for path in (*reversed(db_path.parents), db_path):
            if path.is_symlink() or (isjunction and isjunction(path)):
                raise PlaybookStoreError("source_error", message)
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                return False
            if path == db_path:
                if not stat.S_ISREG(mode):
                    raise PlaybookStoreError("source_error", message)
            elif not stat.S_ISDIR(mode):
                raise PlaybookStoreError("source_error", message)
    except OSError:
        raise PlaybookStoreError("source_error", message) from None
    return True


def _table_exists(db: sqlite3.Connection) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='playbooks'"
        ).fetchone()
        is not None
    )


def _row_to_item(row: sqlite3.Row) -> dict[str, Any]:
    try:
        cause_codes = json.loads(row["cause_codes"])
    except (TypeError, ValueError):
        cause_codes = []
    if not isinstance(cause_codes, list):
        cause_codes = []
    return {
        "playbook_key": row["playbook_key"],
        "revision": int(row["revision"]),
        "status": row["status"],
        "title": row["title"],
        "source_kind": row["source_kind"],
        "cause_codes": [str(code) for code in cause_codes],
        "summary": row["summary"],
        "body_md": row["body_md"],
        "evidence_ref": row["evidence_ref"],
        "decided_by": row["decided_by"],
        "recorded_at": row["recorded_at"],
    }


@contextmanager
def _reader(db_path: Path) -> Iterator[sqlite3.Connection | None]:
    message = "Playbook store is unreadable"
    try:
        if not _validate_store_path(db_path, message=message):
            yield None
            return
        with closing(
            sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5.0)
        ) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            if not _table_exists(db):
                yield None
                return
            yield db
    except PlaybookStoreError:
        raise
    except (OSError, sqlite3.Error, UnicodeError):
        raise PlaybookStoreError("source_error", message) from None


def search_playbooks_readonly(db_path: Path, parsed: dict[str, Any]) -> dict[str, Any]:
    """Search latest human-confirmed playbook revisions without creating storage."""
    with _reader(db_path) as db:
        rows: list[sqlite3.Row] = []
        if db is not None:
            rows = db.execute(
                f"""
                WITH latest AS (
                    SELECT playbook_key, MAX(revision) AS revision
                    FROM playbooks GROUP BY playbook_key
                )
                SELECT {_FIELDS} FROM playbooks
                JOIN latest USING (playbook_key, revision)
                WHERE status = 'confirmed'
                ORDER BY playbook_key ASC
                """
            ).fetchall()
    matched: list[dict[str, Any]] = []
    for row in rows:
        item = _row_to_item(row)
        if search_match(item, parsed):
            matched.append(item)
    truncated = len(matched) > parsed["max_rows"]
    return {
        "status": "ok" if matched else "no_matching_evidence",
        "items": matched[: parsed["max_rows"]],
        "truncated": truncated,
    }


def _ensure_schema(db: sqlite3.Connection) -> None:
    for statement in _SCHEMA:
        db.execute(statement)


def seed_playbooks(db_path: Path) -> dict[str, Any]:
    """Seed the four curated operational playbooks once (never overwrites)."""
    message = "Playbook store is unwritable"
    try:
        if not _validate_store_path(db_path, message=message):
            db_path.parent.mkdir(parents=True, exist_ok=True)
            _validate_store_path(db_path, message=message)
        seeded: list[str] = []
        skipped: list[str] = []
        with closing(sqlite3.connect(db_path, isolation_level=None, timeout=5.0)) as db:
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("PRAGMA synchronous=FULL")
            _ensure_schema(db)
            db.commit()
            with db:
                db.execute("BEGIN IMMEDIATE")
                for raw in seed_requests():
                    request = parse_playbook_record_request(
                        playbook_key=raw["playbook_key"],
                        title=raw["title"],
                        source_kind=raw["source_kind"],
                        summary=raw["summary"],
                        body_md=raw["body_md"],
                        evidence_ref=raw["evidence_ref"],
                        cause_codes=raw["cause_codes"],
                        status=raw["status"],
                        decided_by="human",
                    )
                    existing = db.execute(
                        "SELECT 1 FROM playbooks WHERE playbook_key = ? LIMIT 1",
                        (request["playbook_key"],),
                    ).fetchone()
                    if existing is not None:
                        skipped.append(request["playbook_key"])
                        continue
                    _insert(db, request)
                    seeded.append(request["playbook_key"])
        return {"status": "ok", "seeded": seeded, "skipped": skipped}
    except PlaybookStoreError:
        raise
    except PlaybookValidationError:
        raise PlaybookStoreError("source_error", message) from None
    except (OSError, sqlite3.Error, UnicodeError):
        raise PlaybookStoreError("source_error", message) from None


def _insert(db: sqlite3.Connection, request: dict[str, Any]) -> dict[str, Any]:
    revision = db.execute(
        "SELECT COALESCE(MAX(revision), 0) + 1 FROM playbooks WHERE playbook_key = ?",
        (request["playbook_key"],),
    ).fetchone()[0]
    recorded_at = now_utc_iso()
    row = {
        "playbook_key": request["playbook_key"],
        "revision": revision,
        "status": request["status"],
        "title": request["title"],
        "source_kind": request["source_kind"],
        "cause_codes": json.dumps(request["cause_codes"], ensure_ascii=False),
        "summary": request["summary"],
        "body_md": request["body_md"],
        "evidence_ref": request["evidence_ref"],
        "decided_by": request["decided_by"],
        "recorded_at": recorded_at,
    }
    db.execute(
        f"INSERT INTO playbooks ({_FIELDS}) VALUES (:playbook_key, :revision, "
        ":status, :title, :source_kind, :cause_codes, :summary, :body_md, "
        ":evidence_ref, :decided_by, :recorded_at)",
        row,
    )
    return {
        "playbook_key": row["playbook_key"],
        "revision": row["revision"],
        "status": row["status"],
        "title": row["title"],
        "source_kind": row["source_kind"],
        "cause_codes": request["cause_codes"],
        "summary": row["summary"],
        "evidence_ref": row["evidence_ref"],
        "decided_by": row["decided_by"],
        "recorded_at": row["recorded_at"],
    }


def record_playbook_revision(db_path: Path, request: dict[str, Any]) -> dict[str, Any]:
    """Append one validated playbook revision with atomic numbering."""
    message = "Playbook store is unwritable"
    try:
        if not _validate_store_path(db_path, message=message):
            db_path.parent.mkdir(parents=True, exist_ok=True)
            _validate_store_path(db_path, message=message)
        with closing(sqlite3.connect(db_path, isolation_level=None, timeout=5.0)) as db:
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("PRAGMA synchronous=FULL")
            _ensure_schema(db)
            db.commit()
            with db:
                db.execute("BEGIN IMMEDIATE")
                return _insert(db, request)
    except PlaybookStoreError:
        raise
    except (OSError, sqlite3.Error, UnicodeError, ValueError):
        raise PlaybookStoreError("source_error", message) from None
