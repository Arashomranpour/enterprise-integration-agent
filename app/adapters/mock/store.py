"""Storage for the mock systems. Each mock owns its own tables, like a separate vendor would."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import JSON, DateTime, Float, Integer, String, Text, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class MockBase(DeclarativeBase):
    pass


class CrmCustomer(MockBase):
    __tablename__ = "mock_crm_customers"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    email: Mapped[str] = mapped_column(String(256), unique=True, index=True)
    tier: Mapped[str] = mapped_column(String(16))
    account_status: Mapped[str] = mapped_column(String(16), default="active")
    lifetime_value: Mapped[float] = mapped_column(Float, default=0)
    customer_since: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    open_complaints_90d: Mapped[int] = mapped_column(Integer, default=0)
    notes: Mapped[list[Any]] = mapped_column(JSON, default=list)


class CrmInteraction(MockBase):
    __tablename__ = "mock_crm_interactions"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    customer_id: Mapped[str] = mapped_column(String(32), index=True)
    summary: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ErpOrder(MockBase):
    __tablename__ = "mock_erp_orders"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    customer_id: Mapped[str] = mapped_column(String(32), index=True)
    status: Mapped[str] = mapped_column(String(16))
    placed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    items: Mapped[list[Any]] = mapped_column(JSON)
    total: Mapped[float] = mapped_column(Float)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    refunded_amount: Mapped[float] = mapped_column(Float, default=0)
    payment_method: Mapped[str] = mapped_column(String(16), default="card")


class ErpStock(MockBase):
    __tablename__ = "mock_erp_stock"
    sku: Mapped[str] = mapped_column(String(32), primary_key=True)
    available: Mapped[int] = mapped_column(Integer)


class ErpTransaction(MockBase):
    """Refunds and replacements, keyed by idempotency key so retries never double-pay."""

    __tablename__ = "mock_erp_transactions"
    idempotency_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    ref_id: Mapped[str] = mapped_column(String(40))
    order_id: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class TkTicket(MockBase):
    __tablename__ = "mock_tickets"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    customer_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    customer_email: Mapped[str] = mapped_column(String(256))
    subject: Mapped[str] = mapped_column(String(256))
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="open")
    priority: Mapped[str] = mapped_column(String(16), default="normal")
    order_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    channel: Mapped[str] = mapped_column(String(16), default="web")
    comments: Mapped[list[Any]] = mapped_column(JSON, default=list)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True, unique=True)


class OutboxEmail(MockBase):
    __tablename__ = "mock_email_outbox"
    idempotency_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    message_id: Mapped[str] = mapped_column(String(40))
    to: Mapped[str] = mapped_column(String(256))
    subject: Mapped[str] = mapped_column(String(256))
    body: Mapped[str] = mapped_column(Text)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MockStore:
    """One engine shared by all mock adapters in a process."""

    _instances: dict[str, MockStore] = {}

    def __init__(self, url: str, iam_region: str | None = None):
        if url.startswith("sqlite"):
            self.engine: AsyncEngine = create_async_engine(url, connect_args={"timeout": 30})
        else:
            self.engine = create_async_engine(url, pool_pre_ping=True)
            if iam_region:
                from app.db_auth import use_iam_auth

                use_iam_auth(self.engine, url, iam_region)
        self.sessionmaker = async_sessionmaker(self.engine, expire_on_commit=False)
        self._ready = False
        self._lock = asyncio.Lock()

    @classmethod
    def for_url(cls, url: str, iam_region: str | None = None) -> MockStore:
        if url not in cls._instances:
            cls._instances[url] = cls(url, iam_region)
        return cls._instances[url]

    async def ensure_ready(self) -> None:
        if self._ready:
            return
        async with self._lock:
            if self._ready:
                return
            async with self.engine.begin() as conn:
                await conn.run_sync(MockBase.metadata.create_all)
            await seed(self)
            self._ready = True


def _days_ago(n: int) -> datetime:
    return datetime.now(UTC) - timedelta(days=n)


async def seed(store: MockStore) -> None:
    """Idempotent demo data. Order dates are relative to today so policy windows stay meaningful."""
    async with store.sessionmaker() as s, s.begin():
        if (await s.execute(select(CrmCustomer.id).limit(1))).first():
            return
        s.add_all(
            [
                CrmCustomer(
                    id="CUST-1001",
                    name="Maria Lopez",
                    email="maria.lopez@example.com",
                    tier="gold",
                    lifetime_value=4210.50,
                    customer_since=_days_ago(900),
                    notes=["Prefers email contact."],
                ),
                CrmCustomer(
                    id="CUST-1002",
                    name="James Chen",
                    email="james.chen@example.com",
                    tier="standard",
                    lifetime_value=310.00,
                    customer_since=_days_ago(120),
                ),
                CrmCustomer(
                    id="CUST-1003",
                    name="Aisha Rahman",
                    email="aisha.rahman@example.com",
                    tier="platinum",
                    lifetime_value=18950.00,
                    customer_since=_days_ago(2100),
                ),
                CrmCustomer(
                    id="CUST-1004",
                    name="Tom Becker",
                    email="tom.becker@example.com",
                    tier="standard",
                    lifetime_value=95.00,
                    customer_since=_days_ago(40),
                    open_complaints_90d=4,
                    notes=["Multiple refund requests in the last quarter."],
                ),
                CrmCustomer(
                    id="CUST-1005",
                    name="Lena Novak",
                    email="lena.novak@example.com",
                    tier="standard",
                    account_status="suspended",
                    lifetime_value=60.00,
                    customer_since=_days_ago(300),
                ),
            ]
        )

        def item(sku: str, name: str, qty: int, price: float) -> dict:
            return {"sku": sku, "name": name, "quantity": qty, "unit_price": price}

        s.add_all(
            [
                # Damaged blender, delivered 5 days ago (in window).
                ErpOrder(
                    id="ORD-5001",
                    customer_id="CUST-1001",
                    status="delivered",
                    placed_at=_days_ago(9),
                    delivered_at=_days_ago(5),
                    items=[item("SKU-BLND-01", "ProBlend 900 Blender", 1, 129.99)],
                    total=129.99,
                ),
                # Wrong item, standard customer, recent.
                ErpOrder(
                    id="ORD-5002",
                    customer_id="CUST-1002",
                    status="delivered",
                    placed_at=_days_ago(6),
                    delivered_at=_days_ago(2),
                    items=[item("SKU-SHOE-42", "Trail Runner Shoe EU42", 1, 89.00)],
                    total=89.00,
                ),
                # Large order, platinum, still in transit and late.
                ErpOrder(
                    id="ORD-5003",
                    customer_id="CUST-1003",
                    status="shipped",
                    placed_at=_days_ago(16),
                    items=[
                        item("SKU-DESK-01", "Standing Desk Oak", 1, 649.00),
                        item("SKU-CHAIR-02", "Ergo Chair", 1, 399.00),
                    ],
                    total=1048.00,
                ),
                # Out of the 30-day window.
                ErpOrder(
                    id="ORD-5004",
                    customer_id="CUST-1002",
                    status="delivered",
                    placed_at=_days_ago(70),
                    delivered_at=_days_ago(64),
                    items=[item("SKU-LAMP-03", "Desk Lamp", 1, 45.00)],
                    total=45.00,
                ),
                # Frequent-complainer customer.
                ErpOrder(
                    id="ORD-5005",
                    customer_id="CUST-1004",
                    status="delivered",
                    placed_at=_days_ago(8),
                    delivered_at=_days_ago(3),
                    items=[item("SKU-HEAD-07", "Noise-Cancel Headphones", 1, 79.00)],
                    total=79.00,
                ),
                # Suspended account.
                ErpOrder(
                    id="ORD-5006",
                    customer_id="CUST-1005",
                    status="delivered",
                    placed_at=_days_ago(10),
                    delivered_at=_days_ago(4),
                    items=[item("SKU-MUG-01", "Ceramic Mug Set", 1, 24.00)],
                    total=24.00,
                ),
                # Out-of-stock item for a replacement request (gold, in window).
                ErpOrder(
                    id="ORD-5007",
                    customer_id="CUST-1001",
                    status="delivered",
                    placed_at=_days_ago(12),
                    delivered_at=_days_ago(7),
                    items=[item("SKU-KETL-09", "Glass Kettle", 1, 54.00)],
                    total=54.00,
                ),
            ]
        )
        s.add_all(
            [
                ErpStock(sku="SKU-BLND-01", available=12),
                ErpStock(sku="SKU-SHOE-42", available=3),
                ErpStock(sku="SKU-DESK-01", available=2),
                ErpStock(sku="SKU-CHAIR-02", available=5),
                ErpStock(sku="SKU-LAMP-03", available=20),
                ErpStock(sku="SKU-HEAD-07", available=8),
                ErpStock(sku="SKU-MUG-01", available=30),
                ErpStock(sku="SKU-KETL-09", available=0),
            ]
        )
