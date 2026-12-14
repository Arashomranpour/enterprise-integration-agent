"""HTTP API: submit complaints, review and decide approvals, read workflow state and audit trails."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, EmailStr, Field

from app.agent import llm as llm_mod
from app.agent.llm import make_reasoner
from app.config import Settings, get_settings
from app.jobs.handlers import handle_job, mark_failed
from app.jobs.queue import InlineQueue, Job
from app.permissions import PermissionDenied, Principal, check_can_approve
from app.services import Services, build_services

log = logging.getLogger("eia.api")
STATIC = Path(__file__).resolve().parent.parent / "static"


# --------------------------------------------------------------------------------------------------
# Schemas
# --------------------------------------------------------------------------------------------------


class ComplaintIn(BaseModel):
    customer_email: EmailStr
    subject: str = Field(min_length=3, max_length=200)
    body: str = Field(min_length=10, max_length=5000)
    channel: Literal["web", "email", "chat", "phone"] = "web"
    order_id: str | None = Field(default=None, pattern=r"^ORD-[A-Za-z0-9]+$")
    customer_id: str | None = None


class DecisionIn(BaseModel):
    approved: bool
    comment: str | None = Field(default=None, max_length=2000)
    option_index: int | None = Field(default=None, ge=0, description="Pick a different allowed option.")


# --------------------------------------------------------------------------------------------------
# App + dependencies
# --------------------------------------------------------------------------------------------------


def create_app(settings: Settings | None = None, services_factory=None) -> FastAPI:
    settings = settings or get_settings()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        factory = services_factory or (lambda: build_services(settings))
        async with factory() as services:
            if isinstance(services.queue, InlineQueue):
                services.queue.bind(
                    lambda job: handle_job(services, job), on_dead=lambda job, err: mark_failed(services, job, err)
                )
            app.state.services = services
            app.state.background = set()
            yield
            if app.state.background:
                await asyncio.gather(*app.state.background, return_exceptions=True)

    app = FastAPI(title="Enterprise Integration Agent", version="0.1.0", lifespan=lifespan)

    def services(request: Request) -> Services:
        return request.app.state.services

    def principal(x_api_key: Annotated[str | None, Header()] = None) -> Principal:
        entry = settings.api_keys.get(x_api_key or "")
        if not entry:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing or invalid X-API-Key")
        return Principal.human(entry["user_id"], entry["role"])

    def require(scope: str):
        def dep(p: Principal = Depends(principal)) -> Principal:
            if not p.can(scope):
                raise HTTPException(status.HTTP_403_FORBIDDEN, f"{p.role} lacks {scope}")
            return p

        return dep

    # ----------------------------------------------------------------------------------------------

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.get("/ready")
    async def ready(svc: Services = Depends(services)) -> dict:
        from sqlalchemy import text

        async with svc.db.session() as s:
            await s.execute(text("select 1"))
        return {"status": "ready", "queue": svc.queue.name}

    @app.get("/", include_in_schema=False)
    async def console() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/v1/me")
    async def me(p: Principal = Depends(principal)) -> dict:
        from app.permissions import APPROVAL_LIMITS

        return {
            "user_id": p.id,
            "role": p.role,
            "scopes": sorted(p.scopes),
            "approval_limit": APPROVAL_LIMITS.get(p.role, 0.0),
            "llm": {"provider": settings.llm_provider, "key_mode": settings.llm_key_mode},
        }

    @app.post("/v1/complaints", status_code=status.HTTP_202_ACCEPTED)
    async def submit_complaint(
        body: ComplaintIn,
        p: Principal = Depends(require("complaints:create")),
        svc: Services = Depends(services),
        x_groq_api_key: Annotated[str | None, Header()] = None,
    ) -> dict:
        byok = settings.llm_provider == "groq" and settings.llm_key_mode == "byok"
        if byok and not x_groq_api_key:
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED,
                "This deployment is bring-your-own-key: send X-Groq-Api-Key "
                "(get one at console.groq.com/keys). It is used for this request only.",
            )
        if byok and not x_groq_api_key.strip().startswith("gsk_"):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "X-Groq-Api-Key doesn't look like a Groq key")
        if byok:
            # Listing models spends no tokens. Without this a bad key would silently fall back
            # to the heuristic reasoner, and the caller would never know.
            problem = await asyncio.to_thread(llm_mod.validate_groq_key, x_groq_api_key, settings.groq_model)
            if problem:
                raise HTTPException(status.HTTP_401_UNAUTHORIZED, problem)

        run = await svc.runs.create(body.model_dump(), created_by=p.id)
        await svc.audit.record(
            run.id,
            p.id,
            "complaint.received",
            {
                "channel": body.channel,
                "customer_email": body.customer_email,
                "subject": body.subject,
                "submitted_by_role": p.role,
            },
        )
        job = Job("start_workflow", run.id)
        if byok:
            # The key stays in this process's memory for this one run: it never goes on the queue,
            # into the database, the checkpoint or the logs.
            reasoner = make_reasoner("groq", x_groq_api_key.strip(), settings.groq_model)

            async def run_now() -> None:
                try:
                    await handle_job(svc, job, reasoner)
                except Exception as exc:
                    log.exception("run %s failed", run.id)
                    await mark_failed(svc, job, type(exc).__name__)

            if settings.run_jobs_in_request:
                await run_now()
            else:
                task = asyncio.create_task(run_now())
                app.state.background.add(task)
                task.add_done_callback(app.state.background.discard)
        else:
            await svc.queue.enqueue(job)
        return {
            "run_id": run.id,
            "status": "received",
            "links": {"self": f"/v1/workflows/{run.id}", "audit": f"/v1/workflows/{run.id}/audit"},
        }

    def run_view(run, values: dict[str, Any] | None = None) -> dict:
        out = {
            "run_id": run.id,
            "workflow": run.workflow,
            "status": run.status,
            "complaint": run.complaint,
            "summary": run.summary,
            "error": run.error,
            "created_by": run.created_by,
            "created_at": run.created_at,
            "updated_at": run.updated_at,
        }
        if values is not None:
            out["state"] = {
                k: values.get(k)
                for k in (
                    "ticket_id",
                    "triage",
                    "customer",
                    "order",
                    "stock",
                    "policy",
                    "proposal",
                    "approval_id",
                    "decision",
                    "executed",
                    "outcome",
                    "error",
                )
            }
        return out

    @app.get("/v1/workflows")
    async def list_workflows(
        status_: Annotated[str | None, Query(alias="status")] = None,
        limit: int = 50,
        _: Principal = Depends(require("workflows:read")),
        svc: Services = Depends(services),
    ) -> list[dict]:
        return [run_view(r) for r in await svc.runs.list(status_, min(limit, 200))]

    @app.get("/v1/workflows/{run_id}")
    async def get_workflow(
        run_id: str, _: Principal = Depends(require("workflows:read")), svc: Services = Depends(services)
    ) -> dict:
        run = await svc.runs.get(run_id)
        if run is None:
            raise HTTPException(404, "run not found")
        state = await svc.engine.state(run_id)
        return {
            **run_view(run, state["values"]),
            "next": state["next"],
            "waiting_for_human": state["waiting_for_human"],
        }

    @app.get("/v1/workflows/{run_id}/audit")
    async def get_audit(
        run_id: str, _: Principal = Depends(require("audit:read")), svc: Services = Depends(services)
    ) -> dict:
        if await svc.runs.get(run_id) is None:
            raise HTTPException(404, "run not found")
        events = await svc.audit.events(run_id)
        return {
            "run_id": run_id,
            "integrity": await svc.audit.verify(run_id),
            "events": [
                {
                    "seq": e.seq,
                    "timestamp": e.timestamp,
                    "actor": e.actor,
                    "type": e.event_type,
                    "data": e.data,
                    "hash": e.hash,
                }
                for e in events
            ],
        }

    def approval_view(a) -> dict:
        return {
            "approval_id": a.id,
            "run_id": a.run_id,
            "status": a.status,
            "amount": a.amount,
            "required_role": a.required_role,
            "proposal": a.proposal,
            "decided_by": a.decided_by,
            "decided_role": a.decided_role,
            "decision": a.decision,
            "created_at": a.created_at,
            "decided_at": a.decided_at,
        }

    @app.get("/v1/approvals")
    async def list_approvals(
        status_: Annotated[str | None, Query(alias="status")] = "pending",
        _: Principal = Depends(require("approvals:read")),
        svc: Services = Depends(services),
    ) -> list[dict]:
        return [approval_view(a) for a in await svc.runs.list_approvals(status_ or None)]

    @app.get("/v1/approvals/{approval_id}")
    async def get_approval(
        approval_id: str, _: Principal = Depends(require("approvals:read")), svc: Services = Depends(services)
    ) -> dict:
        a = await svc.runs.get_approval(approval_id)
        if a is None:
            raise HTTPException(404, "approval not found")
        return approval_view(a)

    @app.post("/v1/approvals/{approval_id}/decision", status_code=status.HTTP_202_ACCEPTED)
    async def decide(
        approval_id: str,
        body: DecisionIn,
        p: Principal = Depends(require("approvals:decide")),
        svc: Services = Depends(services),
    ) -> dict:
        a = await svc.runs.get_approval(approval_id)
        if a is None:
            raise HTTPException(404, "approval not found")
        if a.status != "pending":
            raise HTTPException(409, f"approval already {a.status}")
        run = await svc.runs.get(a.run_id)
        alternatives = a.proposal["alternatives"]
        idx = a.proposal["option_index"] if body.option_index is None else body.option_index
        if idx >= len(alternatives) or alternatives[idx]["action"] == "escalate":
            raise HTTPException(422, "option_index must point to an allowed, executable option")
        amount = float(alternatives[idx]["amount"])

        if body.approved:
            if run is not None and run.created_by == p.id:
                await svc.audit.record(a.run_id, p.id, "approval.denied", {"reason": "requester cannot approve"})
                raise HTTPException(403, "separation of duties: you submitted this complaint")
            try:
                check_can_approve(p, amount)
            except PermissionDenied as exc:
                await svc.audit.record(
                    a.run_id,
                    p.id,
                    "approval.denied",
                    {"approval_id": approval_id, "amount": amount, "reason": str(exc)},
                )
                raise HTTPException(403, str(exc)) from exc

        decision = {
            "approved": body.approved,
            "approver_id": p.id,
            "approver_role": p.role,
            "comment": body.comment,
            "option_index": idx,
        }
        decided = await svc.runs.decide(
            approval_id, approved=body.approved, user_id=p.id, role=p.role, decision=decision
        )
        if decided is None:
            raise HTTPException(409, "approval was decided by someone else")
        await svc.audit.record(
            a.run_id,
            p.id,
            "approval.decided",
            {"approval_id": approval_id, **decision, "amount": amount, "action": alternatives[idx]["action"]},
        )
        await svc.runs.update(a.run_id, status="executing" if body.approved else "running")
        await svc.queue.enqueue(Job("resume_workflow", a.run_id, {"decision": decision}))
        return {"approval_id": approval_id, "status": decided.status, "run_id": a.run_id}

    @app.get("/v1/integrations")
    async def integrations(
        _: Principal = Depends(require("integrations:read")), svc: Services = Depends(services)
    ) -> dict:
        return {
            "adapters": svc.adapters.describe(),
            "configured": {
                "crm": settings.crm_adapter,
                "erp": settings.erp_adapter,
                "ticketing": settings.ticketing_adapter,
                "email": settings.email_adapter,
            },
            "queue": svc.queue.name,
        }

    return app


app = create_app()
