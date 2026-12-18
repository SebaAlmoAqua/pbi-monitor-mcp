"""Configuration for pbi-monitor-reader with environment overrides and safe defaults.

All runtime data lives outside the git repository under ``~/.pbi-monitor-mcp`` by
default (matching ``~/.synapse-mcp`` and ``~/.innova-mcp``). Override the root
with ``PBI_MONITOR_HOME`` (or legacy ``PBIMON_ROOT``).
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ACCOUNT = "reportes.magallanes@aquachile.com"
DEFAULT_STALE_HOURS = 36.0
DEFAULT_SCHEDULE_GRACE_HOURS = 2.0
DEFAULT_HOME_DIRNAME = ".pbi-monitor-mcp"


def _default_home() -> Path:
    return (Path.home() / DEFAULT_HOME_DIRNAME).resolve()


def _resolve_root(raw: str | None) -> Path:
    if raw:
        return Path(raw).expanduser().resolve()
    return _default_home()


def _env_path(name: str, default: Path, root: Path) -> Path:
    raw = os.environ.get(name)
    if not raw:
        return default.resolve()
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = root / path
    return path.resolve()


def _env_str(name: str, default: str) -> str:
    raw = os.environ.get(name)
    return raw if raw not in (None, "") else default


def _env_str_any(names: tuple[str, ...], default: str) -> str:
    for name in names:
        raw = os.environ.get(name)
        if raw not in (None, ""):
            return raw
    return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw in (None, ""):
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _memory_db_path(root: Path) -> Path:
    raw = os.environ.get("PBI_MEMORY_DB") or os.environ.get("PBIMON_DB_PATH")
    if raw:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = root / path
        return path.resolve()
    return (root / "memory" / "pbi_memory.db").resolve()


@dataclass(frozen=True)
class Config:
    """Resolved runtime configuration. All paths are absolute."""

    root: Path
    state_dir: Path
    incidents_dir: Path
    fixes_dir: Path
    db_path: Path
    inventory_path: Path
    probes_dir: Path
    fab_cmd: str
    account: str
    stale_hours: float
    schedule_grace_hours: float

    @classmethod
    def load(cls, root: str | Path | None = None) -> "Config":
        env_root = os.environ.get("PBI_MONITOR_HOME") or os.environ.get("PBIMON_ROOT")
        resolved_root = _resolve_root(str(root) if root else env_root)
        state_dir = _env_path("PBIMON_STATE_DIR", resolved_root / "state", resolved_root)
        incidents_dir = _env_path("PBIMON_INCIDENTS_DIR", resolved_root / "incidents", resolved_root)
        fixes_dir = _env_path("PBIMON_FIXES_DIR", state_dir / "fixes", resolved_root)
        db_path = _memory_db_path(resolved_root)
        inventory_path = _env_path(
            "PBIMON_INVENTORY_PATH", state_dir / "fabric_inventory.json", resolved_root
        )
        probes_dir = _env_path("PBIMON_PROBES_DIR", state_dir / "probes", resolved_root)
        default_fab = "fab.cmd" if sys.platform == "win32" else "fab"
        return cls(
            root=resolved_root,
            state_dir=state_dir,
            incidents_dir=incidents_dir,
            fixes_dir=fixes_dir,
            db_path=db_path,
            inventory_path=inventory_path,
            probes_dir=probes_dir,
            fab_cmd=_env_str_any(("PBI_FAB_CMD", "PBIMON_FAB_CMD"), default_fab),
            account=_env_str("PBIMON_ACCOUNT", DEFAULT_ACCOUNT),
            stale_hours=_env_float("PBIMON_STALE_HOURS", DEFAULT_STALE_HOURS),
            schedule_grace_hours=_env_float("PBIMON_SCHEDULE_GRACE_HOURS", DEFAULT_SCHEDULE_GRACE_HOURS),
        )

    @property
    def graph_dir(self) -> Path:
        return self.root / "graph"

    @property
    def definitions_dir(self) -> Path:
        return self.state_dir / "definitions"

    @property
    def memory_dir(self) -> Path:
        return self.root / "memory"
