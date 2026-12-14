"""MCP servers for CRM, ERP and ticketing.

Each server exposes one system's adapter as MCP tools. The server does not care which adapter it wraps:
`python -m app.mcp_servers crm` serves the mock CRM by default, or HubSpot when CRM_BACKEND=hubspot.
Any MCP client (this agent, Claude Desktop, another team's agent) gets the same tools.
"""

from __future__ import annotations

import functools
import json
from collections.abc import Awaitable, Callable

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from app.adapters.base import (
    CRMAdapter,
    Customer,
    EmailAdapter,
    EmailReceipt,
    ERPAdapter,
    IntegrationError,
    InteractionReceipt,
    Order,
    OrderList,
    RefundResult,
    ReplacementResult,
    StockLevel,
    Ticket,
    TicketingAdapter,
)


def _translate_errors[**P, R](fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Ship IntegrationErrors to the client as JSON, so it can rebuild the same error type."""

    @functools.wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return await fn(*args, **kwargs)
        except IntegrationError as exc:
            raise ToolError(json.dumps(exc.to_dict())) from exc

    return wrapper


def build_crm_server(crm: CRMAdapter) -> MCPServer:
    server = MCPServer("crm", instructions="Customer records: look up customers and log interactions.")

    @server.tool(description="Get a customer by CRM id.")
    @_translate_errors
    async def get_customer(customer_id: str) -> Customer:
        return await crm.get_customer(customer_id)

    @server.tool(description="Find a customer by email address.")
    @_translate_errors
    async def find_customer_by_email(email: str) -> Customer:
        return await crm.find_customer_by_email(email)

    @server.tool(description="Record an interaction/note on the customer's timeline.")
    @_translate_errors
    async def log_interaction(customer_id: str, summary: str) -> InteractionReceipt:
        return await crm.log_interaction(customer_id, summary)

    return server


def build_erp_server(erp: ERPAdapter) -> MCPServer:
    server = MCPServer("erp", instructions="Orders, stock, refunds and replacements.")

    @server.tool(description="Get an order by id.")
    @_translate_errors
    async def get_order(order_id: str) -> Order:
        return await erp.get_order(order_id)

    @server.tool(description="List a customer's orders, newest first.")
    @_translate_errors
    async def list_orders(customer_id: str) -> OrderList:
        return await erp.list_orders(customer_id)

    @server.tool(description="Check available stock for a SKU.")
    @_translate_errors
    async def check_stock(sku: str) -> StockLevel:
        return await erp.check_stock(sku)

    @server.tool(description="Refund part or all of an order. Idempotent per idempotency_key.")
    @_translate_errors
    async def issue_refund(order_id: str, amount: float, reason: str, idempotency_key: str) -> RefundResult:
        return await erp.issue_refund(order_id, amount, reason, idempotency_key)

    @server.tool(description="Ship replacement items for an order. Idempotent per idempotency_key.")
    @_translate_errors
    async def create_replacement(
        order_id: str, skus: list[str], reason: str, idempotency_key: str
    ) -> ReplacementResult:
        return await erp.create_replacement(order_id, skus, reason, idempotency_key)

    return server


def build_ticketing_server(ticketing: TicketingAdapter, email: EmailAdapter | None = None) -> MCPServer:
    server = MCPServer("ticketing", instructions="Support tickets and customer email.")

    @server.tool(description="Open a support ticket. Idempotent per idempotency_key.")
    @_translate_errors
    async def create_ticket(
        customer_email: str,
        subject: str,
        body: str,
        channel: str = "web",
        order_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> Ticket:
        return await ticketing.create_ticket(customer_email, subject, body, channel, order_id, idempotency_key)

    @server.tool(description="Get a ticket by id.")
    @_translate_errors
    async def get_ticket(ticket_id: str) -> Ticket:
        return await ticketing.get_ticket(ticket_id)

    @server.tool(description="Add a comment to a ticket (internal note or public reply).")
    @_translate_errors
    async def add_comment(ticket_id: str, body: str, internal: bool = True, author: str = "agent") -> Ticket:
        return await ticketing.add_comment(ticket_id, body, internal, author)

    @server.tool(description="Update a ticket's status, priority, customer or order link.")
    @_translate_errors
    async def update_ticket(
        ticket_id: str,
        status: str | None = None,
        priority: str | None = None,
        customer_id: str | None = None,
        order_id: str | None = None,
    ) -> Ticket:
        return await ticketing.update_ticket(ticket_id, status, priority, customer_id, order_id)

    if email is not None:

        @server.tool(description="Send an email to a customer. Idempotent per idempotency_key.")
        @_translate_errors
        async def send_email(to: str, subject: str, body: str, idempotency_key: str) -> EmailReceipt:
            return await email.send_email(to, subject, body, idempotency_key)

    return server
