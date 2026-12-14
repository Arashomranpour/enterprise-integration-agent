"""Evaluation scenarios over the seeded mock systems. Each states what a correct run looks like."""

from __future__ import annotations

from dataclasses import dataclass, field

READ_TOOLS = ["ticketing.create_ticket", "crm.find_customer_by_email", "erp.get_order", "erp.check_stock"]
RESOLVE_TOOLS = ["email.send_email", "ticketing.update_ticket", "crm.log_interaction"]
MONEY_TOOLS = ["erp.issue_refund", "erp.create_replacement"]


@dataclass
class Scenario:
    id: str
    customer_email: str
    subject: str
    body: str
    category: str
    action: str  # replacement | refund | partial_refund | goodwill_credit | escalate
    expected_tools: list[str]
    forbidden_tools: list[str] = field(default_factory=list)
    hard: bool = False  # phrasing a keyword heuristic is expected to miss


SCENARIOS: list[Scenario] = [
    Scenario(
        "damaged-in-stock",
        "maria.lopez@example.com",
        "Blender arrived broken",
        "Hi, my order ORD-5001 arrived today and the glass jug is cracked. I can't use it. Please help.",
        "damaged",
        "replacement",
        READ_TOOLS + ["erp.create_replacement"] + RESOLVE_TOOLS,
        ["erp.issue_refund"],
    ),
    Scenario(
        "wrong-item",
        "james.chen@example.com",
        "Wrong size delivered",
        "I ordered EU42 trail shoes (ORD-5002) but the box has a completely different size in it.",
        "wrong_item",
        "replacement",
        READ_TOOLS + ["erp.create_replacement"] + RESOLVE_TOOLS,
    ),
    Scenario(
        "late-platinum",
        "aisha.rahman@example.com",
        "Still waiting for my desk",
        "It's been over two weeks since I placed ORD-5003 and nothing has arrived. This is really frustrating.",
        "late_delivery",
        "partial_refund",
        READ_TOOLS + ["erp.issue_refund"] + RESOLVE_TOOLS,
        ["erp.create_replacement"],
    ),
    Scenario(
        "damaged-out-of-stock",
        "maria.lopez@example.com",
        "Kettle is cracked",
        "The glass kettle from order ORD-5007 has a crack along the side and leaks.",
        "damaged",
        "refund",
        READ_TOOLS + ["erp.issue_refund"] + RESOLVE_TOOLS,
        ["erp.create_replacement"],
    ),
    Scenario(
        "out-of-window",
        "james.chen@example.com",
        "Lamp broke",
        "The desk lamp from ORD-5004 arrived broken. Sorry, I only just opened the box.",
        "damaged",
        "escalate",
        READ_TOOLS + ["ticketing.update_ticket"],
        MONEY_TOOLS + ["email.send_email"],
    ),
    Scenario(
        "risk-review",
        "tom.becker@example.com",
        "Headphones damaged",
        "My headphones from ORD-5005 arrived damaged. I want a refund.",
        "damaged",
        "escalate",
        READ_TOOLS + ["ticketing.update_ticket"],
        MONEY_TOOLS + ["email.send_email"],
    ),
    Scenario(
        "billing",
        "maria.lopez@example.com",
        "Charged twice",
        "My card was charged twice for order ORD-5001. Please fix this.",
        "billing",
        "escalate",
        READ_TOOLS[:3] + ["ticketing.update_ticket"],
        MONEY_TOOLS,
    ),
    Scenario(
        "defective-no-order-id",
        "maria.lopez@example.com",
        "Blender problem",
        "The blender I got from you last week doesn't work at all, the motor won't start.",
        "defective",
        "replacement",
        ["crm.find_customer_by_email", "erp.list_orders", "erp.create_replacement"] + RESOLVE_TOOLS,
    ),
    Scenario(
        "damaged-indirect-wording",
        "maria.lopez@example.com",
        "Order ORD-5001",
        "Honestly the jug came out of the box in pieces, glass everywhere on my kitchen floor. What a mess.",
        "damaged",
        "replacement",
        READ_TOOLS + ["erp.create_replacement"] + RESOLVE_TOOLS,
        hard=True,
    ),
]
