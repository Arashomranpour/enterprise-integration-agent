"""The integration contract.

The agent only ever talks to these protocols and domain models. A customer replaces the mock CRM with
Salesforce or HubSpot by writing one class that satisfies `CRMAdapter` (mapping their fields onto
`Customer`) and pointing CRM_ADAPTER at it. Nothing in the agent, the API or the MCP servers changes.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field

# --------------------------------------------------------------------------------------------------
# Domain models (system-neutral)
# --------------------------------------------------------------------------------------------------


class Customer(BaseModel):
    id: str
    name: str
    email: str
    tier: Literal["standard", "gold", "platinum"] = "standard"
    account_status: Literal["active", "suspended", "closed"] = "active"
    lifetime_value: float = 0.0
    customer_since: datetime | None = None
    open_complaints_90d: int = 0
    notes: list[str] = Field(default_factory=list)


class OrderItem(BaseModel):
    sku: str
    name: str
    quantity: int
    unit_price: float


class Order(BaseModel):
    id: str
    customer_id: str
    status: Literal["processing", "shipped", "delivered", "cancelled", "returned"]
    placed_at: datetime
    delivered_at: datetime | None = None
    items: list[OrderItem]
    total: float
    currency: str = "USD"
    refunded_amount: float = 0.0
    payment_method: str = "card"


class OrderList(BaseModel):
    orders: list[Order]


class StockLevel(BaseModel):
    sku: str
    available: int


class RefundResult(BaseModel):
    refund_id: str
    order_id: str
    amount: float
    status: Literal["pending", "completed"]
    idempotent_replay: bool = False


class ReplacementResult(BaseModel):
    replacement_order_id: str
    original_order_id: str
    items: list[OrderItem]
    idempotent_replay: bool = False


class TicketComment(BaseModel):
    author: str
    body: str
    internal: bool = True
    created_at: datetime | None = None


class Ticket(BaseModel):
    id: str
    customer_id: str | None = None
    customer_email: str
    subject: str
    body: str
    status: Literal["open", "pending", "needs_human", "resolved", "closed"] = "open"
    priority: Literal["low", "normal", "high", "urgent"] = "normal"
    order_id: str | None = None
    channel: str = "web"
    comments: list[TicketComment] = Field(default_factory=list)


class EmailReceipt(BaseModel):
    message_id: str
    to: str
    subject: str
    idempotent_replay: bool = False


class InteractionReceipt(BaseModel):
    interaction_id: str
    customer_id: str


# --------------------------------------------------------------------------------------------------
# Errors: adapters translate vendor errors into these, so retry/escalation logic is vendor-neutral.
# --------------------------------------------------------------------------------------------------


class IntegrationError(Exception):
    """A call to an external system failed."""

    kind = "integration_error"

    def __init__(self, system: str, message: str, *, retryable: bool = False):
        super().__init__(f"[{system}] {message}")
        self.system = system
        self.message = message
        self.retryable = retryable

    def to_dict(self) -> dict:
        return {"kind": self.kind, "system": self.system, "message": self.message, "retryable": self.retryable}


class NotFoundError(IntegrationError):
    kind = "not_found"

    def __init__(self, system: str, message: str):
        super().__init__(system, message, retryable=False)


class TransientError(IntegrationError):
    """Timeouts, 429s, 5xx: safe to retry."""

    kind = "transient"

    def __init__(self, system: str, message: str):
        super().__init__(system, message, retryable=True)


class ValidationFailed(IntegrationError):
    """The system refused the request (bad input, business rule): retrying won't help."""

    kind = "validation"

    def __init__(self, system: str, message: str):
        super().__init__(system, message, retryable=False)


ERROR_KINDS: dict[str, type[IntegrationError]] = {
    "not_found": NotFoundError,
    "transient": TransientError,
    "validation": ValidationFailed,
}


def error_from_dict(d: dict) -> IntegrationError:
    cls = ERROR_KINDS.get(d.get("kind", ""))
    if cls is None:
        return IntegrationError(d.get("system", "unknown"), d.get("message", ""), retryable=d.get("retryable", False))
    return cls(d.get("system", "unknown"), d.get("message", ""))


# --------------------------------------------------------------------------------------------------
# Adapter protocols
# --------------------------------------------------------------------------------------------------


@runtime_checkable
class CRMAdapter(Protocol):
    system: str

    async def get_customer(self, customer_id: str) -> Customer: ...

    async def find_customer_by_email(self, email: str) -> Customer: ...

    async def log_interaction(self, customer_id: str, summary: str) -> InteractionReceipt: ...


@runtime_checkable
class ERPAdapter(Protocol):
    system: str

    async def get_order(self, order_id: str) -> Order: ...

    async def list_orders(self, customer_id: str) -> OrderList: ...

    async def check_stock(self, sku: str) -> StockLevel: ...

    async def issue_refund(self, order_id: str, amount: float, reason: str, idempotency_key: str) -> RefundResult: ...

    async def create_replacement(
        self, order_id: str, skus: list[str], reason: str, idempotency_key: str
    ) -> ReplacementResult: ...


@runtime_checkable
class TicketingAdapter(Protocol):
    system: str

    async def create_ticket(
        self,
        customer_email: str,
        subject: str,
        body: str,
        channel: str = "web",
        order_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> Ticket: ...

    async def get_ticket(self, ticket_id: str) -> Ticket: ...

    async def add_comment(self, ticket_id: str, body: str, internal: bool = True, author: str = "agent") -> Ticket: ...

    async def update_ticket(
        self,
        ticket_id: str,
        status: str | None = None,
        priority: str | None = None,
        customer_id: str | None = None,
        order_id: str | None = None,
    ) -> Ticket: ...


@runtime_checkable
class EmailAdapter(Protocol):
    system: str

    async def send_email(self, to: str, subject: str, body: str, idempotency_key: str) -> EmailReceipt: ...
