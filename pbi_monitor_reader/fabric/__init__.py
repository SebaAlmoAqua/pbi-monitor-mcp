"""Read-only Power BI / Fabric inventory collector for pbimon.

The public entry point is ``python -m pbimon.fabric collect``.
"""

from .client import (
    FabApiError,
    FabAuthError,
    FabClient,
    FabClientError,
    FabCliError,
    FabError,
    FabNotFoundError,
    FabParseError,
    FabRateLimitError,
    FabTimeoutError,
    resolve_fab_cmd,
)
from .collector import collect_inventory
from .definitions import export_model_definition, parse_model_definition

__all__ = [
    "FabApiError",
    "FabAuthError",
    "FabClient",
    "FabClientError",
    "FabCliError",
    "FabError",
    "FabNotFoundError",
    "FabParseError",
    "FabRateLimitError",
    "FabTimeoutError",
    "collect_inventory",
    "export_model_definition",
    "parse_model_definition",
    "resolve_fab_cmd",
]
