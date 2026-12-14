"""One contract, many adapters. Any adapter a customer plugs in (Salesforce, HubSpot, SAP...) should pass this.

Here it runs against the mock adapters directly and against the same mocks reached through MCP servers,
which proves the agent can switch transports without noticing.
"""

from __future__ import annotations

import pytest

from app.adapters.base import (
    CRMAdapter,
    EmailAdapter,
    ERPAdapter,
    NotFoundError,
    TicketingAdapter,
    ValidationFailed,
)
from app.adapters.mcp_client import McpCRMAdapter, McpEmailAdapter, McpERPAdapter, McpTicketingAdapter
from app.adapters.mock.adapters import MockCRMAdapter, MockEmailAdapter, MockERPAdapter, MockTicketingAdapter
from app.mcp_servers.servers import build_crm_server, build_erp_server, build_ticketing_server


@pytest.fixture(params=["direct", "mcp"])
def systems(request, store):
    crm, erp = MockCRMAdapter(store), MockERPAdapter(store)
    ticketing, email = MockTicketingAdapter(store), MockEmailAdapter(store)
    if request.param == "mcp":
        tk_server = build_ticketing_server(ticketing, email)
        crm = McpCRMAdapter(build_crm_server(crm))
        erp = McpERPAdapter(build_erp_server(erp))
        ticketing, email = McpTicketingAdapter(tk_server), McpEmailAdapter(tk_server)
    return crm, erp, ticketing, email


async def test_protocols(systems):
    crm, erp, ticketing, email = systems
    assert isinstance(crm, CRMAdapter) and isinstance(erp, ERPAdapter)
    assert isinstance(ticketing, TicketingAdapter) and isinstance(email, EmailAdapter)


async def test_crm(systems):
    crm, *_ = systems
    c = await crm.find_customer_by_email("Maria.Lopez@example.com")
    assert c.id == "CUST-1001" and c.tier == "gold"
    assert (await crm.get_customer("CUST-1001")).email == c.email
    receipt = await crm.log_interaction("CUST-1001", "test note")
    assert receipt.customer_id == "CUST-1001"
    with pytest.raises(NotFoundError):
        await crm.get_customer("CUST-404")
    with pytest.raises(NotFoundError):
        await crm.find_customer_by_email("nobody@example.com")


async def test_erp_reads(systems):
    _, erp, *_ = systems
    order = await erp.get_order("ORD-5001")
    assert order.customer_id == "CUST-1001" and order.items[0].sku == "SKU-BLND-01"
    orders = (await erp.list_orders("CUST-1001")).orders
    assert [o.id for o in orders][0] == "ORD-5001"
    assert (await erp.check_stock("SKU-KETL-09")).available == 0
    with pytest.raises(NotFoundError):
        await erp.get_order("ORD-0000")


async def test_refund_is_idempotent_and_bounded(systems):
    _, erp, *_ = systems
    first = await erp.issue_refund("ORD-5002", 89.00, "wrong item", "key-1")
    again = await erp.issue_refund("ORD-5002", 89.00, "wrong item", "key-1")
    assert again.refund_id == first.refund_id and again.idempotent_replay
    assert (await erp.get_order("ORD-5002")).refunded_amount == 89.00
    with pytest.raises(ValidationFailed):
        await erp.issue_refund("ORD-5002", 1.00, "again", "key-2")  # nothing left to refund


async def test_replacement(systems):
    _, erp, *_ = systems
    r = await erp.create_replacement("ORD-5001", ["SKU-BLND-01"], "damaged", "rep-1")
    assert r.replacement_order_id.startswith("ORD-R")
    assert (await erp.check_stock("SKU-BLND-01")).available == 11
    assert (await erp.create_replacement("ORD-5001", ["SKU-BLND-01"], "damaged", "rep-1")).idempotent_replay
    with pytest.raises(ValidationFailed):
        await erp.create_replacement("ORD-5007", ["SKU-KETL-09"], "damaged", "rep-2")  # out of stock


async def test_ticketing_and_email(systems):
    *_, ticketing, email = systems
    t = await ticketing.create_ticket("a@example.com", "Broken", "It broke", idempotency_key="t-1")
    assert (await ticketing.create_ticket("a@example.com", "Broken", "It broke", idempotency_key="t-1")).id == t.id
    t = await ticketing.add_comment(t.id, "hello", internal=False)
    t = await ticketing.update_ticket(t.id, status="resolved", order_id="ORD-5001")
    assert t.status == "resolved" and t.order_id == "ORD-5001" and t.comments[0].body == "hello"
    with pytest.raises(ValidationFailed):
        await ticketing.update_ticket(t.id, status="bogus")
    m1 = await email.send_email("a@example.com", "Hi", "Body", "e-1")
    m2 = await email.send_email("a@example.com", "Hi", "Body", "e-1")
    assert m1.message_id == m2.message_id and m2.idempotent_replay
