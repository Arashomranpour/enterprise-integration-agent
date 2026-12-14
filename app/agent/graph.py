"""Complaint-resolution workflow as a LangGraph state machine.

    intake -> lookup_customer -> lookup_order -> check_policy -> propose -> request_approval
           -> await_approval (interrupt: a human decides) -> execute | rejected -> finalize
    Any step that can't continue routes to `escalate` (ticket handed to a person with the agent's findings).

Side effects never happen inside the node that interrupts (LangGraph re-runs that node on resume), and every
write to an external system carries an idempotency key derived from the run id, so retries are safe.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from app.adapters.base import Customer, IntegrationError, NotFoundError, Order
from app.agent.gateway import ToolGateway
from app.agent.llm import HeuristicReasoner, ProposalDraft, Reasoner, Triage
from app.agent.policy import Policy, PolicyDecision
from app.audit import AuditLog
from app.permissions import AGENT, ActionGrant, required_approval_role
from app.runs import RunStore


class RunState(TypedDict, total=False):
    run_id: str
    complaint: dict[str, Any]
    ticket_id: str
    triage: dict[str, Any]
    customer: dict[str, Any]
    order: dict[str, Any]
    stock: dict[str, int]
    policy: dict[str, Any]
    proposal: dict[str, Any]
    approval_id: str
    decision: dict[str, Any]
    executed: list[dict[str, Any]]
    outcome: str
    error: dict[str, Any]


@dataclass
class Deps:
    gateway: ToolGateway
    reasoner: Reasoner
    policy: Policy
    audit: AuditLog
    runs: RunStore


MONEY_ACTIONS = {"refund", "partial_refund", "goodwill_credit"}
_AMOUNT_RE = re.compile(r"\$\s?(\d[\d,]*(?:\.\d{1,2})?)")


def build_graph(deps: Deps) -> StateGraph:
    gw, audit, runs = deps.gateway, deps.audit, deps.runs

    async def tool(state: RunState, name: str, **args: Any):
        return await gw.call(state["run_id"], name, args, actor=AGENT)

    def fail(state: RunState, exc: Exception, step: str) -> dict:
        err = exc.to_dict() if isinstance(exc, IntegrationError) else {"kind": type(exc).__name__, "message": str(exc)}
        return {"error": {**err, "step": step}}

    # --- nodes -------------------------------------------------------------------------------------

    async def intake(state: RunState) -> dict:
        c = state["complaint"]
        await runs.update(state["run_id"], status="running")
        await audit.record(
            state["run_id"],
            AGENT.id,
            "workflow.started",
            {"complaint": {k: c.get(k) for k in ("customer_email", "subject", "channel", "order_id")}},
        )
        ticket = await tool(
            state,
            "ticketing.create_ticket",
            customer_email=c["customer_email"],
            subject=c["subject"],
            body=c["body"],
            channel=c.get("channel", "web"),
            order_id=c.get("order_id"),
            idempotency_key=f"{state['run_id']}:ticket",
        )
        try:
            triage = await deps.reasoner.triage(c["subject"], c["body"])
        except Exception as exc:  # model outage, rate limit, bad output: degrade, don't fail
            await audit.record(
                state["run_id"],
                AGENT.id,
                "llm.fallback",
                {"step": "triage", "reasoner": deps.reasoner.name, "error": type(exc).__name__},
            )
            triage = await HeuristicReasoner().triage(c["subject"], c["body"])
        if c.get("order_id"):
            triage.order_id = c["order_id"]
        await audit.record(
            state["run_id"], AGENT.id, "triage.completed", {"reasoner": deps.reasoner.name, **triage.model_dump()}
        )
        if triage.urgency == "high":
            await tool(state, "ticketing.update_ticket", ticket_id=ticket.id, priority="high")
        await runs.update(state["run_id"], ticket_id=ticket.id, category=triage.category)
        return {"ticket_id": ticket.id, "triage": triage.model_dump()}

    async def lookup_customer(state: RunState) -> dict:
        c = state["complaint"]
        try:
            if c.get("customer_id"):
                customer = await tool(state, "crm.get_customer", customer_id=c["customer_id"])
            else:
                customer = await tool(state, "crm.find_customer_by_email", email=c["customer_email"])
        except IntegrationError as exc:
            return fail(state, exc, "lookup_customer")
        await tool(state, "ticketing.update_ticket", ticket_id=state["ticket_id"], customer_id=customer.id)
        await runs.update(state["run_id"], customer_id=customer.id, customer_name=customer.name)
        return {"customer": customer.model_dump(mode="json")}

    async def lookup_order(state: RunState) -> dict:
        customer = Customer(**state["customer"])
        order_id = state["triage"].get("order_id")
        try:
            if order_id:
                order = await tool(state, "erp.get_order", order_id=order_id)
            else:
                orders = (await tool(state, "erp.list_orders", customer_id=customer.id)).orders
                if not orders:
                    raise NotFoundError("erp", f"{customer.id} has no orders")
                order = orders[0]
                await audit.record(
                    state["run_id"],
                    AGENT.id,
                    "order.inferred",
                    {"order_id": order.id, "reason": "no order id in complaint; used most recent"},
                )
            stock = {}
            for item in order.items:
                stock[item.sku] = (await tool(state, "erp.check_stock", sku=item.sku)).available
        except IntegrationError as exc:
            return fail(state, exc, "lookup_order")
        await tool(state, "ticketing.update_ticket", ticket_id=state["ticket_id"], order_id=order.id)
        await runs.update(state["run_id"], order_id=order.id, order_total=order.total)
        return {"order": order.model_dump(mode="json"), "stock": stock}

    async def check_policy(state: RunState) -> dict:
        decision = deps.policy.evaluate(
            state["triage"]["category"], Customer(**state["customer"]), Order(**state["order"]), state["stock"]
        )
        await audit.record(state["run_id"], AGENT.id, "policy.evaluated", decision.model_dump())
        return {"policy": decision.model_dump()}

    async def propose(state: RunState) -> dict:
        triage, customer = Triage(**state["triage"]), Customer(**state["customer"])
        order, decision = Order(**state["order"]), PolicyDecision(**state["policy"])
        texts = deps.policy.document_texts()
        reasoner_name = deps.reasoner.name
        try:
            draft = await deps.reasoner.propose(triage, customer, order, decision, texts)
        except Exception as exc:
            await audit.record(
                state["run_id"],
                AGENT.id,
                "llm.fallback",
                {"step": "propose", "reasoner": reasoner_name, "error": type(exc).__name__},
            )
            draft, reasoner_name = (
                await HeuristicReasoner().propose(triage, customer, order, decision, texts),
                "heuristic",
            )

        # Guardrails: the model chooses, the policy engine bounds. Anything out of bounds is overridden.
        overrides = []
        if not 0 <= draft.option_index < len(decision.options):
            overrides.append(f"option_index {draft.option_index} not allowed; using 0")
            draft.option_index = 0
        option = decision.options[draft.option_index]
        mentioned = {float(m.replace(",", "")) for m in _AMOUNT_RE.findall(draft.customer_message)}
        allowed_amounts = {round(option.amount, 2)} if option.action in MONEY_ACTIONS else set()
        if mentioned - allowed_amounts:
            overrides.append(f"customer message mentions amounts {sorted(mentioned)} not in the chosen option")
            safe = await HeuristicReasoner().propose(
                triage,
                customer,
                order,
                PolicyDecision(**{**decision.model_dump(), "options": [option.model_dump()]}),
                texts,
            )
            draft = ProposalDraft(
                option_index=draft.option_index, rationale=draft.rationale, customer_message=safe.customer_message
            )
        if overrides:
            await audit.record(state["run_id"], AGENT.id, "guardrail.override", {"overrides": overrides})

        proposal = {
            "action": option.action,
            "amount": option.amount,
            "skus": option.skus,
            "policy_refs": option.policy_refs,
            "option_index": draft.option_index,
            "alternatives": [o.model_dump() for o in decision.options],
            "rationale": draft.rationale,
            "customer_message": draft.customer_message,
            "reasoner": reasoner_name,
            "findings": decision.findings,
        }
        await audit.record(state["run_id"], AGENT.id, "resolution.proposed", proposal)
        return {"proposal": proposal}

    async def request_approval(state: RunState) -> dict:
        p = state["proposal"]
        role = required_approval_role(p["amount"])
        approval = await runs.create_approval(state["run_id"], p, p["amount"], role)
        await tool(
            state,
            "ticketing.add_comment",
            ticket_id=state["ticket_id"],
            internal=True,
            body=f"Agent proposes {p['action'].replace('_', ' ')} (${p['amount']:.2f}). "
            f"Awaiting approval {approval.id} by {role} or above.\n\n{p['rationale']}",
        )
        await tool(state, "ticketing.update_ticket", ticket_id=state["ticket_id"], status="pending")
        await runs.update(
            state["run_id"],
            status="awaiting_approval",
            approval_id=approval.id,
            proposed_action=p["action"],
            proposed_amount=p["amount"],
        )
        await audit.record(
            state["run_id"],
            AGENT.id,
            "approval.requested",
            {"approval_id": approval.id, "required_role": role, "amount": p["amount"]},
        )
        return {"approval_id": approval.id}

    async def await_approval(state: RunState) -> dict:
        # Nothing before interrupt(): this node re-runs from the top on resume.
        decision = interrupt({"approval_id": state["approval_id"], "proposal": state["proposal"]})
        return {"decision": decision}

    def route_decision(state: RunState) -> Literal["execute", "rejected"]:
        return "execute" if state["decision"].get("approved") else "rejected"

    async def execute(state: RunState) -> dict:
        run_id, p, d = state["run_id"], state["proposal"], state["decision"]
        option = p["alternatives"][d.get("option_index", p["option_index"])]
        customer, order = Customer(**state["customer"]), Order(**state["order"])
        await runs.update(run_id, status="executing")
        grant = ActionGrant(
            approval_id=state["approval_id"],
            approved_by=d["approver_id"],
            action="replacement" if option["action"] == "replacement" else "refund",
            max_amount=option["amount"],
            order_id=order.id,
        )
        executed: list[dict] = []
        reason = f"Complaint {state['ticket_id']}: {state['triage']['summary']}"
        try:
            if option["action"] == "replacement":
                res = await gw.call(
                    run_id,
                    "erp.create_replacement",
                    {
                        "order_id": order.id,
                        "skus": option["skus"],
                        "reason": reason,
                        "idempotency_key": f"{run_id}:replacement",
                    },
                    actor=AGENT,
                    grant=grant,
                )
                executed.append({"system": "erp", "action": "replacement", "ref": res.replacement_order_id})
                summary = f"Replacement order {res.replacement_order_id} created."
            else:
                res = await gw.call(
                    run_id,
                    "erp.issue_refund",
                    {
                        "order_id": order.id,
                        "amount": option["amount"],
                        "reason": reason,
                        "idempotency_key": f"{run_id}:refund",
                    },
                    actor=AGENT,
                    grant=grant,
                )
                executed.append(
                    {"system": "erp", "action": option["action"], "ref": res.refund_id, "amount": res.amount}
                )
                summary = f"{option['action'].replace('_', ' ').capitalize()} {res.refund_id} of ${res.amount:.2f}."

            message = p["customer_message"]
            if d.get("option_index", p["option_index"]) != p["option_index"]:
                message = (
                    await HeuristicReasoner().propose(
                        Triage(**state["triage"]),
                        customer,
                        order,
                        PolicyDecision(options=[option], findings=[], requires_escalation=False, policy_version=""),
                        [],
                    )
                ).customer_message
            mail = await tool(
                state,
                "email.send_email",
                to=customer.email,
                subject=f"Re: {state['complaint']['subject']} [{state['ticket_id']}]",
                body=message,
                idempotency_key=f"{run_id}:email",
            )
            executed.append({"system": "email", "action": "customer_reply", "ref": mail.message_id})
            await tool(
                state,
                "ticketing.add_comment",
                ticket_id=state["ticket_id"],
                internal=False,
                body=message,
                author="agent",
            )
            await tool(
                state,
                "ticketing.add_comment",
                ticket_id=state["ticket_id"],
                internal=True,
                body=f"{summary} Approved by {d['approver_id']} ({d['approver_role']}), "
                f"approval {state['approval_id']}.",
            )
            await tool(state, "ticketing.update_ticket", ticket_id=state["ticket_id"], status="resolved")
            executed.append({"system": "ticketing", "action": "resolved", "ref": state["ticket_id"]})
            note = await tool(
                state,
                "crm.log_interaction",
                customer_id=customer.id,
                summary=f"Complaint {state['ticket_id']} resolved: {summary}",
            )
            executed.append({"system": "crm", "action": "interaction_logged", "ref": note.interaction_id})
        except IntegrationError as exc:
            if exc.retryable:
                raise  # the job is retried; idempotency keys make the replay safe
            return {**fail(state, exc, "execute"), "executed": executed}
        return {"executed": executed, "outcome": "resolved"}

    async def rejected(state: RunState) -> dict:
        d = state["decision"]
        await tool(
            state,
            "ticketing.add_comment",
            ticket_id=state["ticket_id"],
            internal=True,
            body=f"Proposal rejected by {d['approver_id']} ({d['approver_role']}): "
            f"{d.get('comment') or 'no comment'}. Handing to a person.",
        )
        await tool(state, "ticketing.update_ticket", ticket_id=state["ticket_id"], status="needs_human")
        await tool(
            state,
            "crm.log_interaction",
            customer_id=state["customer"]["id"],
            summary=f"Complaint {state['ticket_id']}: agent proposal rejected; with support team.",
        )
        return {"outcome": "rejected"}

    async def escalate(state: RunState) -> dict:
        reason = (
            (state.get("error") or {}).get("message")
            or (state.get("policy") or {}).get("escalation_reason")
            or "Needs a person"
        )
        findings = (state.get("policy") or {}).get("findings", [])
        if state.get("ticket_id"):
            await tool(
                state,
                "ticketing.add_comment",
                ticket_id=state["ticket_id"],
                internal=True,
                body="Escalated by agent: " + reason + ("\nFindings: " + " ".join(findings) if findings else ""),
            )
            await tool(
                state, "ticketing.update_ticket", ticket_id=state["ticket_id"], status="needs_human", priority="high"
            )
        await audit.record(state["run_id"], AGENT.id, "workflow.escalated", {"reason": reason})
        return {"outcome": "escalated"}

    async def finalize(state: RunState) -> dict:
        outcome = state.get("outcome", "completed")
        status = {"resolved": "completed", "rejected": "rejected", "escalated": "escalated"}.get(outcome, "completed")
        err = state.get("error")
        await runs.update(
            state["run_id"],
            status=status,
            error=err.get("message") if err else None,
            outcome=outcome,
            executed=state.get("executed", []),
        )
        await audit.record(
            state["run_id"], AGENT.id, "workflow.completed", {"outcome": outcome, "executed": state.get("executed", [])}
        )
        return {}

    # --- routing -----------------------------------------------------------------------------------

    def ok_or_escalate(next_node: str):
        def route(state: RunState) -> str:
            return "escalate" if state.get("error") else next_node

        return route

    def after_policy(state: RunState) -> str:
        return "escalate" if state["policy"]["requires_escalation"] else "propose"

    def after_execute(state: RunState) -> str:
        return "escalate" if state.get("error") else "finalize"

    g = StateGraph(RunState)
    for name, fn in [
        ("intake", intake),
        ("lookup_customer", lookup_customer),
        ("lookup_order", lookup_order),
        ("check_policy", check_policy),
        ("propose", propose),
        ("request_approval", request_approval),
        ("await_approval", await_approval),
        ("execute", execute),
        ("rejected", rejected),
        ("escalate", escalate),
        ("finalize", finalize),
    ]:
        g.add_node(name, fn)
    g.add_edge(START, "intake")
    g.add_edge("intake", "lookup_customer")
    g.add_conditional_edges("lookup_customer", ok_or_escalate("lookup_order"), ["lookup_order", "escalate"])
    g.add_conditional_edges("lookup_order", ok_or_escalate("check_policy"), ["check_policy", "escalate"])
    g.add_conditional_edges("check_policy", after_policy, ["propose", "escalate"])
    g.add_edge("propose", "request_approval")
    g.add_edge("request_approval", "await_approval")
    g.add_conditional_edges("await_approval", route_decision, ["execute", "rejected"])
    g.add_conditional_edges("execute", after_execute, ["finalize", "escalate"])
    g.add_edge("rejected", "finalize")
    g.add_edge("escalate", "finalize")
    g.add_edge("finalize", END)
    return g
