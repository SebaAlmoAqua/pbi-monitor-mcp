"""Tests for pbimon.fabric.definitions."""

from __future__ import annotations

from pathlib import Path

import pytest

from pbi_monitor_reader.fabric.client import FabCliError
from pbi_monitor_reader.fabric.definitions import (
    collect_definition_sources,
    decode_tmdl_escapes,
    export_model_definition,
    parse_model_definition,
    sanitize_path_segment,
)

SOURCE_KEYS = {
    "model_table",
    "kind",
    "server",
    "database",
    "native_query",
    "url",
    "site_url",
    "file_path",
    "sheet_or_table",
    "columns",
}


def _write_model(tmp_path, *, tables: dict[str, str], expressions: str | None = None) -> str:
    root = tmp_path / "Model.SemanticModel"
    defn = root / "definition"
    (defn / "tables").mkdir(parents=True)
    (defn / "database.tmdl").write_text("database\n\tcompatibilityLevel: 1567\n", encoding="utf-8")
    if expressions is not None:
        (defn / "expressions.tmdl").write_text(expressions, encoding="utf-8")
    for name, text in tables.items():
        (defn / "tables" / f"{name}.tmdl").write_text(text, encoding="utf-8")
    return str(root)


def test_sanitize_path_segment():
    assert sanitize_path_segment("AQ_IND_MAG_Reportes ") == "AQ_IND_MAG_Reportes"
    assert sanitize_path_segment('a/b:c*?') == "a_b_c__"
    assert sanitize_path_segment("   ", fallback="fallback") == "fallback"
    assert sanitize_path_segment("Control Producción Informes") == "Control Producción Informes"


def test_decode_tmdl_escapes():
    assert decode_tmdl_escapes("a#(lf)b#(tab)c") == "a\nb\tc"
    assert decode_tmdl_escapes("#(cr,lf)") == "\r\n"
    assert decode_tmdl_escapes("#(0022)") == '"'


def test_parse_sql_and_columns(tmp_path):
    table = """table 'Reporte SQL'
\tcolumn 'Lote'
\t\tsourceColumn: Lote
\tcolumn 'Mes '
\t\tsourceColumn: "Mes "
\tcolumn Numero Balanza
\t\tsourceColumn: Numero Balanza

\tpartition 'Reporte SQL-1' = m
\t\tmode: directQuery
\t\tsource =
\t\t\tlet
\t\t\t    Origen = Sql.Database("S056PMC004V72.olimpo.aquachile.com", "historico_magallanes", [Query="SELECT #(lf) Lote,#(tab)Mes FROM dbo.t1"]),
\t\t\t    x = Value.NativeQuery(Origen, "SELECT 1")
\t\t\tin
\t\t\t    Origen

\tannotation PBI_ResultType = Table
"""
    model = _write_model(tmp_path, tables={"Reporte SQL": table})
    sources = parse_model_definition(model)
    assert len(sources) == 1
    src = sources[0]
    assert set(src) == SOURCE_KEYS
    assert src["model_table"] == "Reporte SQL"
    assert src["kind"] == "sql"
    assert src["server"] == "S056PMC004V72.olimpo.aquachile.com"
    assert src["database"] == "historico_magallanes"
    assert src["native_query"] == "SELECT \n Lote,\tMes FROM dbo.t1"
    assert src["columns"] == ["Lote", "Mes ", "Numero Balanza"]


def test_parse_synapse_with_native_query_variable(tmp_path):
    table = """table Fact_Stock

\tcolumn Material
\t\tsourceColumn: Material

\tpartition Fact_Stock = m
\t\tmode: import
\t\tsource =
\t\t\tlet
\t\t\t    OrigenSynapse = Sql.Database("synw-prd-datalake-eus2-ondemand.sql.azuresynapse.net", "ondemand"),
\t\t\t    Consulta = "SELECT [Material] FROM BW.vStock",
\t\t\t    Datos = Value.NativeQuery(OrigenSynapse, Consulta, null, [EnableFolding = false])
\t\t\tin
\t\t\t    Datos
"""
    model = _write_model(tmp_path, tables={"Fact_Stock": table})
    [src] = parse_model_definition(model)
    assert src["kind"] == "synapse"
    assert src["server"] == "synw-prd-datalake-eus2-ondemand.sql.azuresynapse.net"
    assert src["database"] == "ondemand"
    assert src["native_query"] == "SELECT [Material] FROM BW.vStock"
    assert src["columns"] == ["Material"]


def test_parse_shared_expression_sharepoint_excel(tmp_path):
    expressions = """expression Origen_Excel =
\tlet
\t    Origen = Excel.Workbook(Web.Contents("https://aquachile-my.sharepoint.com/personal/user/Documents/Catalogo.xlsx"), null, true)
\tin
\t    Origen

expression Origen_Files =
\tlet
\t    Origen = SharePoint.Files("https://aquachile.sharepoint.com/sites/ReportesPlanta", [ApiVersion = 15]),
\t    Filas = Table.SelectRows(Origen, each [Name] = "BD ingreso.xlsx")
\tin
\t    Filas
"""
    tables = {
        "Catalogo": """table Catalogo
\tcolumn Material
\t\tsourceColumn: Material

\tpartition Catalogo = m
\t\tmode: import
\t\tsource =
\t\t\tlet
\t\t\t    Origen = Origen_Excel{[Item="Hoja1", Kind="Sheet"]}[Data]
\t\t\tin
\t\t\t    Origen
""",
        "BD": """table BD
\tcolumn Lote
\t\tsourceColumn: Lote

\tpartition BD = m
\t\tmode: import
\t\tsource =
\t\t\tlet
\t\t\t    Origen = Origen_Files,
\t\t\t    Hoja = Excel.Workbook(#"BD ingreso.xlsx"{[Item="Data", Kind="Sheet"]}[Data])
\t\t\tin
\t\t\t    Hoja
""",
    }
    model = _write_model(tmp_path, tables=tables, expressions=expressions)
    sources = parse_model_definition(model)
    by_table = {}
    for src in sources:
        assert set(src) == SOURCE_KEYS
        by_table.setdefault(src["model_table"], []).append(src)

    cat = by_table["Catalogo"][0]
    assert cat["kind"] == "sharepoint_excel"
    assert cat["url"] == "https://aquachile-my.sharepoint.com/personal/user/Documents/Catalogo.xlsx"
    assert cat["site_url"] == "https://aquachile-my.sharepoint.com/personal/user"
    assert cat["file_path"] == "/personal/user/Documents/Catalogo.xlsx"
    assert cat["sheet_or_table"] == "Hoja1"
    assert cat["columns"] == ["Material"]

    bd = by_table["BD"][0]
    assert bd["kind"] == "sharepoint_excel"
    assert bd["site_url"] == "https://aquachile.sharepoint.com/sites/ReportesPlanta"
    assert bd["url"] == "https://aquachile.sharepoint.com/sites/ReportesPlanta"
    assert bd["file_path"] == "BD ingreso.xlsx"
    assert bd["sheet_or_table"] == "Data"


def test_parse_entity_analysis_services_and_calculated_and_other(tmp_path):
    expressions = """expression 'De DirectQuery a AS: Reporte PDAs Meatline 2' =
\tlet
\t    Source = AnalysisServices.Database("powerbi://api.powerbi.com/v1.0/myorg/Reportabilidad", "Reporte PDAs Meatline")
\tin
\t    Source
"""
    tables = {
        "calculate": """table calculate

\tpartition calculate = entity
\t\tmode: directQuery
\t\tsource
\t\t\tentityName: calculate
\t\t\texpressionSource: 'De DirectQuery a AS: Reporte PDAs Meatline 2'
""",
        "Calculada": """table Calculada
\tcolumn A
\tpartition Calculada = calculated
\t\tmode: import
\t\tsource = ADDCOLUMNS(...)
""",
        "SharePointLista": """table SharePointLista
\tcolumn Titulo
\t\tsourceColumn: Titulo
\tpartition SharePointLista = m
\t\tmode: import
\t\tsource =
\t\t\tlet Origen = SharePoint.Tables("https://aquachile.sharepoint.com/sites/X") in Origen
""",
        "ArchivoLocal": """table ArchivoLocal
\tcolumn C
\tpartition ArchivoLocal = m
\t\tmode: import
\t\tsource =
\t\t\tlet Origen = File.Contents("C:/data/archivo.csv") in Origen
""",
        "WebApi": """table WebApi
\tcolumn V
\tpartition WebApi = m
\t\tmode: import
\t\tsource =
\t\t\tlet Origen = Web.Contents("https://example.com/api/data") in Origen
""",
        "Desconocido": """table Desconocido
\tcolumn X
\tpartition Desconocido = m
\t\tmode: import
\t\tsource =
\t\t\tlet Origen = Custom.Connector("abc") in Origen
""",
    }
    model = _write_model(tmp_path, tables=tables, expressions=expressions)
    sources = parse_model_definition(model)
    by_table = {}
    for src in sources:
        assert set(src) == SOURCE_KEYS
        by_table.setdefault(src["model_table"], []).append(src)

    assert "Calculada" not in by_table
    assert by_table["calculate"][0]["kind"] == "pbi_dataset"
    assert by_table["calculate"][0]["url"] == "powerbi://api.powerbi.com/v1.0/myorg/Reportabilidad"
    assert by_table["calculate"][0]["database"] == "Reporte PDAs Meatline"
    assert by_table["SharePointLista"][0]["kind"] == "sharepoint_list"
    assert by_table["SharePointLista"][0]["site_url"] == "https://aquachile.sharepoint.com/sites/X"
    assert by_table["ArchivoLocal"][0]["kind"] == "file"
    assert by_table["ArchivoLocal"][0]["file_path"] == "C:/data/archivo.csv"
    assert by_table["WebApi"][0]["kind"] == "web"
    assert by_table["WebApi"][0]["url"] == "https://example.com/api/data"
    assert by_table["Desconocido"][0]["kind"] == "other"


class _ExportFakeClient:
    def __init__(self, fail: Exception | None = None):
        self.calls = []
        self.fail = fail

    def export_item(self, item_path, out_dir, *, fmt="TMDL", timeout=None):
        self.calls.append((item_path, str(out_dir), fmt, timeout))
        if self.fail:
            raise self.fail
        name = item_path.split("/", 1)[1][: -len(".SemanticModel")]
        model_dir = Path(out_dir) / f"{name}.SemanticModel"
        (model_dir / "definition" / "tables").mkdir(parents=True, exist_ok=True)
        (model_dir / "definition" / "tables" / "T.tmdl").write_text(
            "table T\n\tcolumn A\n\tpartition T = m\n\t\tmode: import\n\t\tsource =\n"
            "\t\t\tlet Origen = Sql.Database(\"172.18.121.125\", \"historico_magallanes\") in Origen\n",
            encoding="utf-8",
        )
        return Path(out_dir)


def test_export_model_definition_moves_into_place(tmp_path):
    client = _ExportFakeClient()
    dest = tmp_path / "state" / "definitions" / "WS" / "Model"
    result = export_model_definition(client, "WS ", "Model", dest)
    assert result == dest
    assert (dest / "definition" / "tables" / "T.tmdl").is_file()
    assert client.calls[0][0] == "WS .Workspace/Model.SemanticModel"
    assert not list(dest.parent.glob(".export-*"))


def test_collect_definition_sources_graceful_fallback(tmp_path):
    client = _ExportFakeClient(fail=FabCliError("export unsupported", returncode=1))
    sources, path = collect_definition_sources(client, "WS", "Model", tmp_path / "dest")
    assert sources == []
    assert path is None


def test_collect_definition_sources_parses_export(tmp_path):
    client = _ExportFakeClient()
    sources, path = collect_definition_sources(client, "WS", "Model", tmp_path / "dest")
    assert path == str((tmp_path / "dest").resolve())
    assert len(sources) == 1
    assert sources[0]["kind"] == "sql"
    assert sources[0]["server"] == "172.18.121.125"
