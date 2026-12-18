"""Unit tests for SQL Server historico_magallanes probes."""

from __future__ import annotations

import datetime as dt

from pbi_monitor_reader.probes import classify_db_error
from pbi_monitor_reader.probes import sql


def test_is_read_only_sql_accepts_select_and_with():
    assert sql.is_read_only_sql("SELECT a FROM dbo.t")
    assert sql.is_read_only_sql("WITH cte AS (SELECT 1 AS a) SELECT a FROM cte")
    assert sql.is_read_only_sql("-- comment\nSELECT 'delete from t' AS x;")
    assert not sql.is_read_only_sql("SELECT 1; DROP TABLE t")
    assert not sql.is_read_only_sql("DELETE FROM t")
    assert not sql.is_read_only_sql("EXEC sp_who")
    assert not sql.is_read_only_sql("SELECT * INTO new_table FROM t")
    assert not sql.is_read_only_sql("UPDATE t SET a = 1")
    assert not sql.is_read_only_sql("CREATE VIEW v AS SELECT 1")
    assert not sql.is_read_only_sql("")
    assert not sql.is_read_only_sql(None)  # type: ignore[arg-type]


def test_extract_referenced_objects_handles_schemas_brackets_and_aliases():
    query = """
    WITH base AS (SELECT * FROM [dbo].[proc_packs])
    SELECT b.id, x.[name]
    FROM base b
    JOIN [dbo].[proc_matxacts] m ON m.id = b.id
    LEFT JOIN dbo.grd_piecelog g ON g.id = b.id
    CROSS APPLY OPENROWSET(BULK 'x') AS o
    WHERE EXISTS (SELECT 1 FROM otherdb.dbo.extra e)
    """
    objs = sql.extract_referenced_objects(query)
    keys = {".".join(o).casefold() for o in objs}
    assert "dbo.proc_packs" in keys
    assert "dbo.proc_matxacts" in keys
    assert "dbo.grd_piecelog" in keys
    assert "otherdb.dbo.extra" in keys
    assert "base" not in keys
    assert not any("openrowset" in k for k in keys)


def test_wrap_query_simple_and_with_order_by():
    wrapped = sql.wrap_query("SELECT a, b FROM dbo.t ORDER BY a DESC;", 0)
    assert "TOP 0" in wrapped
    assert "_probe" in wrapped
    assert "ORDER BY" not in wrapped
    sample = sql.wrap_query("SELECT a FROM dbo.t", 100)
    assert "TOP 100" in sample


def test_wrap_query_keeps_cte_prefix_outside_subquery():
    query = """
    WITH cte1 AS (
        SELECT id, MAX(regtime) AS last_time FROM dbo.proc_packs GROUP BY id
    ), cte2 (id, last_time) AS (
        SELECT id, last_time FROM cte1 WHERE last_time IS NOT NULL
    )
    SELECT * FROM cte2 ORDER BY id
    """
    wrapped = sql.wrap_query(query, 100)
    upper = wrapped.upper()
    assert upper.startswith("WITH CTE1 AS")
    assert "SELECT TOP 100 * FROM (" in wrapped
    assert ") AS _PROBE" in wrapped.upper()
    assert "ORDER BY" not in wrapped
    # CTE must not be placed inside the derived table.
    assert upper.index("SELECT TOP 100") > upper.index("CTE2")


def test_wrap_query_handles_leading_comments_before_cte():
    query = "-- header comment\n/* block */\nWITH cte AS (SELECT 1 AS a) SELECT a FROM cte"
    wrapped = sql.wrap_query(query, 0)
    assert wrapped.startswith("WITH cte AS")
    assert "SELECT TOP 0 * FROM (" in wrapped


def test_compare_columns_case_insensitive_and_missing_extra():
    diff = sql.compare_columns(
        ["ID", {"name": "prday"}, "MissingCol"],
        ["id", "PRDAY", "extra_col"],
    )
    assert diff["missing"] == ["MissingCol"]
    assert diff["extra"] == ["extra_col"]
    assert diff["matched"] == ["ID", "prday"]


def test_freshness_thresholds_and_future_marker():
    ref = dt.date(2026, 12, 18)
    fresh = sql.classify_date_freshness(dt.datetime(2026, 12, 17, 10, 0), reference_date=ref)
    assert fresh["state"] == "fresh" and fresh["status"] == "ok" and fresh["age_days"] == 1
    warn = sql.classify_date_freshness(dt.datetime(2026, 12, 14), reference_date=ref)
    assert warn["state"] == "stale_warning" and warn["status"] == "warn" and warn["error_class"] == "stale_data"
    fail = sql.classify_date_freshness(dt.datetime(2026, 11, 18), reference_date=ref)
    assert fail["state"] == "stale_critical" and fail["status"] == "fail" and fail["error_class"] == "stale_data"
    future = sql.classify_date_freshness(dt.datetime(2026, 12, 23), reference_date=ref)
    assert future["state"] == "future_marker" and future["error_class"] == "bad_values"
    empty = sql.classify_date_freshness(None, reference_date=ref)
    assert empty["state"] == "empty_or_unavailable" and empty["error_class"] == "stale_data"


class _FakeCursor:
    def __init__(self, responses):
        self.responses = list(responses)
        self.executed = []
        self.description = None

    def execute(self, query, *params):
        self.executed.append((query, params))
        self._last = self.responses.pop(0)

    def fetchone(self):
        return self._last[0]

    def fetchall(self):
        return self._last


def test_freshness_query_separates_future_rows(monkeypatch):
    now = dt.datetime(2026, 12, 18, 12, 0)
    cur = _FakeCursor(
        [
            [(dt.datetime(2026, 12, 23, 15, 1, 14),)],
            [(1,)],
            [(dt.datetime(2026, 12, 16, 10, 37, 52),)],
        ]
    )
    data = sql._freshness_query(cur, "proc_matxacts", "regtime", now=now)
    assert data["max_value"] == "2026-12-23T15:01:14"
    assert data["future_rows"] == 1
    assert data["future_max"] == "2026-12-23T15:01:14"
    assert data["effective_max"] == "2026-12-16T10:37:52"
    assert any("WHERE [regtime] > GETDATE()" in q for q, _ in cur.executed)


def test_freshness_results_flags_future_separately(monkeypatch):
    now = dt.datetime(2026, 12, 18, 12, 0)
    ref = dt.date(2026, 12, 18)
    # 8 freshness targets, first has future rows.
    responses = [
        # proc_packs.regtime: non-future fresh
        [(dt.datetime(2026, 12, 17, 10, 0),)],
        # proc_packs.prday
        [(dt.datetime(2026, 12, 17, 0, 0),)],
        # proc_matxacts.regtime: future date
        [(dt.datetime(2026, 12, 23, 15, 0),)], [(1,)], [(dt.datetime(2026, 12, 16, 10, 0),)],
        # proc_matxacts.prday
        [(dt.datetime(2026, 12, 16, 0, 0),)],
        # proc_packxacts.regtime
        [(dt.datetime(2026, 12, 23, 15, 0),)], [(2,)], [(dt.datetime(2026, 12, 17, 9, 0),)],
        # proc_packxacts.prday
        [(dt.datetime(2026, 12, 17, 0, 0),)],
        # grd_piecelog.regtime
        [(dt.datetime(2026, 12, 16, 9, 0),)],
        # proc_prperiods.prday
        [(dt.datetime(2026, 12, 18, 0, 0),)],
    ]
    cur = _FakeCursor(responses)
    results = sql._freshness_results(
        cur,
        dataset_id="ds1",
        model_table="Fact",
        kind="sql",
        target="srv/historico_magallanes",
        now=now,
        reference_date=ref,
    )
    by_check = {r["check"]: r for r in results}
    assert by_check["freshness:proc_packs.regtime"]["status"] == "ok"
    assert by_check["freshness:proc_matxacts.regtime"]["evidence"]["future_rows"] == 1
    assert by_check["freshness:proc_matxacts.regtime"]["evidence"]["effective_max"] == "2026-12-16T10:00:00"
    future_check = by_check["future_dated_rows:proc_matxacts.regtime"]
    assert future_check["status"] == "warn"
    assert future_check["error_class"] == "bad_values"
    assert future_check["evidence"]["future_rows"] == 1
    assert "future_dated_rows:proc_packxacts.regtime" in by_check
    assert len(results) == 10  # 8 freshness + 2 future markers


def test_instance_equivalence():
    identities = {
        "a": {"reachable": True, "server_name": "S056PMC004V72", "db_create_date": "2022-12-11T09:32:22", "machine_name": "M", "instance_key": "S056PMC004V72|2022-12-11T09:32:22"},
        "b": {"reachable": True, "server_name": "S056PMC004V72", "db_create_date": "2022-12-11T09:32:22", "machine_name": "M", "instance_key": "S056PMC004V72|2022-12-11T09:32:22"},
    }
    ok = sql.instance_equivalence_result(dataset_id="d", database="historico_magallanes", identities=identities)
    assert ok is not None and ok["status"] == "ok" and ok["error_class"] is None

    partial = dict(identities, c={"reachable": False, "error_class": "connectivity"})
    warn = sql.instance_equivalence_result(dataset_id="d", database="historico_magallanes", identities=partial)
    assert warn is not None and warn["status"] == "warn" and warn["error_class"] == "connectivity"

    diff = dict(identities, b=dict(identities["b"], instance_key="OTHER|2020-01-01", server_name="OTHER"))
    fail = sql.instance_equivalence_result(dataset_id="d", database="historico_magallanes", identities=diff)
    assert fail is not None and fail["status"] == "fail"


def test_classify_db_errors():
    assert classify_db_error(Exception("Invalid object name 'dbo.x'"))[0] == "object_missing"
    assert classify_db_error(Exception("Invalid column name 'foo'."))[0] == "column_mismatch"
    assert classify_db_error(Exception("Login failed for user 'x'. (18456)"))[0] == "auth"
    exc = Exception("('08001', '[08001] Could not open a connection to SQL Server')")
    exc.args = ("08001", str(exc))
    assert classify_db_error(exc)[0] == "connectivity"
    timeout_exc = Exception("HYT00 query timeout expired")
    timeout_exc.args = ("HYT00", "query timeout expired")
    assert classify_db_error(timeout_exc)[0] == "timeout"
    assert classify_db_error(Exception("Conversion failed when converting date"))[0] == "type_error"
