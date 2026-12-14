"""What a job does. Used by the worker (redis/sqs) and by the inline queue."""

from __future__ import annotations

from app.agent.llm import Reasoner
from app.jobs.queue import Job
from app.services import Services


async def handle_job(services: Services, job: Job, reasoner: Reasoner | None = None) -> None:
    if job.type == "start_workflow":
        await services.engine.start(job.run_id, reasoner or services.server_reasoner())
    elif job.type == "resume_workflow":
        await services.engine.resume(job.run_id, job.payload["decision"])
    else:
        raise ValueError(f"unknown job type {job.type}")


async def mark_failed(services: Services, job: Job, error: str) -> None:
    await services.runs.update(job.run_id, status="failed", error=error[:2000])
    await services.audit.record(
        job.run_id,
        "system:worker",
        "workflow.failed",
        {"job": job.type, "attempts": job.attempts, "error": error[:500]},
    )
