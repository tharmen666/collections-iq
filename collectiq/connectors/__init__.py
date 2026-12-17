"""Clean-Core ERP & external collections system connectors (stdlib only)."""
from __future__ import annotations

from .sap import (
    SUPPORTED_SOURCES,
    ConnectorError,
    format_sap_writeback,
    get_sample_sap_payloads,
    map_inbound_batch,
)
from . import hub

__all__ = [
    "SUPPORTED_SOURCES",
    "ConnectorError",
    "format_sap_writeback",
    "get_sample_sap_payloads",
    "map_inbound_batch",
    "hub",
]

