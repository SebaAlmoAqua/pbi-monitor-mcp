"""Unit tests for Synapse ondemand probes."""

from __future__ import annotations

import datetime as dt
import struct

import pytest

from pbi_monitor_reader.probes import AuthTokenError
from pbi_monitor_reader.probes import synapse


@pytest.fixture(autouse=True)
def _clean_token_cache():
    synapse.clear_token_cache()
    yield
    synapse.clear_token_cache()


def test_pack_access_token_layout():
    packed = synapse.pack_access_token("abc")
    encoded = "abc".encode("utf-16-le")
    assert packed[:4] == struct.pack("<I", len(encoded))
    assert packed[4:] == encoded
    with pytest.raises(AuthTokenError):
        synapse.pack_access_token("bad token")


def test_connection_string_has_readonly_and_encrypt():
    cs = synapse.connection_string(synapse.DEFAULT_SERVER, "ondemand", "ODBC Driver 18 for SQL Server")
    assert "Server=tcp:synw-prd-datalake-eus2-ondemand.sql.azuresynapse.net,1433" in cs
    assert "Database=ondemand" in cs
    assert "Encrypt=yes" in cs
    assert "TrustServerCertificate=no" in cs
    assert "ApplicationIntent=ReadOnly" in cs


def test_freshness_defs_match_known_objects():
    objects = [
        ("IND", "vMB51Consumos"),
        ("IND_GOLD", "SHOPLOGIX_FACT_PAROS"),
        ("BW", "vInformeStockRIM_OH13"),
    ]
    defs = synapse._freshness_defs_for_query("SELECT * FROM [IND].[vMB51Consumos]", objects)
    keys = {d["key"] for d in defs}
    assert {"vmb51", "shoplogix_paros", "rim_stock"} <= keys


def test_classify_calmonth_freshness():
    ref = dt.date(2026, 12, 18)
    assert synapse.classify_calmonth_freshness("202612", reference_date=ref)["state"] == "fresh"
    assert synapse.classify_calmonth_freshness("202610", reference_date=ref)["state"] == "stale_warning"
    crit = synapse.classify_calmonth_freshness("202512", reference_date=ref)
    assert crit["state"] == "stale_critical" and crit["status"] == "fail"
    future = synapse.classify_calmonth_freshness("202701", reference_date=ref)
    assert future["state"] == "future_marker" and future["error_class"] == "bad_values"
    assert synapse.classify_calmonth_freshness(None, reference_date=ref)["state"] == "empty_or_unavailable"


def test_probe_source_reports_auth_failure_when_token_unavailable():
    def loader():
        raise AuthTokenError("Azure CLI token acquisition failed: not logged in")

    results = synapse.probe_source(
        {
            "model_table": "MB51",
            "kind": "synapse",
            "server": synapse.DEFAULT_SERVER,
            "database": "ondemand",
            "native_query": "SELECT * FROM [IND].[vMB51Consumos]",
            "columns": ["fecha_contabilizacion"],
        },
        "ds-syn",
        token_loader=loader,
    )
    assert len(results) == 1
    result = results[0]
    assert result["check"] == "connectivity"
    assert result["status"] == "fail"
    assert result["error_class"] == "auth"
    assert result["error_class"] == "auth"
    assert "token" in result["message"].lower()


def test_probe_source_rejects_non_readonly_query():
    class _Conn:
        timeout = 0

        def cursor(self):
            return _Cursor()

        def close(self):
            pass

    class _Cursor:
        description = None

        def execute(self, sql, *params):
            if "SELECT @@SERVERNAME" in sql:
                self._row = ("synw-prd-datalake-eus2-ondemand", "ondemand")
            else:
                raise AssertionError(f"Unexpected SQL executed: {sql}")

        def fetchone(self):
            return self._row

    results = synapse.probe_source(
        {
            "model_table": "T",
            "kind": "synapse",
            "server": synapse.DEFAULT_SERVER,
            "database": "ondemand",
            "native_query": "DELETE FROM [IND].[vMB51Consumos]",
            "columns": [],
        },
        "ds1",
        token_loader=lambda: "tok",
        connect_fn=lambda *a, **k: _Conn(),
    )
    checks = {r["check"]: r for r in results}
    assert checks["connectivity"]["status"] == "ok"
    assert checks["native_query_guard"]["status"] == "fail"


def test_run_synapse_freshness_flags_future_marker_separately():
    class _Cur:
        def __init__(self, values):
            self.values = list(values)
            self.queries = []

        def execute(self, sql):
            self.queries.append(sql)
            self._row = self.values.pop(0)

        def fetchone(self):
            return self._row

    now = dt.datetime(2026, 12, 18, 12, 0)
    definition = {
        "key": "pt_consolidado",
        "object": "IND.vPT_Consolidado",
        "marker_kind": "date",
        "expr": "[Fecha de contabilizaci\u00f3n]",
    }
    cur = _Cur([(dt.date(2026, 12, 23),), (3,), (dt.date(2026, 12, 17),)])
    results = synapse._run_synapse_freshness(
        cur, definition, dataset_id="d", model_table="T", kind="synapse", reference_date=dt.date(2026, 12, 18), now=now
    )
    by_check = {r["check"]: r for r in results}
    main = by_check["freshness:pt_consolidado"]
    assert main["status"] == "ok"
    assert main["evidence"]["future_rows"] == 3
    assert main["evidence"]["effective_marker"] == "2026-12-17"
    future = by_check["future_dated_rows:pt_consolidado"]
    assert future["status"] == "warn" and future["error_class"] == "bad_values"
