"""Regression tests for verifier blockers B1-B6 and polish items."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import pbi_monitor_reader.__main__ as cli
import pbi_monitor_reader.fabric.__main__ as fabric_main
import pbi_monitor_reader.probes.__main__ as probes_main
from pbi_monitor_reader.config import Config
from pbi_monitor_reader.fabric.definitions import parse_model_definition
from pbi_monitor_reader.incidents.classify import classify_refresh
from pbi_monitor_reader.incidents.fixer import stage_fix
from pbi_monitor_reader.incidents.report import render_incident_markdown
from pbi_monitor_reader.incidents.store import IncidentStore
from pbi_monitor_reader.probes import sql

REPO_ROOT = Path(__file__).resolve().parents[1]


def _config(root: Path) -> Config:
    resolved = Path(root).resolve()
    state = resolved / "state"
    return Config(
        root=resolved,
        state_dir=state,
        incidents_dir=resolved / "incidents",
        fixes_dir=state / "fixes",
        db_path=state / "incidents.db",
        inventory_path=state / "fabric_inventory.json",
        probes_dir=state / "probes",
        fab_cmd="fab",
        account="reportes.magallanes@aquachile.com",
        stale_hours=36.0,
        schedule_grace_hours=2.0,
    )


def _write_model(tmp_path: Path, tables: dict[str, str], expressions: str | None = None) -> str:
    root = tmp_path / "Model.SemanticModel"
    defn = root / "definition"
    (defn / "tables").mkdir(parents=True)
    if expressions is not None:
        (defn / "expressions.tmdl").write_text(expressions, encoding="utf-8")
    for name, text in tables.items():
        (defn / "tables" / f"{name}.tmdl").write_text(text, encoding="utf-8")
    return str(root)


def _dataset(dataset_id: str, workspace_name: str, last_refresh: dict | None) -> dict:
    return {
        "dataset_id": dataset_id,
        "dataset_name": dataset_id.title(),
        "workspace_id": workspace_name.lower().replace(" ", "-"),
        "workspace_name": workspace_name,
        "is_refreshable": True,
        "schedule": {"enabled": True, "days": ["Monday"], "times": ["06:00"], "timezone": "UTC"},
        "last_refresh": last_refresh,
        "refresh_history": [],
        "sources": [],
    }


# ---------------------------------------------------------------------------
# B1: integrated probe invocation + selective probing
# ---------------------------------------------------------------------------


def test_collect_probes_uses_supported_cli_and_only_flagged_datasets(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    inventory_path = tmp_path / "state" / "fabric_inventory.json"
    inventory = {
        "datasets": [
            _dataset(
                "healthy",
                "Main",
                {"status": "Completed", "start": "2026-12-18T06:00:00Z", "end": "2026-12-18T06:05:00Z"},
            ),
            _dataset(
                "failed",
                "Main",
                {
                    "status": "Failed",
                    "start": "2026-12-18T06:00:00Z",
                    "end": "2026-12-18T06:05:00Z",
                    "error_code": "Expression.Error",
                    "error_message": "boom",
                },
            ),
            _dataset(
                "stale",
                "Main",
                {"status": "Completed", "start": "2026-12-10T06:00:00Z", "end": "2026-12-10T06:05:00Z"},
            ),
            _dataset(
                "other-ws",
                "Other",
                {
                    "status": "Failed",
                    "start": "2026-12-18T06:00:00Z",
                    "end": "2026-12-18T06:05:00Z",
                    "error_code": "E",
                    "error_message": "boom",
                },
            ),
        ]
    }
    calls: list[tuple[list[str], Path, int]] = []

    def fake_run(cmd, cwd, timeout=300):
        calls.append((list(cmd), Path(cwd), timeout))
        return True, "ok"

    monkeypatch.setattr(cli, "_run_external", fake_run)
    ok, detail = cli._collect_probes(
        cfg,
        inventory,
        inventory_path=inventory_path,
        workspace="Main",
        now="2026-12-18T12:00:00Z",
    )
    assert ok is True
    assert detail == "probed 2 dataset(s)"
    probed = [cmd[cmd.index("--dataset") + 1] for cmd, _, _ in calls]
    assert probed == ["failed", "stale"]
    expected = [
        sys.executable,
        "-X",
        "utf8",
        "-m",
        "pbi_monitor_reader.probes",
        "--inventory",
        str(inventory_path),
        "--dataset",
        "failed",
        "--out-dir",
        str(cfg.probes_dir),
        "--cache-dir",
        str(cfg.state_dir / "cache"),
    ]
    assert calls[0][0] == expected
    assert calls[0][1] == cfg.root
    assert cfg.probes_dir.is_dir()

    calls.clear()
    ok, detail = cli._collect_probes(
        cfg,
        inventory,
        inventory_path=inventory_path,
        workspace="Main",
        probe_all=True,
        now="2026-12-18T12:00:00Z",
    )
    assert ok is True and detail == "probed 3 dataset(s)"
    assert [cmd[cmd.index("--dataset") + 1] for cmd, _, _ in calls] == ["healthy", "failed", "stale"]


def test_collect_probes_surfaces_all_failure_summary(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    inventory = {
        "datasets": [
            _dataset(
                "failed",
                "Main",
                {
                    "status": "Failed",
                    "end": "2026-12-18T06:05:00Z",
                    "error_code": "E",
                    "error_message": "boom",
                },
            )
        ]
    }
    monkeypatch.setattr(cli, "_run_external", lambda cmd, cwd, timeout=300: (False, "boom detail"))
    ok, detail = cli._collect_probes(
        cfg,
        inventory,
        inventory_path=tmp_path / "state" / "fabric_inventory.json",
        now="2026-12-18T12:00:00Z",
    )
    assert ok is False
    assert "all 1 probe run(s) failed" in detail
    assert "boom detail" in detail


# ---------------------------------------------------------------------------
# B2: dry-run isolation
# ---------------------------------------------------------------------------


def test_isolate_dry_run_redirects_state_paths(tmp_path):
    cfg = _config(tmp_path)
    isolated = cli._isolate_dry_run(cfg, None)
    dry = cfg.state_dir / "dry_run"
    assert isolated.db_path == dry / "incidents.db"
    assert isolated.incidents_dir == dry / "incidents"
    assert isolated.fixes_dir == dry / "fixes"
    assert isolated.probes_dir == dry / "probes"
    assert isolated.inventory_path == cfg.inventory_path
    assert cfg.db_path == cfg.state_dir / "incidents.db"

    custom = cli._isolate_dry_run(cfg, "custom-state")
    assert custom.db_path == (cfg.root / "custom-state" / "incidents.db").resolve()


# ---------------------------------------------------------------------------
# B3: run refreshes inventory even if inventory file exists
# ---------------------------------------------------------------------------


def test_run_always_collects_inventory_unless_skip_collect(tmp_path, monkeypatch):
    work = tmp_path / "work"
    (work / "state").mkdir(parents=True)
    (work / "state" / "fabric_inventory.json").write_text(
        json.dumps({"collected_at": "2026-12-18T00:00:00Z", "datasets": []}),
        encoding="utf-8",
    )
    for key in (
        "PBI_MONITOR_HOME",
        "PBI_MEMORY_DB",
        "PBI_GRAPH_DB",
        "PBIMON_ROOT",
        "PBIMON_STATE_DIR",
        "PBIMON_INCIDENTS_DIR",
        "PBIMON_FIXES_DIR",
        "PBIMON_DB_PATH",
        "PBIMON_INVENTORY_PATH",
        "PBIMON_PROBES_DIR",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PBIMON_ROOT", str(work))
    monkeypatch.chdir(work)
    calls: list[bool] = []

    def fake_collect(config, dry_run):
        calls.append(dry_run)
        return None, "stub skip"

    monkeypatch.setattr(cli, "_collect_inventory", fake_collect)
    assert cli.main(["run", "--skip-probes"]) == 0
    assert calls == [False]
    assert cli.main(["run", "--skip-collect", "--skip-probes"]) == 0
    assert calls == [False]


# ---------------------------------------------------------------------------
# B4: Unicode identifiers in strip_top_level_order_by / wrap_query
# ---------------------------------------------------------------------------


def test_wrap_query_handles_unicode_identifiers():
    query = (
        "SELECT [AÑO] AS AÑO, Descripción AS Descripción, [Índice] "
        "FROM dbo.tabla ORDER BY AÑO DESC"
    )
    wrapped = sql.wrap_query(query, 0)
    assert "SELECT TOP 0 * FROM (" in wrapped
    assert ") AS _probe" in wrapped
    assert "ORDER BY" not in wrapped.upper()
    sample = sql.wrap_query("SELECT AÑO, Descripción FROM dbo.t WHERE AÑO = 2026", 100)
    assert "TOP 100" in sample


def test_wrap_query_all_real_inventory_queries():
    inventory_path = REPO_ROOT / "state" / "fabric_inventory.json"
    if not inventory_path.exists():
        pytest.skip("real inventory not present")
    inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    count = 0
    for dataset in inventory.get("datasets") or []:
        for source in dataset.get("sources") or []:
            query = source.get("native_query")
            if not query:
                continue
            schema_wrapped = sql.wrap_query(query, 0)
            sample_wrapped = sql.wrap_query(query, 100)
            assert "_probe" in schema_wrapped
            assert "TOP 100" in sample_wrapped
            count += 1
    assert count == 77


# ---------------------------------------------------------------------------
# B5: raw source-column extraction (no DAX/M-derived false positives)
# ---------------------------------------------------------------------------


def test_parse_model_definition_filters_calculated_renamed_and_added_columns(tmp_path):
    table = """table Fact
\tcolumn Base
\t\tsourceColumn: Base
\tcolumn 'Renamed Display'
\t\tsourceColumn: Display
\tcolumn Added
\t\tsourceColumn: AddedCol
\tcolumn Joined
\t\tsourceColumn: JoinedCol
\tcolumn Calc = [Base] + 1

\tpartition Fact = m
\t\tmode: import
\t\tsource =
\t\t\tlet
\t\t\t    Source = Sql.Database("srv", "db"),
\t\t\t    Renamed = Table.RenameColumns(Source, {
\t\t\t        {"RawName", "Display"}
\t\t\t    }),
\t\t\t    WithAdded = Table.AddColumn(Renamed, "AddedCol", each null, type text),
\t\t\t    Expanded = Table.ExpandTableColumn(WithAdded, "g", {"JoinedCol"})
\t\t\tin
\t\t\t    Expanded
"""
    model = _write_model(tmp_path, {"Fact": table})
    [source] = parse_model_definition(model)
    assert source["columns"] == ["Base", "RawName"]


def test_parse_model_definition_keeps_real_source_column_for_mismatch_detection(tmp_path):
    table = """table MARELEC2
\tcolumn 'Peso Patron (g)'
\t\tsourceColumn: Peso Patron (g)
\tcolumn FechaTexto = FORMAT([Día], "00")

\tpartition MARELEC2 = m
\t\tmode: import
\t\tsource =
\t\t\tlet
\t\t\t    Source = Excel.Workbook(File.Contents("https://example/x.xlsx"))
\t\t\tin
\t\t\t    Source
"""
    model = _write_model(tmp_path, {"MARELEC2": table})
    [source] = parse_model_definition(model)
    assert source["columns"] == ["Peso Patron (g)"]
    diff = sql.compare_columns(source["columns"], ["Día", "PPB 1"])
    assert diff["missing"] == ["Peso Patron (g)"]


def test_parse_model_definition_fact_stock_has_no_false_positive_columns(tmp_path):
    table = """table Fact_Stock
\tcolumn Centro
\t\tsourceColumn: Centro
\tcolumn Almacén
\t\tsourceColumn: Almacén
\tcolumn Material
\t\tsourceColumn: Material
\tcolumn 'Descripción del material'
\t\tsourceColumn: Descripción del material
\tcolumn 'Libre utilización'
\t\tsourceColumn: Libre utilización
\tcolumn 'Unidad medida base'
\t\tsourceColumn: Unidad medida base
\tcolumn 'En traslado (Centro)'
\t\tsourceColumn: En traslado (Centro)
\tcolumn 'Stock en tránsito'
\t\tsourceColumn: Stock en tránsito
\tcolumn 'Tipo de material'
\t\tsourceColumn: Tipo de material
\tcolumn 'Grupo de artículos'
\t\tsourceColumn: Grupo de artículos
\tcolumn Lote
\t\tsourceColumn: Lote
\tcolumn 'Observación origen'
\t\tsourceColumn: Observación origen
\tcolumn 'A061 en tránsito'
\t\tsourceColumn: A061 en tránsito
\tcolumn 'A061 PTOM'
\t\tsourceColumn: A061 PTOM
\tcolumn 'A061 local'
\t\tsourceColumn: A061 local

\tpartition Fact_Stock = m
\t\tmode: import
\t\tsource =
\t\t\tlet
\t\t\t    Origen = Sql.Database("synw.example.net", "ondemand"),
\t\t\t    Consulta = "SELECT Material, Centro, Almacen, Descripcion, LibreUtilizacion, UnidadMedida, EnTraslado, TipoMaterial, TransitoA061, PtomA061, LocalA061 FROM BW.vStock",
\t\t\t    Datos = Value.NativeQuery(Origen, Consulta, null, [EnableFolding = false]),
\t\t\t    Renombrado = Table.RenameColumns(Datos, {
\t\t\t        {"Almacen", "Almacén"},
\t\t\t        {"Descripcion", "Descripción del material"},
\t\t\t        {"LibreUtilizacion", "Libre utilización"},
\t\t\t        {"UnidadMedida", "Unidad medida base"},
\t\t\t        {"EnTraslado", "En traslado (Centro)"},
\t\t\t        {"TransitoA061", "A061 en tránsito"},
\t\t\t        {"PtomA061", "A061 PTOM"},
\t\t\t        {"LocalA061", "A061 local"},
\t\t\t        {"TipoMaterial", "Tipo de material"}}),
\t\t\t    ConLote = Table.AddColumn(Renombrado, "Lote", each null, type nullable text),
\t\t\t    ConTransito = Table.AddColumn(ConLote, "Stock en tránsito", each 0, type number),
\t\t\t    ConObservacion = Table.AddColumn(ConTransito, "Observación origen", each null, type nullable text),
\t\t\t    Expandido = Table.ExpandTableColumn(ConObservacion, "g", {"Grupo de artículos"})
\t\t\tin
\t\t\t    Expandido
"""
    model = _write_model(tmp_path, {"Fact_Stock": table})
    [source] = parse_model_definition(model)
    returned = [
        "Material",
        "Centro",
        "Almacen",
        "Descripcion",
        "LibreUtilizacion",
        "UnidadMedida",
        "EnTraslado",
        "TipoMaterial",
        "TransitoA061",
        "PtomA061",
        "LocalA061",
    ]
    diff = sql.compare_columns(source["columns"], returned)
    assert diff["missing"] == []
    assert sorted(source["columns"]) == sorted(returned)


# ---------------------------------------------------------------------------
# B6 + polish 4: remediation names and focused TMDL staging
# ---------------------------------------------------------------------------


def test_stage_fix_uses_top_level_dataset_and_workspace_names(tmp_path):
    cfg = _config(tmp_path)
    error = "Something went wrong"
    classification = classify_refresh("RefreshFailed", error, None)
    finding = {
        "case_id": "pbi_20261218_reporte_real_unclassified_failure",
        "dataset_id": "ds-real",
        "dataset_name": "Reporte Real",
        "workspace": "Workspace Real",
        "workspace_id": "ws-real",
        "workspace_name": "Workspace Real",
        "detected_at": "2026-12-18T12:00:00Z",
        "classification": classification,
        "sources": [],
        "definition_path": None,
        "error_code": "RefreshFailed",
        "error_message": error,
        "error_raw": error,
    }
    result = stage_fix(cfg, finding)
    text = Path(result["remediation_md"]).read_text(encoding="utf-8")
    assert "- Dataset: Reporte Real (`ds-real`)" in text
    assert "- Workspace: Workspace Real (`ws-real`)" in text


def test_stage_tmdl_patch_only_annotates_relevant_table_file(tmp_path):
    cfg = _config(tmp_path)
    defn = tmp_path / "definition_src"
    (defn / "definition" / "tables").mkdir(parents=True)
    (defn / "definition" / "cultures").mkdir(parents=True)
    files = {
        defn / "definition" / "tables" / "Turnos.tmdl": "table Turnos\n\tcolumn Turno\n",
        defn / "definition" / "tables" / "Otros.tmdl": "table Otros\n\tcolumn Otra\n",
        defn / "definition" / "model.tmdl": "model Model\n",
        defn / "definition" / "database.tmdl": "database\n",
        defn / "definition" / "cultures" / "es-CL.tmdl": "cultureInfo: es-CL\n",
    }
    for path, text in files.items():
        path.write_text(text, encoding="utf-8")
    error = "The column 'Turno' of the table wasn't found."
    finding = {
        "case_id": "pbi_20261218_panol-turnos_source_column_missing",
        "dataset_id": "ds-panol",
        "dataset_name": "Pañol Turnos",
        "workspace": "Operaciones Planta",
        "workspace_id": "ws-ops",
        "workspace_name": "Operaciones Planta",
        "detected_at": "2026-12-18T12:00:00Z",
        "classification": classify_refresh("Expression.Error", error, error),
        "sources": [{"model_table": "Turnos", "kind": "sharepoint_excel"}],
        "definition_path": str(defn),
        "error_code": "Expression.Error",
        "error_message": error,
        "error_raw": error,
    }
    result = stage_fix(cfg, finding)
    diff = Path(result["proposed_patch_diff"]).read_text(encoding="utf-8")
    assert "tables/Turnos.tmdl" in diff
    assert "Otros.tmdl" not in diff
    assert "model.tmdl" not in diff
    assert "database.tmdl" not in diff
    assert "es-CL.tmdl" not in diff

    patch_dir = Path(result["tmdl_patch_dir"])
    assert (patch_dir / "definition" / "tables" / "Turnos.tmdl").read_text(encoding="utf-8").startswith(
        "// pbimon proposal"
    )
    for rel in (
        "definition/tables/Otros.tmdl",
        "definition/model.tmdl",
        "definition/database.tmdl",
        "definition/cultures/es-CL.tmdl",
    ):
        assert (patch_dir / rel).read_text(encoding="utf-8") == (defn / rel).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Polish: UTF-8 console + subprocess transport
# ---------------------------------------------------------------------------


class _FakeStream:
    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []

    def reconfigure(self, **kwargs) -> None:
        self.calls.append(kwargs)


def test_reconfigure_stdio_sets_utf8_for_all_cli_modules(monkeypatch):
    for module in (cli, probes_main, fabric_main):
        out = _FakeStream()
        err = _FakeStream()
        monkeypatch.setattr(sys, "stdout", out)
        monkeypatch.setattr(sys, "stderr", err)
        module.reconfigure_stdio()
        assert out.calls == [{"encoding": "utf-8", "errors": "replace"}]
        assert err.calls == [{"encoding": "utf-8", "errors": "replace"}]


def test_run_external_uses_utf8_and_pythonutf8(tmp_path, monkeypatch):
    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured.update(kwargs)
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    ok, output = cli._run_external(["python", "-c", "print(1)"], tmp_path)
    assert ok is True and output == "ok"
    assert captured["encoding"] == "utf-8"
    assert captured["errors"] == "replace"
    assert captured["env"]["PYTHONUTF8"] == "1"


# ---------------------------------------------------------------------------
# Polish: staleness metadata persistence + report rendering
# ---------------------------------------------------------------------------


def test_store_and_report_preserve_staleness_metadata(tmp_path):
    cfg = _config(tmp_path)
    store = IncidentStore(cfg.db_path)
    classification = classify_refresh(None, None, None)
    diagnosis_md = (
        "- Predicted cause: `stale_refresh`\n"
        "- Predicted resolution: `refresh_dataset_or_fix_schedule`\n"
    )
    result = store.record_finding(
        dataset_id="ds-conteo",
        dataset_name="CONTEO",
        workspace="AQ_IND_MAG_Reportes",
        detected_at="2026-12-18T13:00:00Z",
        cause_code="stale_refresh",
        component="dataset",
        operation="refresh:stale_refresh",
        error_code="",
        evidence_ref="fabric_inventory.json:ds-conteo:stale_refresh",
        diagnosis_md=diagnosis_md,
        last_refresh_time="2026-10-01T14:08:49Z",
        age_hours=1871.7,
        schedule_summary="enabled=False; days=Monday; times=16:00; timezone=UTC",
    )
    case = store.get_case(result["case_id"])
    latest = case["details"][-1]
    assert latest["last_refresh_time"] == "2026-10-01T14:08:49Z"
    assert latest["age_hours"] == 1871.7
    assert latest["schedule_summary"].startswith("enabled=False")
    markdown = render_incident_markdown(cfg, case)
    assert "Last refresh time: 2026-10-01T14:08:49Z (1871.7h ago)" in markdown
    assert "Schedule: enabled=False; days=Monday; times=16:00; timezone=UTC" in markdown
    assert "Error message: No refresh error recorded" in markdown
    assert classification["cause_code"] == "unclassified_failure"
