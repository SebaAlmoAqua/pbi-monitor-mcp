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
    GraphEdge,
    GraphNode,
    GraphSnapshotMeta,
)
from pbi_monitor_reader.kg_query import (  # noqa: E402
    graph_neighbors,
    graph_search,
    graph_status,
)
from pbi_monitor_reader.kg_sqlite import (  # noqa: E402
    open_graph_readonly,
    write_graph_snapshot,
)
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
    assert status["schema_version"] == "1.1"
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


def test_hub_classification_marks_hub_kinds_and_high_degree_nodes():
    from pbi_monitor_reader.kg_traversal import (
        DEFAULT_HUB_DEGREE_THRESHOLD,
        HUB_KINDS,
        is_hub_node,
    )

    assert HUB_KINDS == frozenset({"workspace", "gateway", "sql_host", "model_column"})
    assert is_hub_node("gateway", 0)
    assert is_hub_node("sql_host", 1)
    assert is_hub_node("workspace", 1)
    assert not is_hub_node("dataset", 2)
    assert is_hub_node("dataset", DEFAULT_HUB_DEGREE_THRESHOLD)
    assert is_hub_node("dataset", 2, degree_threshold=2)


def test_graph_impact_hub_gating_blocks_intermediate_gateway_by_default(tmp_path):
    manifest = _write_graph(tmp_path)

    blocked = graph_impact(manifest, "ds-syn", mode="both", max_depth=3)
    assert blocked["status"] == "ok"
    assert blocked["include_hubs"] is False
    blocked_ids = {node["node_id"] for node in blocked["nodes"]}
    assert "gateway:gw-2" in blocked_ids
    assert "workspace:AQ_IND_MAG_Reportes" in blocked_ids
    assert "dataset:ds-xlsx" not in blocked_ids
    assert "gateway:gw-2" in blocked["hub_skipped"]
    assert "workspace:AQ_IND_MAG_Reportes" in blocked["hub_skipped"]
    assert blocked["hub_skipped"] == sorted(blocked["hub_skipped"])
    assert blocked["edges_examined"] > 0

    allowed = graph_impact(
        manifest, "ds-syn", mode="both", max_depth=3, include_hubs=True
    )
    assert allowed["status"] == "ok"
    assert allowed["include_hubs"] is True
    allowed_ids = {node["node_id"] for node in allowed["nodes"]}
    assert "dataset:ds-xlsx" in allowed_ids
    assert "gateway:gw-2" in allowed_ids
    assert allowed["hub_skipped"] == []
    assert allowed["edges_examined"] > 0


def test_graph_impact_shortest_path_respects_hub_gating(tmp_path):
    manifest = _write_graph(tmp_path)

    blocked = graph_impact(
        manifest,
        "ds-syn",
        mode="shortest_path",
        target_node_id="dataset:ds-xlsx",
    )
    assert blocked["status"] == "no_path"
    assert blocked["path"] == []
    assert "gateway:gw-2" in blocked["hub_skipped"]
    assert blocked["hub_skipped"] == sorted(blocked["hub_skipped"])
    assert blocked["edges_examined"] > 0

    allowed = graph_impact(
        manifest,
        "ds-syn",
        mode="shortest_path",
        target_node_id="dataset:ds-xlsx",
        include_hubs=True,
    )
    assert allowed["status"] == "ok"
    assert allowed["path"] == [
        "dataset:ds-syn",
        "gateway:gw-2",
        "dataset:ds-xlsx",
    ]
    assert len(allowed["edges"]) == 2
    assert allowed["hub_skipped"] == []
    assert allowed["edges_examined"] > 0

    to_hub = graph_impact(
        manifest,
        "ds-syn",
        mode="shortest_path",
        target_node_id="gateway:gw-2",
    )
    assert to_hub["status"] == "ok"
    assert to_hub["path"] == ["dataset:ds-syn", "gateway:gw-2"]
    assert "gateway:gw-2" not in to_hub["hub_skipped"]


def test_graph_impact_expands_from_start_hub_without_include_hubs(tmp_path):
    manifest = _write_graph(tmp_path)

    host = graph_impact(
        manifest, "sql_host:172.18.121.125", mode="reverse", max_depth=3
    )
    assert host["status"] == "ok"
    host_ids = {node["node_id"] for node in host["nodes"]}
    assert "sql_object:historico_magallanes.proc_packs" in host_ids
    assert "model_table:ds-sql:Consumo PST" in host_ids
    assert "dataset:ds-sql" in host_ids
    assert host["hub_skipped"] == []
    assert host["edges_examined"] > 0

    gateway = graph_impact(manifest, "gateway:gw-2", mode="reverse", max_depth=1)
    assert gateway["status"] == "ok"
    gateway_ids = {node["node_id"] for node in gateway["nodes"]}
    assert {"dataset:ds-syn", "dataset:ds-xlsx"} <= gateway_ids
    assert gateway["hub_skipped"] == []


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


def test_write_graph_snapshot_prunes_old_generations(tmp_path):
    out_dir = tmp_path / "graph"
    latest: tuple[Path, Path] | None = None
    for index in range(1, 6):
        node = GraphNode(node_id=f"dataset:ds-{index}", kind="dataset", name=f"DS{index}")
        edge = GraphEdge(
            source_id=f"dataset:ds-{index}",
            target_id="workspace:ws",
            kind="belongs_to_workspace",
        )
        meta = GraphSnapshotMeta(
            schema_version="1.0",
            graph_hash=f"{index:x}" + "0" * 63,
            built_at=f"2026-12-18T00:00:0{index}Z",
            source_mode="live",
            node_count=1,
            edge_count=1,
            counts_by_node_kind={"dataset": 1},
            counts_by_edge_kind={"belongs_to_workspace": 1},
        )
        latest = write_graph_snapshot(out_dir, [node], [edge], meta, keep_generations=2)

    assert latest is not None
    sqlite_path, manifest_path = latest
    remaining = sorted(path.name for path in out_dir.glob("pbi-graph-v1-*.sqlite"))
    assert len(remaining) == 2
    assert sqlite_path.name in remaining
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["db_file"] == sqlite_path.name

    status = graph_status(manifest_path)
    assert status["status"] == "ok"
    assert status["node_count"] == 1
    with open_graph_readonly(manifest_path) as opened:
        assert opened is not None
        _db, resolved_path, meta = opened
        assert resolved_path == sqlite_path
        assert meta["graph_hash"] == f"{5:x}" + "0" * 63


def test_schema_11_new_kinds_round_trip_snapshot_and_query(tmp_path):
    manifest = _write_schema_11_graph(tmp_path / "graph11")
    status = graph_status(manifest)
    assert status["status"] == "ok"
    assert status["schema_version"] == "1.1"
    assert status["node_count"] == 4
    assert status["edge_count"] == 4
    assert status["counts_by_node_kind"] == {
        "measure": 1,
        "model_column": 1,
        "model_table": 1,
        "relationship": 1,
    }
    assert status["counts_by_edge_kind"] == {
        "has_column": 1,
        "has_measure": 1,
        "measure_references": 1,
        "relates_columns": 1,
    }

    search = graph_search(manifest, "Total Amount")
    assert search["status"] == "ok"
    assert search["items"][0]["node_id"] == "measure:ds-sql:Sales[Total Amount]"
    measures = graph_search(manifest, "Total Amount", kind="measure")
    assert measures["status"] == "ok"
    assert all(item["kind"] == "measure" for item in measures["items"])

    neighbors = graph_neighbors(
        manifest,
        "model_column:ds-sql:Sales[Amount]",
        direction="in",
        edge_kind="measure_references",
    )
    assert neighbors["status"] == "ok"
    assert [item["node_id"] for item in neighbors["neighbors"]] == [
        "measure:ds-sql:Sales[Total Amount]"
    ]
    assert neighbors["edges"][0]["impact_forward"] is True
    assert neighbors["edges"][0]["impact_reverse"] is True


def test_readable_schema_versions_keep_1_0_snapshot_readable(tmp_path):
    from pbi_monitor_reader.kg_model import (
        READABLE_SCHEMA_VERSIONS,
        SCHEMA_VERSION,
    )

    assert SCHEMA_VERSION == "1.1"
    assert READABLE_SCHEMA_VERSIONS == frozenset({"1.0", "1.1"})
    out_dir = tmp_path / "graph10"
    node = GraphNode(node_id="dataset:ds-old", kind="dataset", name="OldDS")
    edge = GraphEdge(
        source_id="dataset:ds-old",
        target_id="workspace:ws-old",
        kind="belongs_to_workspace",
    )
    meta = GraphSnapshotMeta(
        schema_version="1.0",
        graph_hash="a" * 64,
        built_at="2026-12-18T00:00:00Z",
        source_mode="live",
        node_count=1,
        edge_count=1,
        counts_by_node_kind={"dataset": 1},
        counts_by_edge_kind={"belongs_to_workspace": 1},
    )
    sqlite_path, manifest = write_graph_snapshot(out_dir, [node], [edge], meta)
    assert sqlite_path.exists()
    status = graph_status(manifest)
    assert status["status"] == "ok"
    assert status["schema_version"] == "1.0"
    assert status["counts_by_node_kind"] == {"dataset": 1}
    with open_graph_readonly(manifest) as opened:
        assert opened is not None
        _db, resolved_path, opened_meta = opened
        assert resolved_path == sqlite_path
        assert opened_meta["schema_version"] == "1.0"


def test_graph_impact_model_column_hub_gating(tmp_path):
    manifest = _write_schema_11_graph(tmp_path / "graph11")

    blocked = graph_impact(
        manifest, "relationship:ds-sql:RelSalesAmount", mode="both", max_depth=2
    )
    assert blocked["status"] == "ok"
    assert blocked["include_hubs"] is False
    assert "model_column:ds-sql:Sales[Amount]" in blocked["hub_skipped"]
    assert "measure:ds-sql:Sales[Total Amount]" not in {
        node["node_id"] for node in blocked["nodes"]
    }

    allowed = graph_impact(
        manifest,
        "relationship:ds-sql:RelSalesAmount",
        mode="both",
        max_depth=2,
        include_hubs=True,
    )
    assert allowed["status"] == "ok"
    assert allowed["include_hubs"] is True
    assert allowed["hub_skipped"] == []
    assert "measure:ds-sql:Sales[Total Amount]" in {
        node["node_id"] for node in allowed["nodes"]
    }


def test_graph_impact_reaches_dependents_through_new_edge_kinds(tmp_path):
    manifest = _write_schema_11_graph(tmp_path / "graph11")
    impact = graph_impact(
        manifest, "model_column:ds-sql:Sales[Amount]", mode="reverse", max_depth=2
    )
    assert impact["status"] == "ok"
    impact_ids = {node["node_id"] for node in impact["nodes"]}
    assert "measure:ds-sql:Sales[Total Amount]" in impact_ids
    assert "relationship:ds-sql:RelSalesAmount" in impact_ids
    assert "model_table:ds-sql:Sales" in impact_ids
    edge_kinds = {edge["kind"] for edge in impact["edges"]}
    assert {"measure_references", "relates_columns", "has_column"} <= edge_kinds


def _write_schema_11_graph(out_dir: Path) -> Path:
    nodes = [
        GraphNode(node_id="model_table:ds-sql:Sales", kind="model_table", name="Sales"),
        GraphNode(
            node_id="model_column:ds-sql:Sales[Amount]",
            kind="model_column",
            name="Sales[Amount]",
        ),
        GraphNode(
            node_id="measure:ds-sql:Sales[Total Amount]",
            kind="measure",
            name="Sales[Total Amount]",
        ),
        GraphNode(
            node_id="relationship:ds-sql:RelSalesAmount",
            kind="relationship",
            name="RelSalesAmount",
        ),
    ]
    edges = [
        GraphEdge(
            source_id="model_table:ds-sql:Sales",
            target_id="model_column:ds-sql:Sales[Amount]",
            kind="has_column",
        ),
        GraphEdge(
            source_id="model_table:ds-sql:Sales",
            target_id="measure:ds-sql:Sales[Total Amount]",
            kind="has_measure",
        ),
        GraphEdge(
            source_id="measure:ds-sql:Sales[Total Amount]",
            target_id="model_column:ds-sql:Sales[Amount]",
            kind="measure_references",
        ),
        GraphEdge(
            source_id="relationship:ds-sql:RelSalesAmount",
            target_id="model_column:ds-sql:Sales[Amount]",
            kind="relates_columns",
        ),
    ]
    meta = GraphSnapshotMeta(
        schema_version="1.1",
        graph_hash="b" * 64,
        built_at="2026-12-23T00:00:00Z",
        source_mode="live",
        node_count=len(nodes),
        edge_count=len(edges),
        counts_by_node_kind={
            "model_table": 1,
            "model_column": 1,
            "measure": 1,
            "relationship": 1,
        },
        counts_by_edge_kind={
            "has_column": 1,
            "has_measure": 1,
            "measure_references": 1,
            "relates_columns": 1,
        },
    )
    _sqlite_path, manifest_path = write_graph_snapshot(out_dir, nodes, edges, meta)
    return manifest_path


def _write_graph(tmp_path: Path) -> Path:
    summary = build_and_write(
        _write_inventory(tmp_path, SAMPLE_INVENTORY), tmp_path / "graph"
    )
    return Path(summary["manifest_path"])


def _write_inventory(tmp_path: Path, inventory: dict) -> Path:
    path = tmp_path / "fabric_inventory.json"
    path.write_text(json.dumps(inventory, ensure_ascii=False), encoding="utf-8")
    return path


def test_build_graph_emits_column_measure_and_relationship_nodes(tmp_path):
    model_dir = tmp_path / "state" / "definitions" / "ds-model" / "DS"
    tables_dir = model_dir / "definition" / "tables"
    tables_dir.mkdir(parents=True)
    (tables_dir / "Fact.tmdl").write_text(
        "table Fact\n"
        "\tcolumn A\n\t\tdataType: int64\n\t\tsourceColumn: A\n"
        "\tcolumn B\n\t\tdataType: int64\n\t\tsourceColumn: B\n"
        "\tmeasure 'Total A' = SUM(Fact[A])\n"
        "\tmeasure 'Doble A' = [Total A] * 2\n"
        "\tpartition Fact = m\n\t\tmode: import\n\t\tsource =\n"
        '\t\t\tlet Source = Sql.Database("srv.local", "db") in Source\n',
        encoding="utf-8",
    )
    (tables_dir / "Dim.tmdl").write_text(
        "table Dim\n"
        "\tcolumn Id\n\t\tdataType: int64\n\t\tsourceColumn: Id\n"
        "\tpartition Dim = m\n\t\tmode: import\n\t\tsource =\n"
        '\t\t\tlet Source = Sql.Database("srv.local", "db") in Source\n',
        encoding="utf-8",
    )
    (model_dir / "definition" / "relationships.tmdl").write_text(
        "relationship rel-fact-dim\n"
        "\tfromColumn: Fact.B\n"
        "\ttoColumn: Dim.Id\n",
        encoding="utf-8",
    )
    inventory = {
        "datasets": [
            {
                "workspace_id": "ws1",
                "workspace_name": "WS",
                "dataset_id": "ds-model",
                "dataset_name": "DS",
                "is_refreshable": True,
                "reports": [],
                "datasources": [],
                "sources": [],
                "definition_path": str(model_dir),
            }
        ]
    }

    nodes, edges, meta = build_graph(
        inventory, definitions_root=tmp_path / "state" / "definitions"
    )
    by_kind = {}
    for node in nodes:
        by_kind.setdefault(node.kind, set()).add(node.name)
    assert "A" in by_kind["model_column"] and "B" in by_kind["model_column"]
    assert {"Total A", "Doble A"} <= by_kind["measure"]
    assert any("Fact[B] -> Dim[Id]" in name for name in by_kind["relationship"])

    def has_edge(source_kind, target_kind, kind):
        kinds = {node.node_id: node.kind for node in nodes}
        return any(
            edge.kind == kind
            and kinds.get(edge.source_id) == source_kind
            and kinds.get(edge.target_id) == target_kind
            for edge in edges
        )

    assert has_edge("model_table", "model_column", "has_column")
    assert has_edge("model_table", "measure", "has_measure")
    assert has_edge("measure", "measure", "measure_references")
    assert has_edge("measure", "model_column", "measure_references")
    assert has_edge("relationship", "model_column", "relates_columns")
    assert meta.schema_version == "1.1"
    assert meta.counts_by_node_kind["measure"] == 2


def test_build_graph_prefers_local_definitions_over_inline_sources(tmp_path):
    model_dir = tmp_path / "state" / "definitions" / "ws" / "ds-1"
    tables_dir = model_dir / "definition" / "tables"
    tables_dir.mkdir(parents=True)
    (tables_dir / "Fact.tmdl").write_text(
        "table Fact\n"
        "\tcolumn A\n\t\tdataType: int64\n\t\tsourceColumn: A\n"
        "\tmeasure 'Total' = SUM(Fact[A])\n"
        "\tpartition Fact = m\n\t\tmode: import\n\t\tsource =\n"
        '\t\t\tlet Source = Sql.Database("srv.local", "db") in Source\n',
        encoding="utf-8",
    )
    (model_dir / "definition" / "relationships.tmdl").write_text(
        "relationship rel-orphan\n"
        "\tfromColumn: Fact.A\n"
        "\ttoColumn: Missing.Id\n",
        encoding="utf-8",
    )
    inventory = {
        "datasets": [
            {
                "workspace_id": "ws",
                "workspace_name": "WS",
                "dataset_id": "ds-1",
                "dataset_name": "DS",
                "is_refreshable": True,
                "reports": [],
                "datasources": [],
                # Stale inline sources without TMDL details.
                "sources": [
                    {
                        "model_table": "Fact",
                        "kind": "sql",
                        "columns": ["A"],
                        "native_query": "SELECT A FROM Fact",
                        "server": "srv.local",
                        "database": "db",
                    }
                ],
                "definition_path": "C:/stale/definitions/ws/ds-1",
            }
        ]
    }

    nodes, edges, meta = build_graph(
        inventory, definitions_root=tmp_path / "state" / "definitions"
    )
    assert meta.counts_by_node_kind["measure"] == 1
    assert meta.counts_by_node_kind["model_column"] == 1
    # Relationship whose target column is not in the model is not emitted.
    assert meta.counts_by_node_kind.get("relationship", 0) == 0
    assert any(edge.kind == "measure_references" for edge in edges)
