"""Tests for the PBI structural Knowledge Graph (model, sqlite, build, query, traversal)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pbi_server_fixture import SAMPLE_INVENTORY, sample_inventory_copy  # noqa: E402
from pbi_monitor_reader.contracts import GraphStoreError, GraphValidationError  # noqa: E402
from pbi_monitor_reader.kg_build import (  # noqa: E402
    build_and_write,
    build_graph,
    extract_sql_objects,
)
from pbi_monitor_reader.kg_model import (  # noqa: E402
    EDGE_IMPACT_FLAGS,
    EDGE_KINDS,
    NODE_KINDS,
)
from pbi_monitor_reader.kg_query import (  # noqa: E402
    graph_neighbors,
    graph_search,
    graph_status,
)
from pbi_monitor_reader.kg_sqlite import open_graph_readonly  # noqa: E402
from pbi_monitor_reader.kg_traversal import graph_impact  # noqa: E402


def test_extract_sql_objects_handles_brackets_joins_and_aliases():
    query = (
        "SELECT * FROM proc_matxacts pk WITH(NOLOCK) "
        "INNER JOIN proc_packs p ON pk.pack = p.id "
        "LEFT JOIN [IND].[vMB51Consumos] c ON 1=1 "
        "LEFT JOIN BW.InformeStockRIM_OH13 s ON c.id = s.id "
        "WHERE EXISTS (SELECT 1 FROM subquery_alias)"
    )
    objects = [(schema, obj) for _db, schema, obj in extract_sql_objects(query)]
    assert (None, "proc_matxacts") in objects
    assert (None, "proc_packs") in objects
    assert ("IND", "vMB51Consumos") in objects
    assert ("BW", "InformeStockRIM_OH13") in objects
    assert (None, "subquery_alias") in objects
    assert extract_sql_objects(None) == []
    assert extract_sql_objects("SELECT * FROM (SELECT 1) x") == []


def test_build_graph_from_inventory_has_expected_nodes_edges_and_cross_refs(tmp_path):
    nodes, edges, meta = build_graph(SAMPLE_INVENTORY)
    by_id = {node.node_id: node for node in nodes}
    kinds = {node.kind for node in nodes}
    assert kinds <= set(NODE_KINDS)
    assert {edge.kind for edge in edges} <= set(EDGE_KINDS)
    assert "dataset:ds-sql" in by_id
    assert "workspace:AQ_IND_MAG_Reportes" in by_id
    assert "report:AQ_IND_MAG_Reportes/Consumos PST" in by_id
    assert "model_table:ds-sql:Consumo PST" in by_id
    assert "sql_host:172.18.121.125" in by_id
    assert "sql_object:historico_magallanes.proc_packs" in by_id
    assert "gateway:gw-1" in by_id
    assert "synapse_view:IND.vMB51Consumos" in by_id
    assert "synapse_view:BW.InformeStockRIM_OH13" in by_id
    assert "sharepoint_file:ControlProduccin/CONTRASTACION BALANZAS DINAMICAS MAGALLANES.xlsx" in by_id
    assert "excel_sheet:ControlProduccin/CONTRASTACION BALANZAS DINAMICAS MAGALLANES.xlsx#MAREL" in by_id

    innova_node = by_id["sql_object:historico_magallanes.proc_packs"]
    assert dict(innova_node.attributes)["cross_kg_ref"] == "innova:table:proc_packs"
    synapse_node = by_id["synapse_view:IND.vMB51Consumos"]
    assert dict(synapse_node.attributes)["cross_kg_ref"] == "synapse:view:IND.vMB51Consumos"
    assert all(
        flags == {"impact_forward": True, "impact_reverse": True}
        for flags in EDGE_IMPACT_FLAGS.values()
    )
    edge_set = {(edge.source_id, edge.target_id, edge.kind) for edge in edges}
    assert ("dataset:ds-sql", "workspace:AQ_IND_MAG_Reportes", "belongs_to_workspace") in edge_set
    assert ("report:AQ_IND_MAG_Reportes/Consumos PST", "dataset:ds-sql", "uses_dataset") in edge_set
    assert ("dataset:ds-sql", "model_table:ds-sql:Consumo PST", "has_table") in edge_set
    assert ("model_table:ds-sql:Consumo PST", "sql_object:historico_magallanes.proc_packs", "reads_from") in edge_set
    assert ("sql_object:historico_magallanes.proc_packs", "sql_host:172.18.121.125", "hosted_on") in edge_set
    assert ("dataset:ds-sql", "gateway:gw-1", "uses_gateway") in edge_set
    assert (
        "sharepoint_file:ControlProduccin/CONTRASTACION BALANZAS DINAMICAS MAGALLANES.xlsx",
        "excel_sheet:ControlProduccin/CONTRASTACION BALANZAS DINAMICAS MAGALLANES.xlsx#MAREL",
        "contains_sheet",
    ) in edge_set
    assert meta.node_count == len(nodes)
    assert meta.edge_count == len(edges)
    assert meta.counts_by_node_kind["dataset"] == 3
    assert meta.graph_hash and len(meta.graph_hash) == 64


def test_build_graph_is_deterministic_and_loads_tmdl_fallback(tmp_path):
    nodes1, edges1, meta1 = build_graph(SAMPLE_INVENTORY)
    nodes2, edges2, meta2 = build_graph(sample_inventory_copy())
    assert meta1.graph_hash == meta2.graph_hash

    model_dir = tmp_path / "state" / "definitions" / "AQ_IND_MAG_Reportes" / "DS"
    tables_dir = model_dir / "definition" / "tables"
    tables_dir.mkdir(parents=True)
    (tables_dir / "Fact.tmdl").write_text(
        "table Fact\n\tcolumn A\n\t\tdataType: int64\n\t\tisHidden\n\tpartition Fact = m\n"
        "\t\tmode: import\n\t\tsource =\n"
        '\t\t\tlet Source = Sql.Database("srv.local", "db") in Source\n',
        encoding="utf-8",
    )
    inventory = {
        "datasets": [
            {
                "workspace_id": "ws1",
                "workspace_name": "WS",
                "dataset_id": "ds-tmdl",
                "dataset_name": "DS",
                "is_refreshable": True,
                "reports": [],
                "datasources": [],
                "sources": [],
                "definition_path": str(model_dir),
            }
        ]
    }
    nodes, edges, _meta = build_graph(
        inventory, definitions_root=tmp_path / "state" / "definitions"
    )
    assert any(node.kind == "model_table" and node.name == "Fact" for node in nodes)


def test_snapshot_write_status_search_neighbors_and_errors(tmp_path):
    summary = build_and_write(
        _write_inventory(tmp_path, SAMPLE_INVENTORY), tmp_path / "graph"
    )
    manifest = Path(summary["manifest_path"])
    assert manifest.name == "current.json"
    assert Path(summary["sqlite_path"]).name.startswith("pbi-graph-v1-")
    assert Path(summary["sqlite_path"]).exists()

    status = graph_status(manifest)
    assert status["status"] == "ok"
    assert status["schema_version"] == "1.0"
    assert status["node_count"] == summary["node_count"]
    assert status["edge_count"] == summary["edge_count"]
    assert status["warning"]

    search = graph_search(manifest, "proc_packs")
    assert search["status"] == "ok"
    assert search["items"][0]["node_id"] == "sql_object:historico_magallanes.proc_packs"
    assert all(item["kind"] == "sql_object" for item in graph_search(manifest, "proc", kind="sql_object")["items"])
    assert graph_search(manifest, "Definitely Not Present")["status"] == "no_matching_evidence"

    neighbors = graph_neighbors(manifest, "dataset:ds-sql", direction="out", max_rows=50)
    assert neighbors["status"] == "ok"
    kinds = {item["kind"] for item in neighbors["neighbors"]}
    assert {"workspace", "model_table", "gateway"} <= kinds
    assert graph_neighbors(manifest, "dataset:missing")["status"] == "not_found"

    with pytest.raises(GraphValidationError):
        graph_search(manifest, "x", kind="bogus")
    with pytest.raises(GraphValidationError):
        graph_neighbors(manifest, "dataset:ds-sql", direction="sideways")
    with pytest.raises(GraphValidationError):
        graph_search(manifest, "x", max_rows=0)
    assert graph_status(tmp_path / "missing.json")["status"] == "source_unavailable"


def test_graph_impact_blast_radius_lineage_and_shortest_path(tmp_path):
    summary = build_and_write(
        _write_inventory(tmp_path, SAMPLE_INVENTORY), tmp_path / "graph"
    )
    manifest = Path(summary["manifest_path"])

    for selector in (
        "172.18.121.125",
        "proc_packs",
        "CONTRASTACION BALANZAS DINAMICAS MAGALLANES.xlsx",
        "IND.vMB51Consumos",
    ):
        impact = graph_impact(manifest, selector, mode="reverse")
        assert impact["status"] == "ok", selector
        kinds = impact["impact_summary"]
        assert "dataset" in kinds, selector
        assert "model_table" in kinds, selector
        assert "report" in kinds, selector
        assert "workspace" in kinds, selector

    host = graph_impact(manifest, "sql_host:172.18.121.125", mode="reverse")
    assert host["matched_by"] == "node_id"
    dataset_ids = {node["node_id"] for node in host["nodes"] if node["kind"] == "dataset"}
    assert "dataset:ds-sql" in dataset_ids
    assert "report:AQ_IND_MAG_Reportes/Consumos PST" in {
        node["node_id"] for node in host["nodes"] if node["kind"] == "report"
    }
    assert "workspace:AQ_IND_MAG_Reportes" in {
        node["node_id"] for node in host["nodes"] if node["kind"] == "workspace"
    }
    synapse_impact = graph_impact(manifest, "IND.vMB51Consumos", mode="reverse")
    assert "dataset:ds-syn" in {
        node["node_id"] for node in synapse_impact["nodes"] if node["kind"] == "dataset"
    }

    lineage = graph_impact(manifest, "ds-xlsx", mode="forward")
    assert lineage["status"] == "ok"
    lineage_ids = {node["node_id"] for node in lineage["nodes"]}
    assert "excel_sheet:ControlProduccin/CONTRASTACION BALANZAS DINAMICAS MAGALLANES.xlsx#MAREL" in lineage_ids
    assert "sharepoint_file:ControlProduccin/CONTRASTACION BALANZAS DINAMICAS MAGALLANES.xlsx" in lineage_ids

    both = graph_impact(manifest, "proc_packs", mode="both", max_depth=2, max_nodes=40)
    assert both["status"] == "ok"
    assert both["truncated"] in (True, False)

    path = graph_impact(
        manifest,
        "172.18.121.125",
        mode="shortest_path",
        target_node_id="report:AQ_IND_MAG_Reportes/Consumos PST",
    )
    assert path["status"] == "ok"
    assert path["path"][0] == "sql_host:172.18.121.125"
    assert path["path"][-1] == "report:AQ_IND_MAG_Reportes/Consumos PST"
    assert len(path["edges"]) == len(path["path"]) - 1

    missing = graph_impact(manifest, "nonexistent-node-xyz")
    assert missing["status"] == "not_found"
    ambiguous = graph_impact(manifest, "gw-2", mode="reverse")
    assert ambiguous["status"] in ("ok", "ambiguous")
    with pytest.raises(GraphValidationError):
        graph_impact(manifest, "ds-sql", mode="bogus")
    with pytest.raises(GraphValidationError):
        graph_impact(manifest, "ds-sql", mode="shortest_path")
    with pytest.raises(GraphValidationError):
        graph_impact(manifest, "ds-sql", max_depth=99)


def test_manifest_with_mismatched_hash_is_rejected(tmp_path):
    summary = build_and_write(
        _write_inventory(tmp_path, SAMPLE_INVENTORY), tmp_path / "graph"
    )
    manifest = Path(summary["manifest_path"])
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["graph_hash"] = "0" * 64
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(GraphStoreError):
        with open_graph_readonly(manifest):
            pass


def _write_inventory(tmp_path: Path, inventory: dict) -> Path:
    path = tmp_path / "fabric_inventory.json"
    path.write_text(json.dumps(inventory, ensure_ascii=False), encoding="utf-8")
    return path
