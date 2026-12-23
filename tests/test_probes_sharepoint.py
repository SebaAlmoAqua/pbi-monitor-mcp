"""Unit tests for SharePoint Excel probes (pure analyzers + openpyxl fixture)."""

from __future__ import annotations

import datetime as dt
import os
import time
from pathlib import Path

import openpyxl
import pytest

from pbi_monitor_reader.probes import sharepoint


def test_share_id_is_base64url_without_padding():
    encoded = sharepoint.share_id("https://aquachile.sharepoint.com/sites/X/f.xlsx")
    assert "=" not in encoded
    assert "/" not in encoded and "+" not in encoded


def test_site_fallback_urls_strip_localized_library_prefix():
    url = "https://aquachile.sharepoint.com/sites/ControlProduccin/Documentos%20compartidos/General/file.xlsx"
    urls = sharepoint._site_fallback_urls(url)
    assert urls
    assert all("sites/aquachile.sharepoint.com:/sites/ControlProduccin:/drive/root:" in u for u in urls)
    assert any(u.endswith("/General/file.xlsx") for u in urls)


def test_malformed_value_detectors():
    assert sharepoint.looks_malformed_number("6,,0175")
    assert sharepoint.looks_malformed_number("1,234,567")
    assert not sharepoint.looks_malformed_number("0,925")
    assert not sharepoint.looks_malformed_number("16")
    assert not sharepoint.looks_malformed_number("abc")
    assert sharepoint.looks_malformed_time("14;00")
    assert sharepoint.looks_malformed_time("00;20")
    assert sharepoint.looks_malformed_time("14;00;30")
    assert not sharepoint.looks_malformed_time("14:00")


def test_scan_sheet_rows_detects_errors_bad_values_and_header_whitespace():
    rows = [
        [None, None, None],
        ["D\u00eda", "Mes ", "Valor"],
        [16, 12, 0.925],
        ["=1/0", "6,,0175", "#REF!"],
        ["ok", "14;00", None],
    ]
    findings = sharepoint.scan_sheet_rows("LIMPIEZA ", rows)
    assert findings["header"]["row"] == 2
    assert findings["header"]["values"] == ["D\u00eda", "Mes ", "Valor"]
    assert [c["cell"] for c in findings["header_whitespace"]] == ["LIMPIEZA !B2"]
    assert any(c["value"] == "#REF!" and c["cell"] == "LIMPIEZA !C4" for c in findings["error_cells"])
    assert any(c["value"] == "6,,0175" and c["cell"] == "LIMPIEZA !B4" for c in findings["malformed_numbers"])
    assert any(c["value"] == "14;00" and c["cell"] == "LIMPIEZA !B5" for c in findings["malformed_times"])


def test_scan_sheet_rows_formula_mode_finds_error_literal():
    rows = [["=IF(A1=0, 1/0, #N/A)", "=#REF!+1", "plain"]]
    findings = sharepoint.scan_sheet_rows("S1", rows, formula_mode=True)
    values = {c["value"] for c in findings["error_cells"]}
    assert "=#REF!+1" in values
    assert "#N/A" in next(c["value"] for c in findings["error_cells"] if "#N/A" in c["value"])


def _make_fixture_workbook(path: Path) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "LIMPIEZA "
    ws["A1"] = "D\u00eda"
    ws["B1"] = "Mes "
    ws["C1"] = "Valor"
    ws["A2"] = 16
    ws["B2"] = "6,,0175"
    ws["C2"] = "14;00"
    ws["A3"] = "#REF!"
    ws["B3"] = "#N/A"
    ws["C3"] = 1
    ws2 = wb.create_sheet("Datos")
    ws2["A1"] = "ID"
    ws2["B1"] = "Total"
    ws2["A2"] = 1
    ws2["B2"] = 2
    # Add an Excel table on Datos.
    from openpyxl.worksheet.table import Table, TableStyleInfo

    table = Table(displayName="T_Datos", ref="A1:B2")
    table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
    ws2.add_table(table)
    wb.save(path)
    wb.close()


def test_inspect_openpyxl_extracts_facts_tables_and_errors(tmp_path):
    path = tmp_path / "fixture.xlsx"
    _make_fixture_workbook(path)
    facts = sharepoint.inspect_openpyxl(path)
    assert facts["inspection_source"] == "openpyxl"
    assert facts["sheet_names"] == ["LIMPIEZA ", "Datos"]
    assert [(t["name"], t["sheet"], t["columns"]) for t in facts["tables"]] == [
        ("T_Datos", "Datos", ["ID", "Total"])
    ]
    limpieza = facts["sheets"]["LIMPIEZA "]
    assert limpieza["header"]["row"] == 1
    values = {c["value"] for c in limpieza["error_cells"]}
    assert {"#REF!", "#N/A"} <= values
    assert [c["value"] for c in limpieza["malformed_numbers"]] == ["6,,0175"]
    assert [c["value"] for c in limpieza["malformed_times"]] == ["14;00"]
    assert [c["cell"] for c in limpieza["header_whitespace"]] == ["LIMPIEZA !B1"]


def test_build_workbook_checks_flags_sheet_whitespace_missing_sheet_and_columns(tmp_path):
    path = tmp_path / "fixture.xlsx"
    _make_fixture_workbook(path)
    facts = sharepoint.inspect_openpyxl(path)
    checks = sharepoint.build_workbook_checks(
        dataset_id="ds1",
        model_table="Model",
        kind="sharepoint_excel",
        target="https://example/x.xlsx",
        facts=facts,
        expected_columns=["ID", "Total", "MissingCol"],
        expected_sheet="LIMPIEZA",
    )
    by_check = {c["check"]: c for c in checks}
    assert by_check["worksheet_names"]["status"] == "fail"
    assert by_check["worksheet_names"]["error_class"] == "bad_values"
    assert "LIMPIEZA " in by_check["worksheet_names"]["message"]
    assert by_check["expected_sheet"]["status"] == "fail"
    assert by_check["expected_sheet"]["error_class"] == "not_found"
    assert by_check["expected_sheet"]["evidence"]["closest_matches"] == ["LIMPIEZA "]
    assert by_check["columns"]["status"] == "fail"
    assert by_check["columns"]["error_class"] == "column_mismatch"
    assert by_check["columns"]["evidence"]["missing"] == ["MissingCol"]
    assert by_check["error_cells"]["status"] == "fail"
    assert by_check["malformed_numeric_text"]["status"] == "fail"
    assert by_check["malformed_time_text"]["status"] == "fail"
    assert by_check["header_whitespace"]["status"] == "warn"
    assert by_check["header_whitespace"]["evidence"]["cells"][0]["cell"] == "LIMPIEZA !B1"


def test_build_workbook_checks_clean_fixture_all_ok(tmp_path):
    path = tmp_path / "clean.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Datos"
    ws.append(["ID", "Total"])
    ws.append([1, 2.5])
    wb.save(path)
    wb.close()
    facts = sharepoint.inspect_openpyxl(path)
    checks = sharepoint.build_workbook_checks(
        dataset_id="ds1",
        model_table="Model",
        kind="sharepoint_excel",
        target="https://example/clean.xlsx",
        facts=facts,
        expected_columns=["ID", "Total"],
        expected_sheet="Datos",
    )
    by_check = {c["check"]: c for c in checks}
    assert by_check["columns"]["status"] == "ok"
    assert by_check["expected_sheet"]["status"] == "ok"
    assert by_check["worksheet_names"]["status"] == "ok"
    assert by_check["error_cells"]["status"] == "ok"
    assert by_check["malformed_numeric_text"]["status"] == "ok"
    assert by_check["malformed_time_text"]["status"] == "ok"
    assert by_check["header_whitespace"]["status"] == "ok"


@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, "auth"), (403, "access_denied"), (404, "not_found"), (429, "connectivity"), (503, "connectivity")],
)
def test_classify_http_status(status, expected):
    assert sharepoint.classify_http_status(status)[0] == expected


@pytest.mark.parametrize("error_code,expected", [(401, "auth"), (403, "access_denied"), (404, "not_found")])
def test_resolve_drive_item_classifies_errors_without_raising(monkeypatch, error_code, expected):
    def fake_http(url, token, timeout=30):
        detail = {401: "Unauthorized", 403: "Forbidden", 404: "Not Found"}[error_code]
        return {"ok": False, "status": error_code, "data": None, "error_class": expected, "message": f"HTTP {error_code}: {detail}"}

    monkeypatch.setattr(sharepoint, "_http_json", fake_http)
    result = sharepoint.resolve_drive_item("tok", "https://aquachile.sharepoint.com/sites/X/f.xlsx")
    assert result["ok"] is False
    assert result["error_class"] == expected
    assert "HTTP" in result["message"]


def test_probe_source_never_raises_when_url_missing():
    results = sharepoint.probe_source(
        {"model_table": "M", "kind": "sharepoint_excel", "url": None, "columns": []},
        "ds1",
        token_loader=lambda: "token",
    )
    assert len(results) == 1
    assert results[0]["status"] == "fail"
    assert results[0]["error_class"] == "not_found"


def test_probe_source_end_to_end_with_mocked_graph_download(tmp_path, monkeypatch):
    workbook_path = tmp_path / "remote.xlsx"
    _make_fixture_workbook(workbook_path)

    def fake_resolve(token, url):
        return {
            "ok": True,
            "item": {
                "id": "ITEM1",
                "name": "remote.xlsx",
                "size": workbook_path.stat().st_size,
                "lastModifiedDateTime": "2026-12-16T07:52:18Z",
                "lastModifiedBy": {"user": {"email": "owner@aquachile.com"}},
                "webUrl": url,
                "parentReference": {"driveId": "DRIVE1"},
                "file": {"mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
            },
            "method": "shares_u",
            "drive_id": "DRIVE1",
            "error_class": None,
            "message": "",
        }

    def fake_download(*, token, drive_id, item, cache_dir, timeout=30):
        cache = Path(cache_dir)
        cache.mkdir(parents=True, exist_ok=True)
        target = cache / "mocked.xlsx"
        target.write_bytes(workbook_path.read_bytes())
        return {"path": target, "reused_cache": False, "downloaded": True, "error": None}

    monkeypatch.setattr(sharepoint, "resolve_drive_item", fake_resolve)
    monkeypatch.setattr(sharepoint, "download_item_to_cache", fake_download)

    results = sharepoint.probe_source(
        {
            "model_table": "Limpieza",
            "kind": "sharepoint_excel",
            "url": "https://aquachile.sharepoint.com/sites/X/remote.xlsx",
            "sheet_or_table": "LIMPIEZA",
            "columns": ["Total", "Nope"],
        },
        "ds1",
        token_loader=lambda: "token",
        cache_dir=tmp_path / "cache",
        reference_date=dt.date(2026, 12, 18),
    )
    by_check = {r["check"]: r for r in results}
    assert by_check["connectivity"]["status"] == "ok"
    assert by_check["metadata"]["status"] == "ok"
    assert by_check["workbook"]["evidence"]["inspection_source"] == "openpyxl"
    assert by_check["expected_sheet"]["error_class"] == "not_found"
    assert by_check["error_cells"]["status"] == "fail"
    for result in results:
        assert result["dataset_id"] == "ds1"
        assert result["kind"] == "sharepoint_excel"
        assert set(result) == {
            "dataset_id", "model_table", "kind", "target", "check", "status",
            "error_class", "message", "evidence", "probed_at", "latency_ms",
        }


def test_prune_download_cache_removes_expired_and_excess_sp_files(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    now = time.time()
    old = now - 30 * 86400

    expired = cache / "sp_expired.xlsx"
    expired.write_bytes(b"x")
    keep = cache / "sp_keep.xlsx"
    keep.write_bytes(b"x")
    unrelated = cache / "notes.txt"
    unrelated.write_text("keep", encoding="utf-8")
    partial = cache / "sp_partial.xlsx.tmp"
    partial.write_bytes(b"x")
    recent = []
    for index in range(5):
        path = cache / f"sp_new{index}.xlsx"
        path.write_bytes(b"x")
        recent.append(path)

    os.utime(expired, (old, old))
    os.utime(keep, (old, old))
    os.utime(partial, (old, old))
    for index, path in enumerate(recent):
        stamp = now - (10 - index) * 60
        os.utime(path, (stamp, stamp))

    removed = sharepoint._prune_download_cache(
        cache, keep_path=keep, max_age_days=14, max_files=3
    )

    assert removed == 3
    assert not expired.exists()
    assert keep.exists()
    assert partial.exists()
    assert unrelated.exists()
    assert not recent[0].exists()
    assert not recent[1].exists()
    assert all(path.exists() for path in recent[2:])
