"""Workflow run and approval records."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.db import Approval, Database, WorkflowRun


class RunStore:
    def __init__(self, db: Database):
        self.db = db

    async def create(self, complaint: dict[str, Any], created_by: str) -> WorkflowRun:
        async with self.db.session() as s, s.begin():
            run = WorkflowRun(complaint=complaint, created_by=created_by, status="received", summary={})
            s.add(run)
        return run

    async def get(self, run_id: str) -> WorkflowRun | None:
        async with self.db.session() as s:
            return await s.get(WorkflowRun, run_id)

    async def list(self, status: str | None = None, limit: int = 50) -> list[WorkflowRun]:
        async with self.db.session() as s:
            q = select(WorkflowRun).order_by(WorkflowRun.created_at.desc()).limit(limit)
            if status:
                q = q.where(WorkflowRun.status == status)
            return list((await s.execute(q)).scalars())

    async def update(self, run_id: str, *, status: str | None = None, error: str | None = None, **summary: Any) -> None:
        async with self.db.session() as s, s.begin():
            run = await s.get(WorkflowRun, run_id)
            if run is None:
                return
            if status:
                run.status = status
            if error is not None:
                run.error = error
            if summary:
                run.summary = {**(run.summary or {}), **summary}
            run.updated_at = datetime.now(UTC)

    # --- approvals --------------------------------------------------------------------------------

    async def create_approval(
        self, run_id: str, proposal: dict[str, Any], amount: float, required_role: str
    ) -> Approval:
        async with self.db.session() as s, s.begin():
            existing = (
                await s.execute(select(Approval).where(Approval.run_id == run_id, Approval.status == "pending"))
            ).scalar_one_or_none()
            if existing is not None:
                return existing
            apr = Approval(run_id=run_id, proposal=proposal, amount=amount, required_role=required_role)
            s.add(apr)
        return apr

    async def get_approval(self, approval_id: str) -> Approval | None:
        async with self.db.session() as s:
            return await s.get(Approval, approval_id)

    async def list_approvals(self, status: str | None = "pending") -> list[Approval]:
        async with self.db.session() as s:
            q = select(Approval).order_by(Approval.created_at.desc())
            if status:
                q = q.where(Approval.status == status)
            return list((await s.execute(q)).scalars())

    async def decide(
        self, approval_id: str, *, approved: bool, user_id: str, role: str, decision: dict[str, Any]
    ) -> Approval | None:
        """Atomically moves a pending approval to approved/rejected. None if it was already decided."""
        async with self.db.session() as s, s.begin():
            apr = await s.get(Approval, approval_id, with_for_update=True)
            if apr is None or apr.status != "pending":
                return None
            apr.status = "approved" if approved else "rejected"
            apr.decided_by = user_id
            apr.decided_role = role
            apr.decision = decision
            apr.decided_at = datetime.now(UTC)
        return apr
