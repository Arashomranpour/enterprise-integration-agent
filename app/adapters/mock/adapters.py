"""Mock CRM, ERP, ticketing and email systems that satisfy the adapter protocols."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select

from app.adapters.base import (
    Customer,
    EmailReceipt,
    InteractionReceipt,
    NotFoundError,
    Order,
    OrderItem,
    OrderList,
    RefundResult,
    ReplacementResult,
    StockLevel,
    Ticket,
    TicketComment,
    ValidationFailed,
)
from app.adapters.mock.store import (
    CrmCustomer,
    CrmInteraction,
    ErpOrder,
    ErpStock,
    ErpTransaction,
    MockStore,
    OutboxEmail,
    TkTicket,
)


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(dt: datetime | None) -> datetime | None:
    # SQLite drops tzinfo; everything stored is UTC.
    return dt.replace(tzinfo=UTC) if dt is not None and dt.tzinfo is None else dt


class _MockBase:
    def __init__(self, store: MockStore):
        self.store = store

    async def _session(self):
        await self.store.ensure_ready()
        return self.store.sessionmaker()


class MockCRMAdapter(_MockBase):
    system = "crm"

    @staticmethod
    def _to_model(row: CrmCustomer) -> Customer:
        return Customer(
            id=row.id,
            name=row.name,
            email=row.email,
            tier=row.tier,
            account_status=row.account_status,
            lifetime_value=row.lifetime_value,
            customer_since=_aware(row.customer_since),
            open_complaints_90d=row.open_complaints_90d,
            notes=list(row.notes or []),
        )

    async def get_customer(self, customer_id: str) -> Customer:
        async with await self._session() as s:
            row = await s.get(CrmCustomer, customer_id)
            if row is None:
                raise NotFoundError(self.system, f"customer {customer_id} not found")
            return self._to_model(row)

    async def find_customer_by_email(self, email: str) -> Customer:
        async with await self._session() as s:
            row = (
                await s.execute(select(CrmCustomer).where(func.lower(CrmCustomer.email) == email.strip().lower()))
            ).scalar_one_or_none()
            if row is None:
                raise NotFoundError(self.system, f"no customer with email {email}")
            return self._to_model(row)

    async def log_interaction(self, customer_id: str, summary: str) -> InteractionReceipt:
        async with await self._session() as s, s.begin():
            if await s.get(CrmCustomer, customer_id) is None:
                raise NotFoundError(self.system, f"customer {customer_id} not found")
            iid = f"INT-{uuid.uuid4().hex[:10]}"
            s.add(CrmInteraction(id=iid, customer_id=customer_id, summary=summary, created_at=_now()))
            return InteractionReceipt(interaction_id=iid, customer_id=customer_id)


class MockERPAdapter(_MockBase):
    system = "erp"

    @staticmethod
    def _to_model(row: ErpOrder) -> Order:
        return Order(
            id=row.id,
            customer_id=row.customer_id,
            status=row.status,
            placed_at=_aware(row.placed_at),
            delivered_at=_aware(row.delivered_at),
            items=[OrderItem(**i) for i in row.items],
            total=row.total,
            currency=row.currency,
            refunded_amount=row.refunded_amount,
            payment_method=row.payment_method,
        )

    async def get_order(self, order_id: str) -> Order:
        async with await self._session() as s:
            row = await s.get(ErpOrder, order_id.upper())
            if row is None:
                raise NotFoundError(self.system, f"order {order_id} not found")
            return self._to_model(row)

    async def list_orders(self, customer_id: str) -> OrderList:
        async with await self._session() as s:
            rows = (
                await s.execute(
                    select(ErpOrder).where(ErpOrder.customer_id == customer_id).order_by(ErpOrder.placed_at.desc())
                )
            ).scalars()
            return OrderList(orders=[self._to_model(r) for r in rows])

    async def check_stock(self, sku: str) -> StockLevel:
        async with await self._session() as s:
            row = await s.get(ErpStock, sku)
            return StockLevel(sku=sku, available=row.available if row else 0)

    async def issue_refund(self, order_id: str, amount: float, reason: str, idempotency_key: str) -> RefundResult:
        async with await self._session() as s, s.begin():
            prior = await s.get(ErpTransaction, idempotency_key)
            if prior is not None:
                return RefundResult(**prior.payload, idempotent_replay=True)
            order = await s.get(ErpOrder, order_id, with_for_update=True)
            if order is None:
                raise NotFoundError(self.system, f"order {order_id} not found")
            if amount <= 0:
                raise ValidationFailed(self.system, "refund amount must be positive")
            remaining = round(order.total - order.refunded_amount, 2)
            if amount > remaining + 1e-9:
                raise ValidationFailed(self.system, f"refund {amount:.2f} exceeds refundable balance {remaining:.2f}")
            order.refunded_amount = round(order.refunded_amount + amount, 2)
            result = RefundResult(
                refund_id=f"RF-{uuid.uuid4().hex[:10]}", order_id=order_id, amount=round(amount, 2), status="completed"
            )
            s.add(
                ErpTransaction(
                    idempotency_key=idempotency_key,
                    kind="refund",
                    ref_id=result.refund_id,
                    order_id=order_id,
                    payload=result.model_dump(exclude={"idempotent_replay"}),
                    created_at=_now(),
                )
            )
            return result

    async def create_replacement(
        self, order_id: str, skus: list[str], reason: str, idempotency_key: str
    ) -> ReplacementResult:
        async with await self._session() as s, s.begin():
            prior = await s.get(ErpTransaction, idempotency_key)
            if prior is not None:
                return ReplacementResult(**prior.payload, idempotent_replay=True)
            order = await s.get(ErpOrder, order_id)
            if order is None:
                raise NotFoundError(self.system, f"order {order_id} not found")
            items = (
                [OrderItem(**i) for i in order.items if i["sku"] in skus]
                if skus
                else [OrderItem(**i) for i in order.items]
            )
            if not items:
                raise ValidationFailed(self.system, f"none of {skus} are on order {order_id}")
            for it in items:
                stock = await s.get(ErpStock, it.sku, with_for_update=True)
                if stock is None or stock.available < it.quantity:
                    raise ValidationFailed(self.system, f"{it.sku} is out of stock")
                stock.available -= it.quantity
            new_id = f"ORD-R{uuid.uuid4().hex[:6].upper()}"
            s.add(
                ErpOrder(
                    id=new_id,
                    customer_id=order.customer_id,
                    status="processing",
                    placed_at=_now(),
                    items=[i.model_dump() for i in items],
                    total=0.0,
                    payment_method="replacement",
                )
            )
            result = ReplacementResult(replacement_order_id=new_id, original_order_id=order_id, items=items)
            s.add(
                ErpTransaction(
                    idempotency_key=idempotency_key,
                    kind="replacement",
                    ref_id=new_id,
                    order_id=order_id,
                    payload=result.model_dump(mode="json", exclude={"idempotent_replay"}),
                    created_at=_now(),
                )
            )
            return result


class MockTicketingAdapter(_MockBase):
    system = "ticketing"

    @staticmethod
    def _to_model(row: TkTicket) -> Ticket:
        return Ticket(
            id=row.id,
            customer_id=row.customer_id,
            customer_email=row.customer_email,
            subject=row.subject,
            body=row.body,
            status=row.status,
            priority=row.priority,
            order_id=row.order_id,
            channel=row.channel,
            comments=[TicketComment(**c) for c in (row.comments or [])],
        )

    async def create_ticket(
        self,
        customer_email: str,
        subject: str,
        body: str,
        channel: str = "web",
        order_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> Ticket:
        async with await self._session() as s, s.begin():
            if idempotency_key:
                prior = (
                    await s.execute(select(TkTicket).where(TkTicket.idempotency_key == idempotency_key))
                ).scalar_one_or_none()
                if prior is not None:
                    return self._to_model(prior)
            row = TkTicket(
                id=f"TCK-{uuid.uuid4().hex[:8].upper()}",
                customer_email=customer_email,
                subject=subject,
                body=body,
                channel=channel,
                order_id=order_id,
                comments=[],
                idempotency_key=idempotency_key,
            )
            s.add(row)
            await s.flush()
            return self._to_model(row)

    async def _get_row(self, s, ticket_id: str) -> TkTicket:
        row = await s.get(TkTicket, ticket_id)
        if row is None:
            raise NotFoundError(self.system, f"ticket {ticket_id} not found")
        return row

    async def get_ticket(self, ticket_id: str) -> Ticket:
        async with await self._session() as s:
            return self._to_model(await self._get_row(s, ticket_id))

    async def add_comment(self, ticket_id: str, body: str, internal: bool = True, author: str = "agent") -> Ticket:
        async with await self._session() as s, s.begin():
            row = await self._get_row(s, ticket_id)
            row.comments = [
                *(row.comments or []),
                {"author": author, "body": body, "internal": internal, "created_at": _now().isoformat()},
            ]
            return self._to_model(row)

    async def update_ticket(
        self,
        ticket_id: str,
        status: str | None = None,
        priority: str | None = None,
        customer_id: str | None = None,
        order_id: str | None = None,
    ) -> Ticket:
        allowed_status = {"open", "pending", "needs_human", "resolved", "closed"}
        async with await self._session() as s, s.begin():
            row = await self._get_row(s, ticket_id)
            if status is not None:
                if status not in allowed_status:
                    raise ValidationFailed(self.system, f"invalid status {status}")
                row.status = status
            if priority is not None:
                row.priority = priority
            if customer_id is not None:
                row.customer_id = customer_id
            if order_id is not None:
                row.order_id = order_id
            return self._to_model(row)


class MockEmailAdapter(_MockBase):
    """Writes to an outbox table instead of sending. Swap for SES/SendGrid in production."""

    system = "email"

    async def send_email(self, to: str, subject: str, body: str, idempotency_key: str) -> EmailReceipt:
        async with await self._session() as s, s.begin():
            prior = await s.get(OutboxEmail, idempotency_key)
            if prior is not None:
                return EmailReceipt(
                    message_id=prior.message_id, to=prior.to, subject=prior.subject, idempotent_replay=True
                )
            mid = f"MSG-{uuid.uuid4().hex[:10]}"
            s.add(
                OutboxEmail(
                    idempotency_key=idempotency_key, message_id=mid, to=to, subject=subject, body=body, sent_at=_now()
                )
            )
            return EmailReceipt(message_id=mid, to=to, subject=subject)
