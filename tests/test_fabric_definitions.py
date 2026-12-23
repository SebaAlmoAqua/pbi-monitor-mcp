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
    parse_model_relationships,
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
    "tmdl_columns",
    "measures",
}


def _write_model(
    tmp_path,
    *,
    tables: dict[str, str],
    expressions: str | None = None,
    relationships: str | None = None,
) -> str:
    root = tmp_path / "Model.SemanticModel"
    defn = root / "definition"
    (defn / "tables").mkdir(parents=True)
    (defn / "database.tmdl").write_text("database\n\tcompatibilityLevel: 1567\n", encoding="utf-8")
    if expressions is not None:
        (defn / "expressions.tmdl").write_text(expressions, encoding="utf-8")
    if relationships is not None:
        (defn / "relationships.tmdl").write_text(relationships, encoding="utf-8")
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


def test_parse_measures_columns_and_references(tmp_path):
    table = """table Sales
\tcolumn Amount
\t\tdataType: decimal
\t\tsourceColumn: Amount
\tcolumn 'Qty Sold'
\t\tdataType: int64
\t\tsourceColumn: QtySold
\t\tisHidden: true
\tcolumn Calc = [Amount] * 2
\t\tdataType: decimal
\tcolumn Calc2
\t\tdataType: int64
\t\texpression =
\t\t\t[Amount] +
\t\t\t1
\tcolumn Calc3 =
\t\t[Amount] * 3
\t\tdataType: int64
\tcolumn Calc4
\t\texpression = [Amount] + 4
\t\tdataType: int64
\tmeasure 'Total Sales' =
\t\tSUM(Sales[Amount])
\t\t+ SUM(Sales[Amount])
\tformatString: $#,##0
\tmeasure 'Total Qty' = SUM(Sales[Qty Sold]) + [Total Sales]
\t\tformatString: '#,##0'
\t\tisHidden: true
\tmeasure 'Double Sales' = [Total Sales] + [Total Sales] + [Double Sales]
\tpartition Sales = m
\t\tmode: import
\t\tsource =
\t\t\tlet Origen = Sql.Database("srv", "db") in Origen
"""
    model = _write_model(tmp_path, tables={"Sales": table})
    [src] = parse_model_definition(model)

    assert src["tmdl_columns"] == [
        {"name": "Amount", "data_type": "decimal", "source_column": "Amount", "is_hidden": False, "expression": None},
        {"name": "Qty Sold", "data_type": "int64", "source_column": "QtySold", "is_hidden": True, "expression": None},
        {"name": "Calc", "data_type": "decimal", "source_column": None, "is_hidden": False, "expression": "[Amount] * 2"},
        {"name": "Calc2", "data_type": "int64", "source_column": None, "is_hidden": False, "expression": "[Amount] +\n1"},
        {"name": "Calc3", "data_type": "int64", "source_column": None, "is_hidden": False, "expression": "[Amount] * 3"},
        {"name": "Calc4", "data_type": "int64", "source_column": None, "is_hidden": False, "expression": "[Amount] + 4"},
    ]

    measures = src["measures"]
    assert [m["name"] for m in measures] == ["Total Sales", "Total Qty", "Double Sales"]
    assert measures[0] == {
        "name": "Total Sales",
        "expression": "SUM(Sales[Amount])\n+ SUM(Sales[Amount])",
        "format_string": "$#,##0",
        "is_hidden": False,
        "referenced_measures": [],
        "referenced_columns": ["Sales[Amount]"],
    }
    assert measures[1]["expression"] == "SUM(Sales[Qty Sold]) + [Total Sales]"
    assert measures[1]["format_string"] == "#,##0"
    assert measures[1]["is_hidden"] is True
    assert measures[1]["referenced_measures"] == ["Total Sales"]
    assert measures[1]["referenced_columns"] == ["Sales[Qty Sold]"]
    assert measures[2]["format_string"] is None
    assert measures[2]["is_hidden"] is False
    assert measures[2]["referenced_measures"] == ["Total Sales"]
    assert measures[2]["referenced_columns"] == []


def test_parse_measure_references_quoted_table_dedupes(tmp_path):
    table = """table 'Sales Data'
\tcolumn Amt
\t\tsourceColumn: Amt
\tmeasure 'A Total' = SUM('Sales Data'[Amt]) + SUM('Sales Data'[Amt]) + [Other]
\tmeasure Other = 1
\tpartition 'Sales Data' = m
\t\tmode: import
\t\tsource =
\t\t\tlet Origen = Sql.Database("srv", "db") in Origen
"""
    model = _write_model(tmp_path, tables={"Sales Data": table})
    [src] = parse_model_definition(model)
    a_total, other = src["measures"]
    assert a_total["referenced_columns"] == ["'Sales Data'[Amt]"]
    assert a_total["referenced_measures"] == ["Other"]
    assert other["expression"] == "1"


def test_parse_measures_only_table_is_returned(tmp_path):
    table = """table _Measures
\tmeasure 'Only Measure' = 42
"""
    model = _write_model(tmp_path, tables={"_Measures": table})
    [src] = parse_model_definition(model)
    assert src["model_table"] == "_Measures"
    assert src["measures"][0]["name"] == "Only Measure"
    assert src["tmdl_columns"] == []


def test_parse_table_without_measures_is_backwards_compatible(tmp_path):
    table = """table Fact
\tcolumn Base
\t\tdataType: string
\t\tsourceColumn: Base
\tpartition Fact = m
\t\tmode: import
\t\tsource =
\t\t\tlet Origen = Sql.Database("srv", "db") in Origen
"""
    model = _write_model(tmp_path, tables={"Fact": table})
    [src] = parse_model_definition(model)
    assert set(src) == SOURCE_KEYS
    assert src["measures"] == []
    assert src["tmdl_columns"] == [
        {"name": "Base", "data_type": "string", "source_column": "Base", "is_hidden": False, "expression": None}
    ]


def test_parse_model_relationships(tmp_path):
    relationships = """relationship 'Rel Sales Date'
\tfromTable: Sales
\tfromColumn: DateKey
\ttoTable: 'Dim Date'
\ttoColumn: 'Date Key'
\tcrossFilteringBehavior: bothDirections
\tisActive: false
relationship RelStock
\tfromTable: 'Fact.Stock'
\tfromColumn: Material
\ttoTable: DimMaterial
\ttoColumn: MaterialCode
\ttoCardinality: many
\tfromCardinality: one
"""
    table = """table Sales
\tcolumn DateKey
\t\tsourceColumn: DateKey
\tpartition Sales = m
\t\tmode: import
\t\tsource =
\t\t\tlet Origen = Sql.Database("srv", "db") in Origen
"""
    model = _write_model(tmp_path, tables={"Sales": table}, relationships=relationships)
    (Path(model) / "definition" / "model.tmdl").write_text(
        "relationship RelExtra\n"
        "\tfromTable: Sales\n\tfromColumn: Material\n"
        "\ttoTable: DimMaterial\n\ttoColumn: MaterialCode\n"
        "\tcrossFilteringBehavior: oneDirection\n",
        encoding="utf-8",
    )

    assert parse_model_relationships(model) == [
        {
            "name": "Rel Sales Date",
            "from_table": "Sales",
            "from_column": "DateKey",
            "to_table": "Dim Date",
            "to_column": "Date Key",
            "cross_filter_direction": "bothDirections",
            "is_active": False,
        },
        {
            "name": "RelStock",
            "from_table": "Fact.Stock",
            "from_column": "Material",
            "to_table": "DimMaterial",
            "to_column": "MaterialCode",
            "cross_filter_direction": None,
            "is_active": True,
        },
        {
            "name": "RelExtra",
            "from_table": "Sales",
            "from_column": "Material",
            "to_table": "DimMaterial",
            "to_column": "MaterialCode",
            "cross_filter_direction": "oneDirection",
            "is_active": True,
        },
    ]


def test_parse_model_relationships_real_tmdl_dotted_form(tmp_path):
    relationships = """relationship 79233a83-a340
\tjoinOnDateBehavior: datePartOnly
\tfromColumn: Fact.Fecha
\ttoColumn: DimCalendario.Date

relationship 757b217c-be16
\tfromColumn: 'BD MMPP - INGRESO'.Hora_Inicio
\ttoColumn: DimHora.Hora
\tcrossFilteringBehavior: bothDirections
\tisActive: false
"""
    table = """table Fact
\tcolumn Fecha
\t\tsourceColumn: Fecha
\tpartition Fact = m
\t\tmode: import
\t\tsource =
\t\t\tlet Origen = Sql.Database("srv", "db") in Origen
"""
    model = _write_model(tmp_path, tables={"Fact": table}, relationships=relationships)

    assert parse_model_relationships(model) == [
        {
            "name": "79233a83-a340",
            "from_table": "Fact",
            "from_column": "Fecha",
            "to_table": "DimCalendario",
            "to_column": "Date",
            "cross_filter_direction": None,
            "is_active": True,
        },
        {
            "name": "757b217c-be16",
            "from_table": "BD MMPP - INGRESO",
            "from_column": "Hora_Inicio",
            "to_table": "DimHora",
            "to_column": "Hora",
            "cross_filter_direction": "bothDirections",
            "is_active": False,
        },
    ]


def test_parse_measures_and_columns_ignore_tmdl_noise(tmp_path):
    table = (
        "table Fact\n"
        "\tcolumn Dia\n"
        "\t\tdataType: int64\n"
        "\t\tformatString: 0\n"
        "\t\tlineageTag: abc\n"
        "\t\tsummarizeBy: none\n"
        "\t\tsourceColumn: Dia\n"
        "\n"
        "\t\tannotation SummarizationSetBy = User\n"
        "\n"
        "\tcolumn Calc = Fact[Dia] * 2\n"
        "\t\tdataType: int64\n"
        "\t\tisHidden\n"
        "\n"
        "\tmeasure 'Total' =\n"
        "\t\t\tSUM(Fact[Dia])\n"
        "\t\tformatString: #,0\n"
        "\t\tlineageTag: xyz\n"
        '\t\tannotation PBI_FormatHint = {"isGeneralNumber":true}\n'
        "\n"
        "\tpartition Fact = m\n"
        "\t\tmode: import\n"
        "\t\tsource =\n"
        '\t\t\tlet Origen = Sql.Database("srv", "db") in Origen\n'
    )
    model = _write_model(tmp_path, tables={"Fact": table})
    source = parse_model_definition(model)[0]

    columns = {column["name"]: column for column in source["tmdl_columns"]}
    assert columns["Dia"]["expression"] is None
    assert columns["Dia"]["is_hidden"] is False
    assert columns["Dia"]["source_column"] == "Dia"
    assert columns["Calc"]["expression"] == "Fact[Dia] * 2"
    assert columns["Calc"]["is_hidden"] is True

    measure = source["measures"][0]
    assert measure["name"] == "Total"
    assert measure["expression"] == "SUM(Fact[Dia])"
    assert measure["format_string"] == "#,0"
    assert measure["is_hidden"] is False
    assert measure["referenced_columns"] == ["Fact[Dia]"]


def test_parse_model_relationships_missing_returns_empty(tmp_path):
    assert parse_model_relationships(tmp_path / "does-not-exist") == []
    model = _write_model(tmp_path, tables={"T": "table T\n\tcolumn A\n\t\tsourceColumn: A\n"})
    assert parse_model_relationships(model) == []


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
