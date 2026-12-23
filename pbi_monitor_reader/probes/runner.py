"""Probe runner: reads fabric_inventory.json and writes per-dataset probe JSON files."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

from ..incidents.store import write_text_atomic
from . import SUPPORTED_KINDS, utc_now_iso, make_result, sanitize_message
from . import sharepoint, sql, synapse


def load_inventory(path: str | Path) -> dict[str, Any]:
    inventory_path = Path(path)
    data = json.loads(inventory_path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return {"datasets": data}
    if not isinstance(data, dict):
        raise ValueError("Inventory JSON must be an object or a list of datasets")
    if "datasets" not in data:
        data = {"datasets": [data]}
    if not isinstance(data.get("datasets"), list):
        raise ValueError("Inventory 'datasets' must be a list")
    return data


def dataset_matches(dataset: dict[str, Any], selector: str | None) -> bool:
    if not selector:
        return True
    needle = selector.strip().casefold()
    if not needle:
        return True
    dataset_id = str(dataset.get("dataset_id") or "").strip().casefold()
    dataset_name = str(dataset.get("dataset_name") or "").strip().casefold()
    return needle == dataset_id or needle == dataset_name


def safe_output_name(dataset_id: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", dataset_id).strip() or "dataset"
    return f"{cleaned}.json"


def _skipped_unsupported(
    source: dict[str, Any], dataset_id: str
) -> dict[str, Any]:
    kind = str(source.get("kind") or "other")
    model_table = str(source.get("model_table") or "")
    target = str(
        source.get("url")
        or source.get("server")
        or source.get("site_url")
        or source.get("file_path")
        or ""
    )
    return make_result(
        dataset_id=dataset_id,
        model_table=model_table,
        kind=kind,
        target=target,
        check="source_kind",
        status="skipped",
        error_class=None,
        message=f"No probe implemented for source kind {kind!r}",
        evidence={"kind": kind},
    )


def probe_dataset(
    dataset: dict[str, Any],
    *,
    kind_filter: str | None = None,
    cache_dir: str | Path = "state/cache",
    probers: dict[str, Callable[..., list[dict[str, Any]]]] | None = None,
) -> dict[str, Any]:
    """Probe all matching sources of one dataset and return the output contract object."""
    dataset_id = str(dataset.get("dataset_id") or "")
    dataset_name = str(dataset.get("dataset_name") or dataset_id)
    sources = dataset.get("sources") or []
    if not isinstance(sources, list):
        sources = []
    context: dict[str, Any] = {}
    results: list[dict[str, Any]] = []
    handlers: dict[str, Callable[..., list[dict[str, Any]]]] = {
        "sql": sql.probe_source,
        "synapse": synapse.probe_source,
        "sharepoint_excel": sharepoint.probe_source,
    }
    if probers:
        handlers.update(probers)
    kind_filter = kind_filter.casefold() if kind_filter else None

    for source in sources:
        if not isinstance(source, dict):
            continue
        kind = str(source.get("kind") or "other").strip().casefold()
        if kind_filter and kind != kind_filter:
            continue
        model_table = str(source.get("model_table") or "")
        if kind not in handlers:
            results.append(_skipped_unsupported(source, dataset_id))
            continue
        try:
            if kind == "sharepoint_excel":
                source_results = handlers[kind](source, dataset_id, context=context, cache_dir=cache_dir)
            else:
                source_results = handlers[kind](source, dataset_id, context=context)
            if isinstance(source_results, list):
                results.extend(source_results)
        except Exception as exc:
            results.append(
                make_result(
                    dataset_id=dataset_id,
                    model_table=model_table,
                    kind=kind,
                    target=str(source.get("url") or source.get("server") or source.get("site_url") or ""),
                    check="probe",
                    status="fail",
                    error_class="unknown",
                    message=f"Unhandled probe error for source: {sanitize_message(exc, 300)}",
                    evidence={"source_kind": kind},
                )
            )

    identities = context.get("sql_identities") or {}
    if len(identities) >= 2:
        database = next(
            (str(info.get("db_name")) for info in identities.values() if info.get("db_name")),
            sql.DEFAULT_DATABASE,
        )
        eq = sql.instance_equivalence_result(
            dataset_id=dataset_id,
            database=database,
            identities=identities,
        )
        if eq is not None:
            results.append(eq)

    return {
        "dataset_id": dataset_id,
        "dataset_name": dataset_name,
        "probed_at": utc_now_iso(),
        "results": results,
    }


def summarize_results(results: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {"ok": 0, "warn": 0, "fail": 0, "skipped": 0}
    failing_checks: list[dict[str, Any]] = []
    for result in results:
        status = str(result.get("status") or "")
        if status in counts:
            counts[status] += 1
        if status == "fail":
            failing_checks.append(
                {
                    "model_table": result.get("model_table"),
                    "kind": result.get("kind"),
                    "check": result.get("check"),
                    "error_class": result.get("error_class"),
                    "message": result.get("message"),
                }
            )
    return {"counts": counts, "failures": failing_checks, "result_count": len(results)}


def run_probes(
    inventory: dict[str, Any],
    *,
    out_dir: str | Path = "state/probes",
    dataset_filter: str | None = None,
    kind_filter: str | None = None,
    cache_dir: str | Path = "state/cache",
    probers: dict[str, Callable[..., list[dict[str, Any]]]] | None = None,
) -> list[dict[str, Any]]:
    """Run probes for matching datasets, write `<dataset_id>.json` files, return outputs."""
    if kind_filter is not None:
        normalized_kind = kind_filter.strip().casefold()
        if normalized_kind not in SUPPORTED_KINDS:
            raise ValueError(f"Unsupported --kind {kind_filter!r}; expected one of {', '.join(SUPPORTED_KINDS)}")
        kind_filter = normalized_kind
    output_dir = Path(out_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    written: list[dict[str, Any]] = []
    for dataset in inventory.get("datasets") or []:
        if not isinstance(dataset, dict):
            continue
        if not dataset_matches(dataset, dataset_filter):
            continue
        output = probe_dataset(
            dataset,
            kind_filter=kind_filter,
            cache_dir=cache_dir,
            probers=probers,
        )
        dataset_id = output["dataset_id"] or "dataset"
        path = output_dir / safe_output_name(dataset_id)
        write_text_atomic(path, json.dumps(output, ensure_ascii=False, indent=2))
        written.append(
            {
                "dataset_id": dataset_id,
                "dataset_name": output["dataset_name"],
                "path": str(path),
                "summary": summarize_results(output["results"]),
            }
        )
    return written
