"""Deterministic policy engine. It decides which resolutions are *allowed*; the model only chooses among them
and explains. That keeps money decisions auditable and out of the model's hands."""

from __future__ import annotations

from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

from app.adapters.base import Customer, Order

ActionType = Literal["refund", "partial_refund", "replacement", "goodwill_credit", "escalate"]


class PolicyDocument(BaseModel):
    id: str
    title: str
    text: str


class ResolutionOption(BaseModel):
    action: ActionType
    amount: float = 0.0  # money leaving the company (refund) or value shipped (replacement)
    skus: list[str] = Field(default_factory=list)
    policy_refs: list[str]
    note: str = ""


class PolicyDecision(BaseModel):
    options: list[ResolutionOption]
    findings: list[str]
    requires_escalation: bool
    escalation_reason: str | None = None
    policy_version: str


class Policy:
    def __init__(self, data: dict):
        self.version = str(data.get("version", "unversioned"))
        self.rules = data["rules"]
        self.documents = [PolicyDocument(**d) for d in data.get("documents", [])]

    @classmethod
    def load(cls, path: str | Path) -> Policy:
        return cls(yaml.safe_load(Path(path).read_text(encoding="utf-8")))

    def document_texts(self) -> list[str]:
        return [f"{d.id} {d.title}: {d.text.strip()}" for d in self.documents]

    def evaluate(
        self,
        category: str,
        customer: Customer,
        order: Order,
        stock: dict[str, int],
        now: datetime | None = None,
    ) -> PolicyDecision:
        r = self.rules
        now = now or datetime.now(UTC)
        findings: list[str] = []
        refundable = round(order.total - order.refunded_amount, 2)

        def escalate(reason: str, refs: list[str]) -> PolicyDecision:
            findings.append(reason)
            return PolicyDecision(
                options=[ResolutionOption(action="escalate", policy_refs=refs, note=reason)],
                findings=findings,
                requires_escalation=True,
                escalation_reason=reason,
                policy_version=self.version,
            )

        if order.customer_id != customer.id:
            return escalate(f"Order {order.id} does not belong to {customer.id}.", ["POL-RISK-001"])
        if customer.account_status in r["blocked_account_statuses"]:
            return escalate(f"Account is {customer.account_status}.", ["POL-RISK-001"])
        if customer.open_complaints_90d >= r["frequent_complainer_threshold"]:
            return escalate(
                f"{customer.open_complaints_90d} complaints in the last 90 days (threshold "
                f"{r['frequent_complainer_threshold']}).",
                ["POL-RISK-001"],
            )
        if refundable <= 0:
            return escalate(f"Order {order.id} is already fully refunded.", ["POL-RET-001"])

        allowed = r["category_resolutions"].get(category, ["escalate"])
        if allowed == ["escalate"]:
            return escalate(f"Category '{category}' is always handled by a person.", ["POL-RISK-001"])

        options: list[ResolutionOption] = []

        if category == "late_delivery":
            if order.status == "delivered":
                ref = order.delivered_at or now
                late_by = (ref - order.placed_at).days - r["late_delivery_after_days"]
            else:
                late_by = (now - order.placed_at).days - r["late_delivery_after_days"]
            if late_by <= 0:
                findings.append(f"Order placed {(now - order.placed_at).days} days ago: not late under policy yet.")
                return escalate("Delivery is still within the promised window.", ["POL-DEL-001"])
            pct = r["late_delivery_credit_pct"][customer.tier]
            amount = min(round(order.total * pct / 100, 2), refundable)
            findings.append(f"Order is {late_by} day(s) past the {r['late_delivery_after_days']}-day promise.")
            options.append(
                ResolutionOption(
                    action="partial_refund",
                    amount=amount,
                    policy_refs=["POL-DEL-001"],
                    note=f"{pct}% late-delivery credit for {customer.tier} tier",
                )
            )
            return PolicyDecision(
                options=options, findings=findings, requires_escalation=False, policy_version=self.version
            )

        if order.status != "delivered" or order.delivered_at is None:
            return escalate(f"Order {order.id} is '{order.status}', not delivered yet.", ["POL-RET-001"])

        window = r["return_window_days"] + r["tier_window_bonus_days"][customer.tier]
        days = (now - order.delivered_at).days
        findings.append(f"Delivered {days} day(s) ago; {customer.tier} return window is {window} days.")

        if days > window:
            pct = r["goodwill_credit_pct"][customer.tier]
            if pct <= 0:
                return escalate("Outside the return window and no goodwill applies.", ["POL-GW-001"])
            amount = min(round(order.total * pct / 100, 2), refundable)
            options.append(
                ResolutionOption(
                    action="goodwill_credit",
                    amount=amount,
                    policy_refs=["POL-GW-001"],
                    note=f"{pct}% goodwill credit, outside window",
                )
            )
            return PolicyDecision(
                options=options, findings=findings, requires_escalation=False, policy_version=self.version
            )

        skus = [i.sku for i in order.items]
        in_stock = all(stock.get(i.sku, 0) >= i.quantity for i in order.items)
        for action in allowed:
            if action == "replacement":
                if in_stock:
                    options.append(
                        ResolutionOption(
                            action="replacement",
                            amount=order.total,
                            skus=skus,
                            policy_refs=["POL-RET-002"],
                            note="Items in stock",
                        )
                    )
                else:
                    findings.append(
                        "Replacement not possible: "
                        + ", ".join(f"{i.sku} has {stock.get(i.sku, 0)} in stock" for i in order.items)
                    )
            elif action == "refund":
                options.append(
                    ResolutionOption(
                        action="refund",
                        amount=refundable,
                        policy_refs=["POL-RET-001"],
                        note="Full refund of the remaining paid amount",
                    )
                )
        if not options:
            return escalate("No allowed resolution is possible.", ["POL-RET-001"])
        return PolicyDecision(
            options=options, findings=findings, requires_escalation=False, policy_version=self.version
        )


@lru_cache
def load_policy(path: str) -> Policy:
    return Policy.load(path)
