"""Run one MCP server over Streamable HTTP.

    python -m app.mcp_servers crm --port 8101
    python -m app.mcp_servers erp --port 8102
    python -m app.mcp_servers ticketing --port 8103

The wrapped adapter comes from CRM_BACKEND / ERP_BACKEND / TICKETING_BACKEND (default: mock).
"""

from __future__ import annotations

import argparse
import os

from mcp.server.transport_security import TransportSecuritySettings

from app.adapters.registry import build_adapter
from app.config import get_settings
from app.mcp_servers.servers import build_crm_server, build_erp_server, build_ticketing_server


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("system", choices=["crm", "erp", "ticketing"])
    parser.add_argument("--host", default=os.environ.get("MCP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("MCP_PORT", "8101")))
    args = parser.parse_args()

    settings = get_settings()
    backend = os.environ.get(f"{args.system.upper()}_BACKEND", "mock")
    if backend == "mcp":
        raise SystemExit("an MCP server can't wrap another MCP adapter")

    if args.system == "crm":
        server = build_crm_server(build_adapter("crm", backend, settings))
    elif args.system == "erp":
        server = build_erp_server(build_adapter("erp", backend, settings))
    else:
        email_backend = os.environ.get("EMAIL_BACKEND", "mock")
        server = build_ticketing_server(
            build_adapter("ticketing", backend, settings), build_adapter("email", email_backend, settings)
        )

    # Inside a private network (docker / ECS service discovery) the Host header is the service name,
    # e.g. MCP_ALLOWED_HOSTS="mcp-crm:8101,localhost:8101". Unset keeps the SDK's localhost-only default.
    allowed = [h.strip() for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    security = TransportSecuritySettings(allowed_hosts=allowed) if allowed else None
    server.run(
        "streamable-http",
        host=args.host,
        port=args.port,
        stateless_http=True,
        json_response=True,
        transport_security=security,
    )


if __name__ == "__main__":
    main()
