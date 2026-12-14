"""The agent's reasoning steps: triage a complaint, and pick + explain a resolution among allowed options.

`HeuristicReasoner` needs no model (tests, offline demos, outage fallback). `GroqReasoner` uses a Groq model.
Clients are built per run from a key passed in memory; keys are never stored, logged or checkpointed.
"""

from __future__ import annotations

import re
from typing import Literal, Protocol

from pydantic import BaseModel, Field

from app.adapters.base import Customer, Order
from app.agent.policy import PolicyDecision

Category = Literal["damaged", "defective", "wrong_item", "missing_item", "late_delivery", "quality", "billing", "other"]


class Triage(BaseModel):
    category: Category = Field(description="The main complaint type.")
    order_id: str | None = Field(default=None, description="Order id mentioned, like ORD-5001, else null.")
    summary: str = Field(description="One-sentence neutral summary of the problem.")
    sentiment: Literal["angry", "frustrated", "neutral", "positive"] = "neutral"
    urgency: Literal["low", "normal", "high"] = "normal"


class ProposalDraft(BaseModel):
    option_index: int = Field(description="Index of the chosen option in the allowed options list.")
    rationale: str = Field(description="2-4 sentences for the human approver, citing policy ids.")
    customer_message: str = Field(description="Email body to the customer, sent only if approved.")


class Reasoner(Protocol):
    name: str

    async def triage(self, subject: str, body: str) -> Triage: ...

    async def propose(
        self, triage: Triage, customer: Customer, order: Order, decision: PolicyDecision, policy_texts: list[str]
    ) -> ProposalDraft: ...


# --------------------------------------------------------------------------------------------------


_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    (
        "wrong_item",
        (
            "wrong item",
            "wrong size",
            "wrong colou?r",
            "not what i ordered",
            "sent me the wrong",
            "received the wrong",
            "different item",
            "instead of",
        ),
    ),
    ("damaged", ("damaged", "broken", "cracked", "shattered", "smashed", "dented", "crushed")),
    (
        "defective",
        (
            "defective",
            "doesn'?t work",
            "does not work",
            "stopped working",
            "won'?t turn on",
            "faulty",
            "not working",
            "malfunction\\w*",
        ),
    ),
    ("missing_item", ("missing", "not in the box", "only received", "incomplete")),
    ("billing", ("charged twice", "double charged", "overcharged", "invoice", "billing", "refund my card")),
    (
        "late_delivery",
        (
            "late",
            "hasn'?t arrived",
            "has not arrived",
            "still waiting",
            "not arrived",
            "where is my order",
            "delayed",
            "never arrived",
            "not delivered",
            "not received",
        ),
    ),
    ("quality", ("poor quality", "cheap", "flimsy", "not as described", "quality")),
]
_PATTERNS = [(cat, re.compile(r"\b(?:" + "|".join(words) + r")\b")) for cat, words in _KEYWORDS]
_ORDER_RE = re.compile(r"\b(ORD-[A-Z0-9]+)\b", re.IGNORECASE)


def _greeting(customer: Customer) -> str:
    return f"Dear {customer.name.split()[0]},"


class HeuristicReasoner:
    name = "heuristic"

    async def triage(self, subject: str, body: str) -> Triage:
        text = f"{subject}\n{body}".lower()
        category: str = "other"
        for cat, pattern in _PATTERNS:
            if pattern.search(text):
                category = cat
                break
        m = _ORDER_RE.search(f"{subject} {body}")
        angry = any(w in text for w in ("unacceptable", "furious", "angry", "ridiculous", "worst", "!!"))
        return Triage(
            category=category,
            order_id=m.group(1).upper() if m else None,
            summary=(subject or body[:120]).strip(),
            sentiment="angry" if angry else "frustrated",
            urgency="high" if angry else "normal",
        )

    async def propose(self, triage, customer, order, decision, policy_texts) -> ProposalDraft:
        opt = decision.options[0]
        item_names = ", ".join(i.name for i in order.items)
        refs = ", ".join(opt.policy_refs)
        if opt.action == "replacement":
            body = (
                f"we're sorry your {item_names} from order {order.id} wasn't right. We're sending a "
                f"replacement at no cost; you'll get tracking details once it ships."
            )
        elif opt.action in ("refund", "partial_refund", "goodwill_credit"):
            what = {
                "refund": "a refund",
                "partial_refund": "a partial refund for the delay",
                "goodwill_credit": "a goodwill credit",
            }[opt.action]
            body = (
                f"we're sorry about your experience with order {order.id}. We've issued {what} of "
                f"${opt.amount:.2f} to your original payment method; it should appear within 5-10 business days."
            )
        else:
            body = "thank you for your patience. A member of our team is reviewing your case and will contact you."
        rationale = (
            f"{triage.category.replace('_', ' ').capitalize()} complaint. "
            f"{' '.join(decision.findings)} Proposed {opt.action.replace('_', ' ')}"
            f"{f' of ${opt.amount:.2f}' if opt.action != 'replacement' else ''} per {refs}."
        )
        return ProposalDraft(
            option_index=0,
            rationale=rationale,
            customer_message=f"{_greeting(customer)}\n\n{body[0].upper()}{body[1:]}\n\nKind regards,\nCustomer Care",
        )


# --------------------------------------------------------------------------------------------------

TRIAGE_PROMPT = """You triage customer complaints for an online retailer.
Classify the complaint, extract the order id if one is mentioned (format ORD-XXXX), summarise it neutrally
in one sentence, and judge sentiment and urgency. Categories:
damaged (arrived broken), defective (doesn't work), wrong_item, missing_item, late_delivery (not arrived / late),
quality (works but poor quality / not as described), billing (charges, invoices), other.

Subject: {subject}
Complaint:
{body}"""

PROPOSE_PROMPT = """You resolve customer complaints for an online retailer. The policy engine has already decided which
resolutions are ALLOWED. Pick exactly one of them by index (prefer the first unless the customer clearly asked
for another allowed option), explain the choice to the human approver citing policy ids, and draft the email to
the customer. Never promise anything that is not the chosen option. Never invent amounts: use the option's amount.
Be warm, concise and specific; sign as "Customer Care". The email is sent only after a human approves.

Company policy:
{policies}

Complaint summary: {summary} (category: {category}, sentiment: {sentiment})
Customer: {customer_name}, {tier} tier, customer since {since}
Order {order_id}: {items}; total ${total:.2f}; status {status}
Policy findings: {findings}

Allowed options:
{options}"""


class GroqReasoner:
    name = "groq"

    def __init__(self, api_key: str, model: str):
        from langchain_groq import ChatGroq

        llm = ChatGroq(api_key=api_key, model=model, temperature=0, max_retries=2, timeout=45)
        self._triage = llm.with_structured_output(Triage)
        self._propose = llm.with_structured_output(ProposalDraft)
        self.model = model

    async def triage(self, subject: str, body: str) -> Triage:
        return await self._triage.ainvoke(TRIAGE_PROMPT.format(subject=subject, body=body))

    async def propose(self, triage, customer, order, decision, policy_texts) -> ProposalDraft:
        options = "\n".join(
            f"[{i}] {o.action} amount=${o.amount:.2f} skus={o.skus} refs={o.policy_refs} note={o.note}"
            for i, o in enumerate(decision.options)
        )
        prompt = PROPOSE_PROMPT.format(
            policies="\n".join(policy_texts),
            summary=triage.summary,
            category=triage.category,
            sentiment=triage.sentiment,
            customer_name=customer.name,
            tier=customer.tier,
            since=customer.customer_since.date() if customer.customer_since else "unknown",
            order_id=order.id,
            items=", ".join(f"{i.quantity}x {i.name}" for i in order.items),
            total=order.total,
            status=order.status,
            findings=" ".join(decision.findings),
            options=options,
        )
        return await self._propose.ainvoke(prompt)


def make_reasoner(provider: str, api_key: str | None, model: str) -> Reasoner:
    if provider == "groq" and api_key:
        return GroqReasoner(api_key, model)
    return HeuristicReasoner()


def validate_groq_key(api_key: str, required_model: str) -> str | None:
    """None if the key works and can use the model. Lists models only: spends no tokens."""
    from groq import AuthenticationError, Groq

    key = api_key.strip()
    if not key.startswith("gsk_"):
        return "That doesn't look like a Groq API key (they start with gsk_)."
    try:
        available = {m.id for m in Groq(api_key=key, max_retries=1).models.list().data}
    except AuthenticationError:
        return "Groq rejected this key. Check it at console.groq.com/keys."
    except Exception:
        return "Couldn't reach Groq to check the key. Please try again."
    return None if required_model in available else f"This key can't use {required_model}."
