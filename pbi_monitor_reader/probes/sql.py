"""Read-only probe for SQL Server `historico_magallanes` (Innova)."""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from . import classify_db_error, elapsed_ms, make_result, sanitize_message

DEFAULT_DATABASE = "historico_magallanes"
KNOWN_SERVERS = (
    "S056PMC004V72.olimpo.aquachile.com",
    "172.18.121.125",
    "172.20.121.125",
)
ODBC_DRIVERS = ("ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server")
CONNECT_TIMEOUT = 8
QUERY_TIMEOUT = 30
SAMPLE_TOP = 100

# (table, datetime column) freshness markers used by Innova operational tables.
INNOVA_FRESHNESS_TARGETS: tuple[tuple[str, str], ...] = (
    ("proc_packs", "regtime"),
    ("proc_packs", "prday"),
    ("proc_matxacts", "regtime"),
    ("proc_matxacts", "prday"),
    ("proc_packxacts", "regtime"),
    ("proc_packxacts", "prday"),
    ("grd_piecelog", "regtime"),
    ("proc_prperiods", "prday"),
)

_BLOCKED_KEYWORDS = {
    "INSERT",
    "UPDATE",
    "DELETE",
    "DROP",
    "ALTER",
    "CREATE",
    "TRUNCATE",
    "EXEC",
    "EXECUTE",
    "MERGE",
    "GRANT",
    "REVOKE",
    "DENY",
    "INTO",
    "BACKUP",
    "RESTORE",
    "DBCC",
    "SHUTDOWN",
    "KILL",
    "WAITFOR",
}


# ---------------------------------------------------------------------------
# Pure SQL helpers (guarded read-only, object extraction, CTE-safe wrapping)
# ---------------------------------------------------------------------------


def strip_sql_literals_and_comments(sql: str) -> str:
    """Return SQL with comments removed and string literals blanked out."""
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if ch == "-" and nxt == "-":
            j = sql.find("\n", i)
            if j == -1:
                break
            out.append(" ")
            i = j
        elif ch == "/" and nxt == "*":
            j = sql.find("*/", i + 2)
            if j == -1:
                break
            out.append(" ")
            i = j + 2
        elif ch == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            out.append(" ")
            i = min(j + 1, n)
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def is_read_only_sql(sql: Any) -> bool:
    """Accept only a single SELECT / WITH query; reject any DML or DDL."""
    if not isinstance(sql, str) or not sql.strip():
        return False
    cleaned = strip_sql_literals_and_comments(sql).strip()
    body = cleaned.rstrip(";").strip()
    if not body:
        return False
    if not re.match(r"^(SELECT|WITH)\b", body, re.IGNORECASE):
        return False
    if ";" in body:
        return False
    tokens = re.findall(r"[A-Za-z_@#$][A-Za-z0-9_@#$]*", body.upper())
    if any(token in _BLOCKED_KEYWORDS for token in tokens):
        return False
    return True


def _skip_ws(sql: str, i: int) -> int:
    n = len(sql)
    while i < n:
        if sql[i].isspace():
            i += 1
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j == -1 else j + 1
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = n if j == -1 else j + 2
        else:
            break
    return i


def _read_identifier(sql: str, i: int) -> tuple[str | None, int]:
    n = len(sql)
    if i >= n:
        return None, i
    ch = sql[i]
    if ch == "[":
        j = sql.find("]", i + 1)
        if j == -1:
            return None, i
        return sql[i + 1 : j], j + 1
    if ch == '"':
        j = sql.find('"', i + 1)
        if j == -1:
            return None, i
        return sql[i + 1 : j], j + 1
    match = re.match(r"[A-Za-z_#@][A-Za-z0-9_#@$]*", sql[i:])
    if not match:
        return None, i
    return match.group(0), i + len(match.group(0))


def _skip_balanced_parens(sql: str, i: int) -> int | None:
    """Given index of '(', return index after matching ')' or None."""
    if i >= len(sql) or sql[i] != "(":
        return None
    depth = 0
    j = i
    n = len(sql)
    while j < n:
        ch = sql[j]
        if ch == "'":
            j += 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            j += 1
            continue
        if ch == "[":
            k = sql.find("]", j + 1)
            if k == -1:
                return None
            j = k + 1
            continue
        if ch == "-" and sql.startswith("--", j):
            k = sql.find("\n", j)
            j = n if k == -1 else k + 1
            continue
        if ch == "/" and sql.startswith("/*", j):
            k = sql.find("*/", j + 2)
            j = n if k == -1 else k + 2
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return None


def _lstrip_comments(sql: str) -> str:
    """Drop leading whitespace and SQL comments, keeping the statement intact."""
    return sql[_skip_ws(sql, 0):]


def _extract_cte_names(sql: str) -> set[str]:
    """Return CTE names declared in a leading WITH clause (best effort)."""
    body = _lstrip_comments(sql.strip()).rstrip(";").strip()
    if not re.match(r"^WITH\b", body, re.IGNORECASE):
        return set()
    names: set[str] = set()
    i = _skip_ws(body, 4)
    depth = 0
    # Scan until the main statement starts; collect names of CTE identifiers.
    expect_name = True
    n = len(body)
    while i < n:
        i = _skip_ws(body, i)
        if i >= n:
            break
        ch = body[i]
        if ch == "(":
            end = _skip_balanced_parens(body, i)
            if end is None:
                break
            i = end
            continue
        if ch == ")" or ch == ",":
            i += 1
            expect_name = ch == ","
            continue
        name, nxt = _read_identifier(body, i)
        if name is None:
            i += 1
            continue
        if expect_name:
            names.add(name.casefold())
            expect_name = False
        i = nxt
        if depth == 0 and name.upper() == "SELECT":
            break
    return names


def split_cte(sql: str) -> tuple[str, str] | None:
    """Split `WITH cte AS (...) main SELECT` into (prefix, main_select)."""
    body = _lstrip_comments(sql.strip()).rstrip(";").strip()
    if not re.match(r"^WITH\b", body, re.IGNORECASE):
        return None
    i = _skip_ws(body, 4)
    n = len(body)
    while True:
        i = _skip_ws(body, i)
        name, i2 = _read_identifier(body, i)
        if name is None:
            return None
        if name.upper() == "XMLNAMESPACES":
            return None
        i = _skip_ws(body, i2)
        if i < n and body[i] == "(":
            end = _skip_balanced_parens(body, i)
            if end is None:
                return None
            i = _skip_ws(body, end)
        match = re.match(r"AS\b", body[i:], re.IGNORECASE)
        if not match:
            return None
        i = _skip_ws(body, i + match.end())
        for modifier in ("NOT", "MATERIALIZED"):
            m2 = re.match(rf"{modifier}\b", body[i:], re.IGNORECASE)
            if m2:
                i = _skip_ws(body, i + m2.end())
        if i >= n or body[i] != "(":
            return None
        end = _skip_balanced_parens(body, i)
        if end is None:
            return None
        i = _skip_ws(body, end)
        if i < n and body[i] == ",":
            i += 1
            continue
        break
    if not re.match(r"^SELECT\b", body[i:], re.IGNORECASE):
        return None
    return body[:i], body[i:]


def strip_top_level_order_by(sql: str) -> str:
    """Remove a trailing top-level ORDER BY clause (invalid inside a subquery)."""
    i = 0
    n = len(sql)
    depth = 0
    cut: int | None = None
    while i < n:
        ch = sql[i]
        if ch == "'":
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    break
                i += 1
            i += 1
            continue
        if ch == "[":
            k = sql.find("]", i + 1)
            i = n if k == -1 else k + 1
            continue
        if ch == "-" and sql.startswith("--", i):
            k = sql.find("\n", i)
            i = n if k == -1 else k + 1
            continue
        if ch == "/" and sql.startswith("/*", i):
            k = sql.find("*/", i + 2)
            i = n if k == -1 else k + 2
            continue
        if ch == "(":
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0 and ch.isalpha():
            match = re.match(r"[^\W\d]\w*", sql[i:], re.UNICODE)
            if match is None:
                i += 1
                continue
            word = match.group(0)
            if word.upper() == "ORDER":
                j = _skip_ws(sql, i + len(word))
                by = re.match(r"BY\b", sql[j:], re.IGNORECASE)
                if by:
                    cut = i
            i += len(word)
            continue
        i += 1
    if cut is not None:
        return sql[:cut].rstrip()
    return sql


def wrap_query(sql: str, top: int) -> str:
    """Wrap a SELECT/WITH statement as `SELECT TOP n * FROM (...) AS _probe`.

    CTE definitions are kept outside the derived table because SQL Server does
    not allow a WITH clause inside a subquery.
    """
    body = _lstrip_comments(sql.strip()).rstrip(";").strip()
    cte = split_cte(body)
    if cte is not None:
        prefix, main = cte
        main = strip_top_level_order_by(main)
        return f"{prefix}SELECT TOP {int(top)} * FROM (\n{main}\n) AS _probe"
    inner = strip_top_level_order_by(body)
    return f"SELECT TOP {int(top)} * FROM (\n{inner}\n) AS _probe"


_OBJECT_RE = re.compile(
    r"\b(?:FROM|JOIN)\s+"
    r"((?:\[[^\]]+\]|\"[^\"]+\"|[A-Za-z_][A-Za-z0-9_#$@]*)(?:\s*\.\s*(?:\[[^\]]+\]|\"[^\"]+\"|[A-Za-z_][A-Za-z0-9_#$@]*)){0,3})",
    re.IGNORECASE,
)


def extract_referenced_objects(sql: str, default_schema: str = "dbo") -> list[tuple[str, ...]]:
    """Return referenced tables/views parsed from FROM/JOIN clauses.

    Each entry is (schema, table) or (database, schema, table) with brackets removed.
    CTE names and table-valued function calls are skipped.
    """
    if not isinstance(sql, str) or not sql.strip():
        return []
    cleaned = strip_sql_literals_and_comments(sql)
    cte_names = {name.casefold() for name in _extract_cte_names(sql)}
    found: list[tuple[str, ...]] = []
    seen: set[tuple[str, ...]] = set()
    for match in _OBJECT_RE.finditer(cleaned):
        raw = match.group(1)
        # Skip if followed by '(' -> table-valued function.
        after = _skip_ws(cleaned, match.end())
        if after < len(cleaned) and cleaned[after] == "(":
            continue
        parts: list[str] = []
        for piece in re.split(r"\s*\.\s*", raw):
            piece = piece.strip()
            if piece.startswith("[") and piece.endswith("]"):
                piece = piece[1:-1]
            elif piece.startswith('"') and piece.endswith('"'):
                piece = piece[1:-1]
            if not piece:
                parts = []
                break
            parts.append(piece)
        if not parts or len(parts) > 3:
            continue
        if len(parts) == 1:
            if parts[0].casefold() in cte_names:
                continue
            if parts[0].startswith("@") or parts[0].startswith("#"):
                continue
            parts = [default_schema, parts[0]]
        elif len(parts) == 2 and parts[1].casefold() in cte_names and parts[0].casefold() == "dbo":
            continue
        key = tuple(p.casefold() for p in parts)
        if key in seen:
            continue
        seen.add(key)
        found.append(tuple(parts))
    return found


def quote_identifier(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


def column_name(entry: Any) -> str:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        for key in ("name", "column", "column_name"):
            value = entry.get(key)
            if isinstance(value, str) and value:
                return value
    return str(entry) if entry is not None else ""


def normalize_column(name: str) -> str:
    return " ".join(str(name).strip().split()).casefold()


def compare_columns(expected: Iterable[Any] | None, returned: Iterable[str]) -> dict[str, list[str]]:
    expected_list = [column_name(e) for e in (expected or []) if column_name(e)]
    returned_list = [str(c) for c in (returned or [])]
    returned_map: dict[str, list[str]] = {}
    for col in returned_list:
        returned_map.setdefault(normalize_column(col), []).append(col)
    expected_norm = {normalize_column(c) for c in expected_list}
    returned_norm = set(returned_map)
    missing = [c for c in expected_list if normalize_column(c) not in returned_norm]
    extra = [col for col in returned_list if normalize_column(col) not in expected_norm]
    matched = [c for c in expected_list if normalize_column(c) in returned_norm]
    return {"expected": expected_list, "returned": returned_list, "missing": missing, "extra": extra, "matched": matched}


# ---------------------------------------------------------------------------
# Freshness classification
# ---------------------------------------------------------------------------


def classify_date_freshness(max_date: _dt.datetime | _dt.date | None, *, reference_date: _dt.date | None = None) -> dict[str, Any]:
    ref = reference_date or _dt.date.today()
    if max_date is None:
        return {"state": "empty_or_unavailable", "age_days": None, "status": "warn", "error_class": "stale_data"}
    value_date = max_date.date() if isinstance(max_date, _dt.datetime) else max_date
    delta = (ref - value_date).days
    if delta < 0:
        return {"state": "future_marker", "age_days": delta, "status": "warn", "error_class": "bad_values"}
    if delta <= 2:
        state, status = "fresh", "ok"
    elif delta <= 7:
        state, status = "stale_warning", "warn"
    else:
        state, status = "stale_critical", "fail"
    return {
        "state": state,
        "age_days": delta,
        "status": status,
        "error_class": None if status == "ok" else "stale_data",
    }


def classify_calmonth_freshness(marker: Any, *, reference_date: _dt.date | None = None) -> dict[str, Any]:
    ref = reference_date or _dt.date.today()
    text = str(marker).strip() if marker is not None else ""
    if not re.fullmatch(r"\d{6}", text):
        return {"state": "empty_or_unavailable", "age_days": None, "status": "warn", "error_class": "stale_data"}
    year, month = int(text[:4]), int(text[4:])
    if not (2000 <= year <= 2100 and 1 <= month <= 12):
        return {"state": "empty_or_unavailable", "age_days": None, "status": "warn", "error_class": "stale_data"}
    delta_months = (ref.year * 12 + ref.month) - (year * 12 + month)
    if delta_months < 0:
        return {"state": "future_marker", "age_days": 0, "status": "warn", "error_class": "bad_values"}
    first = _dt.date(year, month, 1)
    age_days = (ref - first).days
    if delta_months <= 1:
        state, status = "fresh", "ok"
    elif delta_months == 2:
        state, status = "stale_warning", "warn"
    else:
        state, status = "stale_critical", "fail"
    return {
        "state": state,
        "age_days": age_days,
        "status": status,
        "error_class": None if status == "ok" else "stale_data",
    }


def _iso_value(value: Any) -> Any:
    if isinstance(value, (_dt.datetime, _dt.date)):
        return value.isoformat()
    if value is None or isinstance(value, (int, float, str, bool)):
        return value
    return str(value)


# ---------------------------------------------------------------------------
# Optional read-only Innova KG / incident memory evidence
# ---------------------------------------------------------------------------


def innova_evidence_refs() -> dict[str, Any]:
    """Read local Innova KG snapshot metadata and incident memory counts read-only."""
    evidence: dict[str, Any] = {}
    home = Path.home()
    current = home / ".innova-mcp" / "graph" / "current.json"
    if current.is_file():
        try:
            data = json.loads(current.read_text(encoding="utf-8"))
            evidence["knowledge_graph"] = {
                "builder_version": data.get("builder_version"),
                "built_at": data.get("built_at"),
                "file": data.get("file"),
                "schema_version": data.get("schema_version"),
            }
        except (OSError, ValueError):
            evidence["knowledge_graph"] = {"available": False}
    memory_db = home / ".innova-mcp" / "memory" / "incident_memory.db"
    if memory_db.is_file():
        try:
            uri = memory_db.as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=3)
            try:
                row = conn.execute(
                    "SELECT COUNT(*), MAX(recorded_at) FROM incident_case_revisions"
                ).fetchone()
            finally:
                conn.close()
            evidence["incident_memory"] = {
                "available": True,
                "revisions": int(row[0] or 0) if row else 0,
                "latest_recorded_at": row[1] if row else None,
            }
        except (sqlite3.Error, OSError):
            evidence["incident_memory"] = {"available": False}
    return evidence


# ---------------------------------------------------------------------------
# Database connection / checks
# ---------------------------------------------------------------------------


class ProbeConnectionError(RuntimeError):
    """Wrapper carrying a classified ODBC failure."""

    def __init__(self, error_class: str, message: str) -> None:
        super().__init__(message)
        self.error_class = error_class
        self.message = message


def resolve_driver(drivers: Iterable[str] | None = None) -> str | None:
    available = list(drivers if drivers is not None else _default_odbc_drivers())
    for driver in ODBC_DRIVERS:
        if driver in available:
            return driver
    return None


def _default_odbc_drivers() -> list[str]:
    try:
        import pyodbc  # type: ignore

        return list(pyodbc.drivers())
    except Exception:
        return []


def connection_string(server: str, database: str, driver: str) -> str:
    return (
        f"DRIVER={{{driver}}};SERVER={server};DATABASE={database};"
        "Trusted_Connection=yes;TrustServerCertificate=yes;ApplicationIntent=ReadOnly;"
    )


def connect(
    server: str,
    database: str = DEFAULT_DATABASE,
    *,
    driver: str | None = None,
    connect_timeout: int = CONNECT_TIMEOUT,
    query_timeout: int = QUERY_TIMEOUT,
    connect_fn: Callable[..., Any] | None = None,
):
    chosen = driver or resolve_driver()
    if not chosen:
        raise ProbeConnectionError("connectivity", "No supported SQL Server ODBC driver (17 or 18) is installed")
    if connect_fn is None:
        import pyodbc  # type: ignore

        connect_fn = pyodbc.connect
    try:
        conn = connect_fn(
            connection_string(server, database, chosen),
            timeout=connect_timeout,
            autocommit=True,
        )
        conn.timeout = query_timeout
        return conn
    except Exception as exc:
        error_class, message = classify_db_error(exc)
        raise ProbeConnectionError(error_class, message) from None


_IDENTITY_SQL = (
    "SELECT @@SERVERNAME, DB_NAME(), "
    "(SELECT create_date FROM sys.databases WHERE name = DB_NAME()), "
    "CONVERT(varchar(128), SERVERPROPERTY('MachineName')), "
    "CONVERT(varchar(128), SERVERPROPERTY('InstanceName')), "
    "CONVERT(varchar(64), SERVERPROPERTY('ProductVersion'))"
)


def fetch_identity(conn) -> dict[str, Any]:
    cur = conn.cursor()
    cur.execute(_IDENTITY_SQL)
    row = cur.fetchone()
    values = list(row) if row else [None] * 6
    server_name, db_name, create_date, machine, instance, product_version = values
    create_iso = create_date.isoformat() if hasattr(create_date, "isoformat") else create_date
    identity = {
        "server_name": server_name,
        "db_name": db_name,
        "db_create_date": create_iso,
        "machine_name": machine,
        "instance_name": instance,
        "product_version": product_version,
    }
    identity["instance_key"] = f"{server_name}|{create_iso}"
    return identity


def _execute_query(sql: str, database: str = DEFAULT_DATABASE, *, server: str | None = None):
    return connect(server or KNOWN_SERVERS[0], database)


def table_object_exists(cur, parts: tuple[str, ...]) -> dict[str, Any]:
    """Check object existence via INFORMATION_SCHEMA.TABLES."""
    if len(parts) == 3:
        database, schema, table = parts
        query = (
            f"SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE FROM {quote_identifier(database)}.INFORMATION_SCHEMA.TABLES "
            "WHERE UPPER(TABLE_NAME) = UPPER(?) AND UPPER(TABLE_SCHEMA) = UPPER(?)"
        )
        cur.execute(query, table, schema)
    elif len(parts) == 2:
        schema, table = parts
        cur.execute(
            "SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE FROM INFORMATION_SCHEMA.TABLES "
            "WHERE UPPER(TABLE_NAME) = UPPER(?) AND UPPER(TABLE_SCHEMA) = UPPER(?)",
            table,
            schema,
        )
    else:
        table = parts[0]
        cur.execute(
            "SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE FROM INFORMATION_SCHEMA.TABLES "
            "WHERE UPPER(TABLE_NAME) = UPPER(?)",
            table,
        )
    rows = cur.fetchall()
    if rows:
        return {"exists": True, "matched": [f"{r[0]}.{r[1]} ({r[2]})" for r in rows]}
    # Probe whether the object exists under any schema as a hint.
    hint_cur = cur
    try:
        hint_cur.execute(
            "SELECT TABLE_SCHEMA, TABLE_NAME FROM INFORMATION_SCHEMA.TABLES WHERE UPPER(TABLE_NAME) = UPPER(?)",
            parts[-1],
        )
        hints = [f"{r[0]}.{r[1]}" for r in hint_cur.fetchall()]
    except Exception:
        hints = []
    return {"exists": False, "matched": [], "same_name_other_schema": hints}


def _freshness_query(cur, table: str, column: str, now: _dt.datetime | None = None) -> dict[str, Any]:
    """Read freshness marker for one Innova table column, isolating future rows."""
    now = now or _dt.datetime.now()
    qualified = f"{quote_identifier('dbo')}.{quote_identifier(table)}"
    col = quote_identifier(column)
    cur.execute(f"SELECT MAX({col}) FROM {qualified}")
    row = cur.fetchone()
    max_value = row[0] if row else None
    future_rows = 0
    future_max = None
    effective_max = max_value
    if isinstance(max_value, _dt.datetime) and max_value > now:
        future_max = max_value
        cur.execute(f"SELECT COUNT_BIG(*) FROM {qualified} WHERE {col} > GETDATE()")
        count_row = cur.fetchone()
        future_rows = int(count_row[0]) if count_row and count_row[0] is not None else 0
        cur.execute(f"SELECT MAX({col}) FROM {qualified} WHERE {col} <= GETDATE()")
        eff_row = cur.fetchone()
        effective_max = eff_row[0] if eff_row else None
    elif isinstance(max_value, _dt.datetime):
        # Nothing future: effective max equals overall max.
        effective_max = max_value
    return {
        "max_value": _iso_value(max_value),
        "effective_max": _iso_value(effective_max),
        "future_rows": future_rows,
        "future_max": _iso_value(future_max),
    }


def _freshness_results(
    cur,
    *,
    dataset_id: str,
    model_table: str,
    kind: str,
    target: str,
    now: _dt.datetime | None = None,
    reference_date: _dt.date | None = None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    ref = reference_date or (now.date() if now else _dt.date.today())
    for table, column in INNOVA_FRESHNESS_TARGETS:
        started = time.monotonic()
        check = f"freshness:{table}.{column}"
        try:
            data = _freshness_query(cur, table, column, now=now)
        except Exception as exc:
            error_class, message = classify_db_error(exc)
            results.append(
                make_result(
                    dataset_id=dataset_id,
                    model_table=model_table,
                    kind=kind,
                    target=target,
                    check=check,
                    status="fail",
                    error_class=error_class,
                    message=f"Freshness marker {table}.{column} unavailable: {message}",
                    evidence={"table": table, "column": column},
                    latency_ms=elapsed_ms(started),
                )
            )
            continue
        effective_raw = data["effective_max"]
        effective_dt: _dt.datetime | None = None
        if isinstance(effective_raw, str):
            try:
                effective_dt = _dt.datetime.fromisoformat(effective_raw)
            except ValueError:
                effective_dt = None
        state = classify_date_freshness(effective_dt, reference_date=ref)
        future_rows = int(data["future_rows"] or 0)
        message = f"{table}.{column}: state={state['state']} age_days={state['age_days']}"
        if future_rows:
            message += f" ({future_rows} future-dated row(s) ignored for freshness)"
        evidence = {
            "table": table,
            "column": column,
            "max_value": data["max_value"],
            "effective_max": data["effective_max"],
            "future_rows": future_rows,
            "future_max": data["future_max"],
            "age_days": state["age_days"],
            "state": state["state"],
            "fresh_threshold_days": 2,
            "warning_threshold_days": 7,
        }
        results.append(
            make_result(
                dataset_id=dataset_id,
                model_table=model_table,
                kind=kind,
                target=target,
                check=check,
                status=state["status"],
                error_class=state["error_class"],
                message=message,
                evidence=evidence,
                latency_ms=elapsed_ms(started),
            )
        )
        if future_rows:
            results.append(
                make_result(
                    dataset_id=dataset_id,
                    model_table=model_table,
                    kind=kind,
                    target=target,
                    check=f"future_dated_rows:{table}.{column}",
                    status="warn",
                    error_class="bad_values",
                    message=(
                        f"{table}.{column} contains {future_rows} future-dated row(s), "
                        f"max {data['future_max']}; excluded from freshness evaluation"
                    ),
                    evidence={
                        "table": table,
                        "column": column,
                        "future_rows": future_rows,
                        "future_max": data["future_max"],
                        "max_value": data["max_value"],
                        "effective_max": data["effective_max"],
                    },
                    latency_ms=elapsed_ms(started),
                )
            )
    return results


def instance_equivalence_result(
    *,
    dataset_id: str,
    database: str,
    identities: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Compare installed server addresses' (@@SERVERNAME, create_date) identity."""
    if len(identities) < 2:
        return None
    started = time.monotonic()
    reachable = {srv: info for srv, info in identities.items() if info.get("reachable")}
    reachable_keys = {info.get("instance_key") for info in reachable.values() if info.get("instance_key")}
    unreachable = sorted(srv for srv, info in identities.items() if not info.get("reachable"))
    evidence = {
        "database": database,
        "servers": {
            srv: {
                "reachable": bool(info.get("reachable")),
                "server_name": info.get("server_name"),
                "db_create_date": info.get("db_create_date"),
                "machine_name": info.get("machine_name"),
                "instance_key": info.get("instance_key"),
                "error_class": info.get("error_class"),
            }
            for srv, info in sorted(identities.items())
        },
        "distinct_instance_keys": sorted(k for k in reachable_keys if k),
        "unreachable_servers": unreachable,
    }
    if len(reachable_keys) > 1:
        return make_result(
            dataset_id=dataset_id,
            model_table="__servers__",
            kind="sql",
            target=f"{database} across {len(identities)} server addresses",
            check="instance_equivalence",
            status="fail",
            error_class="unknown",
            message="Server addresses point to different SQL Server instances",
            evidence=evidence,
            latency_ms=elapsed_ms(started),
        )
    if unreachable or len(reachable_keys) == 0:
        return make_result(
            dataset_id=dataset_id,
            model_table="__servers__",
            kind="sql",
            target=f"{database} across {len(identities)} server addresses",
            check="instance_equivalence",
            status="warn",
            error_class="connectivity",
            message=(
                f"Reachable addresses resolve to one instance, but {len(unreachable)} address(es) "
                "could not be reached"
                if reachable_keys
                else "No SQL Server address could be reached"
            ),
            evidence=evidence,
            latency_ms=elapsed_ms(started),
        )
    return make_result(
        dataset_id=dataset_id,
        model_table="__servers__",
        kind="sql",
        target=f"{database} across {len(identities)} server addresses",
        check="instance_equivalence",
        status="ok",
        error_class=None,
        message="All server addresses resolve to the same SQL Server instance",
        evidence=evidence,
        latency_ms=elapsed_ms(started),
    )


def probe_source(
    source: dict[str, Any],
    dataset_id: str,
    *,
    context: dict[str, Any] | None = None,
    connect_fn: Callable[..., Any] | None = None,
    driver: str | None = None,
    reference_date: _dt.date | None = None,
    now: _dt.datetime | None = None,
) -> list[dict[str, Any]]:
    """Probe one SQL source configuration and return result dicts."""
    context = context if context is not None else {}
    model_table = str(source.get("model_table") or "")
    kind = str(source.get("kind") or "sql")
    server = str(source.get("server") or KNOWN_SERVERS[0]).strip()
    database = str(source.get("database") or DEFAULT_DATABASE).strip()
    target = f"{server}/{database}"
    native_query = str(source.get("native_query") or "").strip()
    expected_columns = source.get("columns") or []
    results: list[dict[str, Any]] = []
    started = time.monotonic()

    # 1. Connectivity + login + instance identity.
    try:
        conn = connect(server, database, driver=driver, connect_fn=connect_fn)
    except ProbeConnectionError as exc:
        results.append(
            make_result(
                dataset_id=dataset_id,
                model_table=model_table,
                kind=kind,
                target=target,
                check="connectivity",
                status="fail",
                error_class=exc.error_class,
                message=f"Connection to {target} failed: {exc.message}",
                evidence={"server": server, "database": database},
                latency_ms=elapsed_ms(started),
            )
        )
        context.setdefault("sql_identities", {})[server] = {
            "reachable": False,
            "error_class": exc.error_class,
        }
        return results

    identity: dict[str, Any] = {}
    try:
        try:
            identity = fetch_identity(conn)
        except Exception as exc:
            error_class, message = classify_db_error(exc)
            results.append(
                make_result(
                    dataset_id=dataset_id,
                    model_table=model_table,
                    kind=kind,
                    target=target,
                    check="connectivity",
                    status="fail",
                    error_class=error_class,
                    message=f"Connected to {target} but identity check failed: {message}",
                    evidence={"server": server, "database": database},
                    latency_ms=elapsed_ms(started),
                )
            )
            return results
        driver_used = driver or resolve_driver() or "unknown"
        results.append(
            make_result(
                dataset_id=dataset_id,
                model_table=model_table,
                kind=kind,
                target=target,
                check="connectivity",
                status="ok",
                error_class=None,
                message=f"Connected read-only to {identity.get('server_name')} database {identity.get('db_name')}",
                evidence={"server": server, "database": database, "driver": driver_used, **identity},
                latency_ms=elapsed_ms(started),
            )
        )
        results.append(
            make_result(
                dataset_id=dataset_id,
                model_table=model_table,
                kind=kind,
                target=target,
                check="instance_identity",
                status="ok",
                error_class=None,
                message=(
                    f"Instance {identity.get('server_name')} ({identity.get('machine_name')}), "
                    f"database create_date {identity.get('db_create_date')}"
                ),
                evidence=identity,
                latency_ms=elapsed_ms(started),
            )
        )
        context.setdefault("sql_identities", {})[server] = {"reachable": True, **identity}
    except Exception as exc:
        error_class, message = classify_db_error(exc)
        results.append(
            make_result(
                dataset_id=dataset_id,
                model_table=model_table,
                kind=kind,
                target=target,
                check="connectivity",
                status="fail",
                error_class=error_class,
                message=f"SQL identity probe failed: {message}",
                latency_ms=elapsed_ms(started),
            )
        )
        try:
            conn.close()
        except Exception:
            pass
        return results

    try:
        cur = conn.cursor()
        missing_object = False
        # 2. Read-only guard + referenced object existence.
        if native_query:
            if not is_read_only_sql(native_query):
                results.append(
                    make_result(
                        dataset_id=dataset_id,
                        model_table=model_table,
                        kind=kind,
                        target=target,
                        check="native_query_guard",
                        status="fail",
                        error_class="unknown",
                        message="Native query rejected: only a single read-only SELECT/WITH statement is allowed",
                        evidence={"query_preview": sanitize_message(native_query, 160)},
                        latency_ms=elapsed_ms(started),
                    )
                )
                return results
            objects = extract_referenced_objects(native_query)
            for parts in objects[:25]:
                object_started = time.monotonic()
                qualified = ".".join(parts)
                check = f"object:{qualified}"
                try:
                    exists = table_object_exists(cur, parts)
                except Exception as exc:
                    error_class, message = classify_db_error(exc)
                    results.append(
                        make_result(
                            dataset_id=dataset_id,
                            model_table=model_table,
                            kind=kind,
                            target=target,
                            check=check,
                            status="fail",
                            error_class=error_class,
                            message=f"Object existence check failed for {qualified}: {message}",
                            latency_ms=elapsed_ms(object_started),
                        )
                    )
                    continue
                if exists.get("exists"):
                    matched = exists.get("matched") or []
                    results.append(
                        make_result(
                            dataset_id=dataset_id,
                            model_table=model_table,
                            kind=kind,
                            target=target,
                            check=check,
                            status="ok",
                            error_class=None,
                            message=f"{qualified} exists ({', '.join(matched)})",
                            evidence={"object": qualified, "matched": matched},
                            latency_ms=elapsed_ms(object_started),
                        )
                    )
                else:
                    missing_object = True
                    results.append(
                        make_result(
                            dataset_id=dataset_id,
                            model_table=model_table,
                            kind=kind,
                            target=target,
                            check=check,
                            status="fail",
                            error_class="object_missing",
                            message=f"Referenced object {qualified} was not found in {database}",
                            evidence={
                                "object": qualified,
                                "same_name_other_schema": exists.get("same_name_other_schema") or [],
                            },
                            latency_ms=elapsed_ms(object_started),
                        )
                    )

            if not missing_object:
                # 3. Schema validation with TOP 0 wrapper (CTE-safe).
                schema_started = time.monotonic()
                schema_columns: list[str] = []
                schema_ok = False
                try:
                    wrapped = wrap_query(native_query, 0)
                    cur.execute(wrapped)
                    schema_columns = [d[0] for d in (cur.description or [])]
                    schema_ok = True
                    results.append(
                        make_result(
                            dataset_id=dataset_id,
                            model_table=model_table,
                            kind=kind,
                            target=target,
                            check="schema",
                            status="ok",
                            error_class=None,
                            message=f"Native query compiled; {len(schema_columns)} column(s) returned",
                            evidence={"returned_columns": schema_columns, "cte_query": wrap_query(native_query, 0).lstrip().upper().startswith("WITH")},
                            latency_ms=elapsed_ms(schema_started),
                        )
                    )
                except Exception as exc:
                    error_class, message = classify_db_error(exc)
                    results.append(
                        make_result(
                            dataset_id=dataset_id,
                            model_table=model_table,
                            kind=kind,
                            target=target,
                            check="schema",
                            status="fail",
                            error_class=error_class,
                            message=f"Native query schema validation failed: {message}",
                            evidence={"query_preview": sanitize_message(native_query, 200)},
                            latency_ms=elapsed_ms(schema_started),
                        )
                    )
                # Column comparison (only when schema is known).
                if schema_ok:
                    col_started = time.monotonic()
                    expected_list = [column_name(c) for c in expected_columns if column_name(c)] if isinstance(expected_columns, list) else []
                    if not expected_list:
                        results.append(
                            make_result(
                                dataset_id=dataset_id,
                                model_table=model_table,
                                kind=kind,
                                target=target,
                                check="columns",
                                status="skipped",
                                error_class=None,
                                message="No expected columns in inventory to compare",
                                evidence={"returned_columns": schema_columns},
                                latency_ms=elapsed_ms(col_started),
                            )
                        )
                    else:
                        diff = compare_columns(expected_list, schema_columns)
                        if diff["missing"]:
                            results.append(
                                make_result(
                                    dataset_id=dataset_id,
                                    model_table=model_table,
                                    kind=kind,
                                    target=target,
                                    check="columns",
                                    status="fail",
                                    error_class="column_mismatch",
                                    message=f"Expected column(s) missing from native query: {', '.join(diff['missing'])}",
                                    evidence=diff,
                                    latency_ms=elapsed_ms(col_started),
                                )
                            )
                        elif diff["extra"]:
                            results.append(
                                make_result(
                                    dataset_id=dataset_id,
                                    model_table=model_table,
                                    kind=kind,
                                    target=target,
                                    check="columns",
                                    status="ok",
                                    error_class=None,
                                    message="Expected columns present; native query has extra source columns",
                                    evidence=diff,
                                    latency_ms=elapsed_ms(col_started),
                                )
                            )
                        else:
                            results.append(
                                make_result(
                                    dataset_id=dataset_id,
                                    model_table=model_table,
                                    kind=kind,
                                    target=target,
                                    check="columns",
                                    status="ok",
                                    error_class=None,
                                    message="Native query columns match expected columns",
                                    evidence=diff,
                                    latency_ms=elapsed_ms(col_started),
                                )
                            )
                # 4. Capped TOP 100 sample check.
                sample_started = time.monotonic()
                try:
                    cur.execute(wrap_query(native_query, SAMPLE_TOP))
                    rows = cur.fetchmany(SAMPLE_TOP)
                    row_count = len(rows)
                    status = "ok" if row_count > 0 else "warn"
                    results.append(
                        make_result(
                            dataset_id=dataset_id,
                            model_table=model_table,
                            kind=kind,
                            target=target,
                            check="sample",
                            status=status,
                            error_class=None,
                            message=(
                                f"Sample query returned {row_count} row(s)"
                                if row_count
                                else "Sample query executed but returned 0 rows"
                            ),
                            evidence={
                                "row_count": row_count,
                                "top": SAMPLE_TOP,
                                "columns": [d[0] for d in (cur.description or [])],
                            },
                            latency_ms=elapsed_ms(sample_started),
                        )
                    )
                except Exception as exc:
                    error_class, message = classify_db_error(exc)
                    results.append(
                        make_result(
                            dataset_id=dataset_id,
                            model_table=model_table,
                            kind=kind,
                            target=target,
                            check="sample",
                            status="fail",
                            error_class=error_class,
                            message=f"Sample query failed: {message}",
                            latency_ms=elapsed_ms(sample_started),
                        )
                    )

        # 5. Innova freshness checks (once per server/database per dataset run).
        if database.casefold() == DEFAULT_DATABASE.casefold():
            freshness_key = f"{server.casefold()}/{database.casefold()}"
            done = context.setdefault("sql_freshness_done", set())
            if freshness_key not in done:
                freshness_results = _freshness_results(
                    cur,
                    dataset_id=dataset_id,
                    model_table=model_table,
                    kind=kind,
                    target=target,
                    now=now,
                    reference_date=reference_date,
                )
                refs = innova_evidence_refs()
                if refs and freshness_results:
                    freshness_results[0]["evidence"]["innova_evidence"] = refs
                results.extend(freshness_results)
                done.add(freshness_key)
    except Exception as exc:
        error_class, message = classify_db_error(exc)
        results.append(
            make_result(
                dataset_id=dataset_id,
                model_table=model_table,
                kind=kind,
                target=target,
                check="probe",
                status="fail",
                error_class=error_class,
                message=f"Unexpected SQL probe error: {message}",
                latency_ms=elapsed_ms(started),
            )
        )
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return results
