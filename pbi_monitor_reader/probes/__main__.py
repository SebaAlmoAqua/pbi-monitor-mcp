"""CLI entry point: python -m pbi_monitor_reader.probes."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import SUPPORTED_KINDS
from ..config import Config
from .runner import load_inventory, run_probes


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pbi_monitor_reader.probes",
        description="Run read-only upstream source probes for Power BI refresh diagnosis.",
    )
    parser.add_argument(
        "--inventory",
        default=None,
        help="Path to fabric_inventory.json (default: <PBI_MONITOR_HOME>/state/fabric_inventory.json)",
    )
    parser.add_argument(
        "--dataset",
        default=None,
        help="Filter by dataset_id or dataset_name",
    )
    parser.add_argument(
        "--kind",
        choices=list(SUPPORTED_KINDS),
        default=None,
        help="Only probe sources of this kind",
    )
    parser.add_argument(
        "--out-dir",
        default=None,
        help="Output directory for <dataset_id>.json files (default: <PBI_MONITOR_HOME>/state/probes)",
    )
    parser.add_argument(
        "--cache-dir",
        default=None,
        help="Cache directory for downloaded SharePoint workbooks (default: <PBI_MONITOR_HOME>/state/cache)",
    )
    return parser


def reconfigure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: list[str] | None = None) -> int:
    reconfigure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    config = Config.load()
    if args.inventory is None:
        args.inventory = str(config.inventory_path)
    if args.out_dir is None:
        args.out_dir = str(config.probes_dir)
    if args.cache_dir is None:
        args.cache_dir = str(config.state_dir / "cache")
    try:
        inventory = load_inventory(args.inventory)
    except FileNotFoundError:
        print(json.dumps({"error": f"Inventory not found: {args.inventory}"}, ensure_ascii=False))
        return 2
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": f"Inventory could not be read: {exc}"}, ensure_ascii=False))
        return 2
    try:
        written = run_probes(
            inventory,
            out_dir=args.out_dir,
            dataset_filter=args.dataset,
            kind_filter=args.kind,
            cache_dir=args.cache_dir,
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    summary = {
        "inventory": str(args.inventory),
        "out_dir": str(Path(args.out_dir)),
        "datasets_probed": len(written),
        "outputs": written,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
