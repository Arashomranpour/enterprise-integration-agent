"""Adapters that reach a system through its MCP server.

They satisfy the same protocols as the direct adapters, so the agent can't tell the difference:
CRM_ADAPTER=mcp + CRM_MCP_URL points the agent at whatever adapter the CRM MCP server wraps.
"""

from __future__ import annotations

import json
from typing import Any, TypeVar

from mcp import Client
from pydantic import BaseModel

from app.adapters.base import (
    Customer,
    EmailReceipt,
    IntegrationError,
    InteractionReceipt,
    Order,
    OrderList,
    RefundResult,
    ReplacementResult,
    StockLevel,
    Ticket,
    TransientError,
    error_from_dict,
)

M = TypeVar("M", bound=BaseModel)


class McpToolCaller:
    """Calls one MCP server. `server` is a Streamable HTTP URL, or an MCPServer instance (in-process, tests)."""

    def __init__(self, system: str, server: Any, timeout: float = 10.0):
        self.system = system
        self.server = server
        self.timeout = timeout

    async def call(self, tool: str, args: dict[str, Any], model: type[M]) -> M:
        args = {k: v for k, v in args.items() if v is not None}
        try:
            async with Client(self.server, read_timeout_seconds=self.timeout) as client:
                result = await client.call_tool(tool, args)
        except IntegrationError:
            raise
        except Exception as exc:  # connection refused, timeouts, protocol errors
            raise TransientError(self.system, f"MCP server unavailable: {type(exc).__name__}") from exc
        if result.is_error:
            text = " ".join(getattr(c, "text", "") for c in result.content)
            raise self._parse_error(text)
        data = result.structured_content
        if data is None:
            text = " ".join(getattr(c, "text", "") for c in result.content)
            data = json.loads(text)
        if isinstance(data, dict) and set(data) == {"result"}:
            data = data["result"]
        return model.model_validate(data)

    def _parse_error(self, text: str) -> IntegrationError:
        start = text.find("{")
        if start >= 0:
            try:
                return error_from_dict(json.loads(text[start:]))
            except (ValueError, TypeError):
                pass
        return IntegrationError(self.system, text or "MCP tool failed")


class McpCRMAdapter:
    system = "crm"

    def __init__(self, server: Any, timeout: float = 10.0):
        self._mcp = McpToolCaller(self.system, server, timeout)

    async def get_customer(self, customer_id: str) -> Customer:
        return await self._mcp.call("get_customer", {"customer_id": customer_id}, Customer)

    async def find_customer_by_email(self, email: str) -> Customer:
        return await self._mcp.call("find_customer_by_email", {"email": email}, Customer)

    async def log_interaction(self, customer_id: str, summary: str) -> InteractionReceipt:
        return await self._mcp.call(
            "log_interaction", {"customer_id": customer_id, "summary": summary}, InteractionReceipt
        )


class McpERPAdapter:
    system = "erp"

    def __init__(self, server: Any, timeout: float = 10.0):
        self._mcp = McpToolCaller(self.system, server, timeout)

    async def get_order(self, order_id: str) -> Order:
        return await self._mcp.call("get_order", {"order_id": order_id}, Order)

    async def list_orders(self, customer_id: str) -> OrderList:
        return await self._mcp.call("list_orders", {"customer_id": customer_id}, OrderList)

    async def check_stock(self, sku: str) -> StockLevel:
        return await self._mcp.call("check_stock", {"sku": sku}, StockLevel)

    async def issue_refund(self, order_id: str, amount: float, reason: str, idempotency_key: str) -> RefundResult:
        return await self._mcp.call(
            "issue_refund",
            {"order_id": order_id, "amount": amount, "reason": reason, "idempotency_key": idempotency_key},
            RefundResult,
        )

    async def create_replacement(
        self, order_id: str, skus: list[str], reason: str, idempotency_key: str
    ) -> ReplacementResult:
        return await self._mcp.call(
            "create_replacement",
            {"order_id": order_id, "skus": skus, "reason": reason, "idempotency_key": idempotency_key},
            ReplacementResult,
        )


class McpTicketingAdapter:
    system = "ticketing"

    def __init__(self, server: Any, timeout: float = 10.0):
        self._mcp = McpToolCaller(self.system, server, timeout)

    async def create_ticket(
        self,
        customer_email: str,
        subject: str,
        body: str,
        channel: str = "web",
        order_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> Ticket:
        return await self._mcp.call(
            "create_ticket",
            {
                "customer_email": customer_email,
                "subject": subject,
                "body": body,
                "channel": channel,
                "order_id": order_id,
                "idempotency_key": idempotency_key,
            },
            Ticket,
        )

    async def get_ticket(self, ticket_id: str) -> Ticket:
        return await self._mcp.call("get_ticket", {"ticket_id": ticket_id}, Ticket)

    async def add_comment(self, ticket_id: str, body: str, internal: bool = True, author: str = "agent") -> Ticket:
        return await self._mcp.call(
            "add_comment", {"ticket_id": ticket_id, "body": body, "internal": internal, "author": author}, Ticket
        )

    async def update_ticket(
        self,
        ticket_id: str,
        status: str | None = None,
        priority: str | None = None,
        customer_id: str | None = None,
        order_id: str | None = None,
    ) -> Ticket:
        return await self._mcp.call(
            "update_ticket",
            {
                "ticket_id": ticket_id,
                "status": status,
                "priority": priority,
                "customer_id": customer_id,
                "order_id": order_id,
            },
            Ticket,
        )


class McpEmailAdapter:
    """Email goes through the ticketing MCP server (helpdesks usually own outbound customer mail)."""

    system = "email"

    def __init__(self, server: Any, timeout: float = 10.0):
        self._mcp = McpToolCaller(self.system, server, timeout)

    async def send_email(self, to: str, subject: str, body: str, idempotency_key: str) -> EmailReceipt:
        return await self._mcp.call(
            "send_email",
            {"to": to, "subject": subject, "body": body, "idempotency_key": idempotency_key},
            EmailReceipt,
        )
