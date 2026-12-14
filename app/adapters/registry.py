"""Builds the adapter for each system from configuration. This is the only place that knows vendors."""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from typing import Any

from app.adapters.base import CRMAdapter, EmailAdapter, ERPAdapter, TicketingAdapter
from app.config import Settings


@dataclass
class Adapters:
    crm: CRMAdapter
    erp: ERPAdapter
    ticketing: TicketingAdapter
    email: EmailAdapter

    def describe(self) -> dict[str, str]:
        return {name: type(getattr(self, name)).__name__ for name in ("crm", "erp", "ticketing", "email")}


def _load_custom(path: str, settings: Settings) -> Any:
    """'package.module:ClassName' -> instance. The class may take `settings` as its only argument."""
    module_name, _, cls_name = path.partition(":")
    cls = getattr(importlib.import_module(module_name), cls_name)
    try:
        return cls(settings)
    except TypeError:
        return cls()


def build_adapter(system: str, name: str, settings: Settings) -> Any:
    from app.adapters import mcp_client
    from app.adapters.mock.adapters import MockCRMAdapter, MockEmailAdapter, MockERPAdapter, MockTicketingAdapter
    from app.adapters.mock.store import MockStore

    if ":" in name:
        return _load_custom(name, settings)

    timeout = settings.integration_timeout_s
    if name == "mock":
        store = MockStore.for_url(settings.effective_mock_database_url, settings.db_iam_region)
        return {
            "crm": MockCRMAdapter,
            "erp": MockERPAdapter,
            "ticketing": MockTicketingAdapter,
            "email": MockEmailAdapter,
        }[system](store)
    if name == "mcp":
        url = {
            "crm": settings.crm_mcp_url,
            "erp": settings.erp_mcp_url,
            "ticketing": settings.ticketing_mcp_url,
            "email": settings.ticketing_mcp_url,
        }[system]
        return {
            "crm": mcp_client.McpCRMAdapter,
            "erp": mcp_client.McpERPAdapter,
            "ticketing": mcp_client.McpTicketingAdapter,
            "email": mcp_client.McpEmailAdapter,
        }[system](url, timeout)
    if name == "mcp_local":
        # The real MCP protocol, with the mock systems' servers hosted in this process.
        from app.mcp_servers.servers import build_crm_server, build_erp_server, build_ticketing_server

        store = MockStore.for_url(settings.effective_mock_database_url, settings.db_iam_region)
        if system == "crm":
            return mcp_client.McpCRMAdapter(build_crm_server(MockCRMAdapter(store)), timeout)
        if system == "erp":
            return mcp_client.McpERPAdapter(build_erp_server(MockERPAdapter(store)), timeout)
        server = build_ticketing_server(MockTicketingAdapter(store), MockEmailAdapter(store))
        cls = mcp_client.McpTicketingAdapter if system == "ticketing" else mcp_client.McpEmailAdapter
        return cls(server, timeout)
    if name == "hubspot" and system == "crm":
        from app.adapters.hubspot import HubSpotCRMAdapter

        if settings.hubspot_access_token is None:
            raise ValueError("CRM_ADAPTER=hubspot needs HUBSPOT_ACCESS_TOKEN")
        return HubSpotCRMAdapter(settings.hubspot_access_token.get_secret_value(), settings.hubspot_base_url, timeout)
    raise ValueError(f"unknown {system} adapter {name!r}")


def build_adapters(settings: Settings) -> Adapters:
    adapters = Adapters(
        crm=build_adapter("crm", settings.crm_adapter, settings),
        erp=build_adapter("erp", settings.erp_adapter, settings),
        ticketing=build_adapter("ticketing", settings.ticketing_adapter, settings),
        email=build_adapter("email", settings.email_adapter, settings),
    )
    for system, proto in (
        ("crm", CRMAdapter),
        ("erp", ERPAdapter),
        ("ticketing", TicketingAdapter),
        ("email", EmailAdapter),
    ):
        if not isinstance(getattr(adapters, system), proto):
            raise TypeError(
                f"{system} adapter {type(getattr(adapters, system)).__name__} doesn't satisfy {proto.__name__}"
            )
    return adapters
