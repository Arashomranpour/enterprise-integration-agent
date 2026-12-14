"""Every tool call the agent makes goes through here: permission check, retries, timeout, audit."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_exponential

from app.adapters.base import IntegrationError, TransientError
from app.adapters.registry import Adapters
from app.audit import AuditLog
from app.permissions import ActionGrant, PermissionDenied, Principal


@dataclass(frozen=True)
class ToolSpec:
    name: str
    scope: str
    fn: Callable[..., Awaitable[BaseModel]]
    side_effect: bool = False


class ToolGateway:
    def __init__(
        self,
        adapters: Adapters,
        audit: AuditLog,
        *,
        timeout_s: float = 10.0,
        max_attempts: int = 3,
        backoff_s: float = 0.5,
    ):
        self.adapters = adapters
        self.audit = audit
        self.timeout_s = timeout_s
        self.max_attempts = max_attempts
        self.backoff_s = backoff_s
        a = adapters
        specs = [
            ToolSpec("crm.find_customer_by_email", "crm:read", a.crm.find_customer_by_email),
            ToolSpec("crm.get_customer", "crm:read", a.crm.get_customer),
            ToolSpec("crm.log_interaction", "crm:write", a.crm.log_interaction, side_effect=True),
            ToolSpec("erp.get_order", "erp:read", a.erp.get_order),
            ToolSpec("erp.list_orders", "erp:read", a.erp.list_orders),
            ToolSpec("erp.check_stock", "erp:read", a.erp.check_stock),
            ToolSpec("erp.issue_refund", "erp:refund", a.erp.issue_refund, side_effect=True),
            ToolSpec("erp.create_replacement", "erp:replacement", a.erp.create_replacement, side_effect=True),
            ToolSpec("ticketing.create_ticket", "ticketing:write", a.ticketing.create_ticket, side_effect=True),
            ToolSpec("ticketing.get_ticket", "ticketing:read", a.ticketing.get_ticket),
            ToolSpec("ticketing.add_comment", "ticketing:write", a.ticketing.add_comment, side_effect=True),
            ToolSpec("ticketing.update_ticket", "ticketing:write", a.ticketing.update_ticket, side_effect=True),
            ToolSpec("email.send_email", "email:send", a.email.send_email, side_effect=True),
        ]
        self.tools = {s.name: s for s in specs}

    def _authorize(self, spec: ToolSpec, actor: Principal, args: dict[str, Any], grant: ActionGrant | None) -> None:
        if actor.can(spec.scope):
            return
        if grant is None or grant.scope != spec.scope:
            raise PermissionDenied(f"{actor.id} lacks {spec.scope} for {spec.name}")
        if args.get("order_id") != grant.order_id:
            raise PermissionDenied(
                f"grant {grant.approval_id} covers order {grant.order_id}, not {args.get('order_id')}"
            )
        if spec.name == "erp.issue_refund" and float(args.get("amount", 0)) > grant.max_amount + 1e-9:
            raise PermissionDenied(
                f"refund {args.get('amount')} exceeds the approved amount {grant.max_amount} ({grant.approval_id})"
            )

    async def call(
        self, run_id: str, tool: str, args: dict[str, Any], *, actor: Principal, grant: ActionGrant | None = None
    ) -> BaseModel:
        spec = self.tools[tool]
        base = {"tool": tool, "args": args}
        if grant is not None:
            base["approval_id"] = grant.approval_id
        try:
            self._authorize(spec, actor, args, grant)
        except PermissionDenied as exc:
            await self.audit.record(run_id, actor.id, "tool.denied", {**base, "reason": str(exc)})
            raise

        attempts = 0
        started = time.perf_counter()

        async def once() -> BaseModel:
            nonlocal attempts
            attempts += 1
            try:
                return await asyncio.wait_for(spec.fn(**args), timeout=self.timeout_s)
            except TimeoutError as exc:
                raise TransientError(tool.split(".")[0], f"{tool} timed out after {self.timeout_s}s") from exc

        try:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(self.max_attempts),
                wait=wait_exponential(multiplier=self.backoff_s, max=8),
                retry=retry_if_exception(lambda e: isinstance(e, IntegrationError) and e.retryable),
                reraise=True,
            ):
                with attempt:
                    result = await once()
        except IntegrationError as exc:
            await self.audit.record(
                run_id,
                actor.id,
                "tool.failed",
                {
                    **base,
                    "error": exc.to_dict(),
                    "attempts": attempts,
                    "duration_ms": round((time.perf_counter() - started) * 1000),
                },
            )
            raise
        await self.audit.record(
            run_id,
            actor.id,
            "tool.called",
            {
                **base,
                "result": result.model_dump(mode="json"),
                "attempts": attempts,
                "duration_ms": round((time.perf_counter() - started) * 1000),
            },
        )
        return result
