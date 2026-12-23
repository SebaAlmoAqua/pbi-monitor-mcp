"""Tests for the read-only local .pbip analyzer and model diff module."""

import json
from pathlib import Path

import pytest

from pbi_monitor_reader.pbip import (
    _tables_from_raw,
    analyze_pbip,
    diff_models,
    diff_pbip_dirs,
)


def _make_tmdl(table: str, columns: list[str], measures: list[str] | None = None) -> str:
    lines = [f"table {table}"]
    for col in columns:
        lines += [
            f"\tcolumn {col}",
            "\t\tdataType: string",
            f"\t\tsourceColumn: {col}",
        ]
    for measure in measures or []:
        lines.append(f"\tmeasure '{measure}' = SUM('{table}'[{columns[0]}])")
    lines += [
        f"\tpartition {table} = m",
        "\t\tmode: import",
        "\t\tsource =",
        "\t\t\tlet",
        '\t\t\t\tSrc = Sql.Database("srv", "db")',
        "\t\t\tin",
        "\t\t\t\tSrc",
    ]
    return "\n".join(lines) + "\n"


def _make_model(base: Path, name: str, tables: list[tuple[str, list[str]]]) -> None:
    tables_dir = base / f"{name}.SemanticModel" / "definition" / "tables"
    tables_dir.mkdir(parents=True)
    for table, columns in tables:
        (tables_dir / f"{table}.tmdl").write_text(
            _make_tmdl(table, columns), encoding="utf-8"
        )


def _make_report(
    base: Path,
    name: str,
    page_json: object | None,
    visual_json: object | None,
) -> None:
    page_dir = base / f"{name}.Report" / "definition" / "pages" / "page1"
    page_dir.mkdir(parents=True)
    if page_json is not None:
        (page_dir / "page.json").write_text(
            json.dumps(page_json), encoding="utf-8"
        )
    visuals_dir = page_dir / "visuals" / "v1"
    visuals_dir.mkdir(parents=True)
    if visual_json is not None:
        (visuals_dir / "visual.json").write_text(
            json.dumps(visual_json), encoding="utf-8"
        )


VISUAL_JSON = {
    "name": "v1",
    "visual": {
        "visualType": "tableEx",
        "query": {
            "queryState": {
                "Values": {
                    "projections": [
                        {
                            "select": {
                                "Column": {
                                    "Expression": {"SourceRef": {"Entity": "Sales"}},
                                    "Property": "Amount",
                                }
                            }
                        },
                        {
                            "select": {
                                "Column": {
                                    "Expression": {"SourceRef": {"Entity": "Sales"}},
                                    "Property": "Amount",
                                }
                            }
                        },
                        {
                            "select": {
                                "Aggregation": {
                                    "Expression": {
                                        "SourceRef": {"Entity": "Sales"},
                                        "Property": "Qty",
                                    }
                                }
                            }
                        },
                    ]
                }
            }
        },
    },
}


def test_analyze_pbip_happy_path(tmp_path: Path) -> None:
    _make_model(
        tmp_path,
        "Sales",
        [("FactSales", ["Amount", "Qty"]), ("DimProduct", ["Product"])],
    )
    _make_report(tmp_path, "Rep", {"name": "p1", "displayName": "Page One"}, VISUAL_JSON)

    result = analyze_pbip(tmp_path)

    assert result["schema"] == "pbi.pbip-analysis/v1"
    assert result["root"] == str(tmp_path)
    assert len(result["semantic_models"]) == 1
    model = result["semantic_models"][0]
    assert model["name"] == "Sales"
    assert model["path"] == str(tmp_path / "Sales.SemanticModel")
    tables = {t["table_name"]: t for t in model["tables"]}
    assert set(tables) == {"FactSales", "DimProduct"}
    assert tables["FactSales"]["columns"] == ["Amount", "Qty"]
    assert tables["DimProduct"]["columns"] == ["Product"]
    assert isinstance(tables["FactSales"]["measures"], list)

    assert len(result["reports"]) == 1
    report = result["reports"][0]
    assert report["name"] == "Rep"
    assert len(report["pages"]) == 1
    page = report["pages"][0]
    assert page["page_id"] == "p1"
    assert page["display_name"] == "Page One"
    assert page["visuals"] == [
        {
            "visual_type": "tableEx",
            "fields": [
                {"table": "Sales", "name": "Amount"},
                {"table": "Sales", "name": "Qty"},
            ],
        }
    ]


def test_analyze_pbip_empty_root(tmp_path: Path) -> None:
    result = analyze_pbip(tmp_path)
    assert result["schema"] == "pbi.pbip-analysis/v1"
    assert result["semantic_models"] == []
    assert result["reports"] == []


def test_analyze_pbip_broken_model_and_malformed_json(tmp_path: Path) -> None:
    (tmp_path / "Broken.SemanticModel").mkdir()
    page_dir = tmp_path / "Rep.Report" / "definition" / "pages"
    bad_page = page_dir / "bad"
    good_page = page_dir / "good"
    bad_page.mkdir(parents=True)
    good_page.mkdir(parents=True)
    (bad_page / "page.json").write_text("{oops", encoding="utf-8")
    (good_page / "page.json").write_text(
        json.dumps({"name": "g1", "displayName": "Good"}), encoding="utf-8"
    )
    bad_visual = good_page / "visuals" / "bad"
    good_visual = good_page / "visuals" / "ok"
    bad_visual.mkdir(parents=True)
    good_visual.mkdir(parents=True)
    (bad_visual / "visual.json").write_text("{oops", encoding="utf-8")
    (good_visual / "visual.json").write_text(
        json.dumps(
            {
                "visual": {
                    "visualType": "card",
                    "objects": {
                        "Values": [
                            {
                                "select": {
                                    "Column": {
                                        "Expression": {
                                            "SourceRef": {"Entity": "T"}
                                        },
                                        "Property": "C",
                                    }
                                }
                            }
                        ]
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    result = analyze_pbip(tmp_path)

    models = {m["name"]: m for m in result["semantic_models"]}
    assert set(models) == {"Broken"}
    assert models["Broken"]["tables"] == []
    assert "error" in models["Broken"]

    assert len(result["reports"]) == 1
    pages = result["reports"][0]["pages"]
    assert len(pages) == 1
    assert pages[0]["page_id"] == "g1"
    assert pages[0]["visuals"] == [
        {"visual_type": "card", "fields": [{"table": "T", "name": "C"}]}
    ]


def test_page_json_embedded_visual_and_aggregation_shape(tmp_path: Path) -> None:
    page_json = {
        "name": "p2",
        "displayName": "P2",
        "visuals": [
            {
                "visualType": "card",
                "objects": {
                    "Values": [
                        {
                            "select": {
                                "Aggregation": {
                                    "Expression": {"SourceRef": {"Entity": "T"}},
                                    "Property": "M",
                                }
                            }
                        }
                    ]
                },
            }
        ],
    }
    _make_report(tmp_path, "Rep", page_json, None)

    result = analyze_pbip(tmp_path)

    page = result["reports"][0]["pages"][0]
    assert page["visuals"] == [
        {"visual_type": "card", "fields": [{"table": "T", "name": "M"}]}
    ]


def test_diff_models_added_removed() -> None:
    base = [
        {"table_name": "A", "columns": ["x", "y"], "measures": ["m1"]},
        {"table_name": "B", "columns": ["z"], "measures": []},
    ]
    target = [
        {"table_name": "A", "columns": ["x", "w"], "measures": ["m1", "m2"]},
        {"table_name": "C", "columns": ["q"], "measures": []},
    ]

    result = diff_models(base, target)

    assert result == {
        "schema": "pbi.pbip-diff/v1",
        "added_tables": ["C"],
        "removed_tables": ["B"],
        "tables": {
            "A": {
                "added_columns": ["w"],
                "removed_columns": ["y"],
                "added_measures": ["m2"],
                "removed_measures": [],
            }
        },
    }


def test_diff_models_no_changes_and_duplicates() -> None:
    base = [{"table_name": "A", "columns": ["x"], "measures": ["m1"]}]
    target = [{"table_name": "A", "columns": ["x", "x"], "measures": ["m1"]}]

    result = diff_models(base, target)

    assert result["added_tables"] == []
    assert result["removed_tables"] == []
    assert result["tables"] == {}


def test_tables_from_raw_defensive_shapes() -> None:
    raw = [
        {"table_name": "A", "columns": ["s1"], "tmdl_columns": ["T1"], "measures": ["m1"]},
        {"model_table": "B", "columns": ["s2"], "measures": ["m2"]},
        {"model_table": "B", "columns": ["s2", "s3"]},
    ]

    tables = _tables_from_raw(raw)

    assert tables == [
        {"table_name": "A", "columns": ["T1"], "measures": ["m1"]},
        {"table_name": "B", "columns": ["s2", "s3"], "measures": ["m2"]},
    ]


def test_diff_pbip_dirs_end_to_end(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    _make_model(tmp_path, "Sales", [("FactSales", ["Amount", "Qty"])])
    remote = tmp_path_factory.mktemp("remote") / "Remote.SemanticModel"
    remote_tables = remote / "definition" / "tables"
    remote_tables.mkdir(parents=True)
    (remote_tables / "FactSales.tmdl").write_text(
        _make_tmdl("FactSales", ["Amount", "Price"]), encoding="utf-8"
    )

    result = diff_pbip_dirs(tmp_path, remote)

    assert result["schema"] == "pbi.pbip-diff/v1"
    assert result["local_model"] == "Sales"
    assert result["remote_model"] == "Remote"
    assert result["added_tables"] == []
    assert result["removed_tables"] == []
    assert result["tables"] == {
        "FactSales": {
            "added_columns": ["Price"],
            "removed_columns": ["Qty"],
            "added_measures": [],
            "removed_measures": [],
        }
    }
