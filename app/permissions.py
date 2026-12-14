"""Who may do what.

Two kinds of principals:
* Humans and client apps (API keys -> roles -> scopes, plus a money limit for approvals).
* The agent itself. It may read every system and write low-risk records (ticket comments, CRM notes),
  but money-moving tools (refunds, replacements) need an `ActionGrant` minted from a human approval,
  and the grant caps the amount. The agent cannot approve its own proposals.
"""

from __future__ import annotations

from dataclasses import dataclass, field

ROLE_SCOPES: dict[str, set[str]] = {
    "intake": {"complaints:create"},
    "support_agent": {"complaints:create", "workflows:read", "approvals:read", "approvals:decide", "audit:read"},
    "supervisor": {"complaints:create", "workflows:read", "approvals:read", "approvals:decide", "audit:read"},
    "finance_manager": {"workflows:read", "approvals:read", "approvals:decide", "audit:read"},
    "auditor": {"workflows:read", "approvals:read", "audit:read"},
    "admin": {
        "complaints:create",
        "workflows:read",
        "approvals:read",
        "approvals:decide",
        "audit:read",
        "integrations:read",
    },
}

# Largest refund/replacement value (USD) each role may approve.
APPROVAL_LIMITS: dict[str, float] = {
    "support_agent": 100.0,
    "supervisor": 1000.0,
    "finance_manager": 25000.0,
    "admin": 25000.0,
}

AGENT_SCOPES: set[str] = {
    "crm:read",
    "crm:write",
    "erp:read",
    "ticketing:read",
    "ticketing:write",
    "email:send",
}
# Scopes the agent never holds on its own: only through an ActionGrant.
GRANTED_ONLY_SCOPES: set[str] = {"erp:refund", "erp:replacement"}


@dataclass(frozen=True)
class Principal:
    id: str
    role: str
    scopes: frozenset[str] = field(default_factory=frozenset)

    @classmethod
    def human(cls, user_id: str, role: str) -> Principal:
        if role not in ROLE_SCOPES:
            raise ValueError(f"unknown role {role}")
        return cls(user_id, role, frozenset(ROLE_SCOPES[role]))

    def can(self, scope: str) -> bool:
        return scope in self.scopes


AGENT = Principal("agent:complaint-resolver", "agent", frozenset(AGENT_SCOPES))


@dataclass(frozen=True)
class ActionGrant:
    """Permission for the agent to run one approved action, bounded by what the human approved."""

    approval_id: str
    approved_by: str
    action: str  # "refund" | "replacement"
    max_amount: float
    order_id: str

    @property
    def scope(self) -> str:
        return {"refund": "erp:refund", "replacement": "erp:replacement"}[self.action]


class PermissionDenied(Exception):
    pass


def required_approval_role(amount: float) -> str:
    for role in ("support_agent", "supervisor", "finance_manager"):
        if amount <= APPROVAL_LIMITS[role]:
            return role
    return "admin"


def check_can_approve(principal: Principal, amount: float) -> None:
    if not principal.can("approvals:decide"):
        raise PermissionDenied(f"{principal.role} may not decide approvals")
    limit = APPROVAL_LIMITS.get(principal.role, 0.0)
    if amount > limit:
        raise PermissionDenied(
            f"{principal.role} may approve up to ${limit:,.2f}; this action is ${amount:,.2f} "
            f"and needs {required_approval_role(amount)}"
        )
