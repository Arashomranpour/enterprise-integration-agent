"""Background worker: `python -m app.worker`. Pulls jobs from Redis or SQS and runs workflow steps."""

from __future__ import annotations

import asyncio
import logging
import signal

from app.config import get_settings
from app.jobs.handlers import handle_job, mark_failed
from app.jobs.queue import RedisQueue
from app.services import build_services

log = logging.getLogger("eia.worker")


async def run_worker(stop: asyncio.Event | None = None) -> None:
    settings = get_settings()
    if settings.queue_backend == "inline":
        raise SystemExit("QUEUE_BACKEND=inline runs jobs inside the API; set redis or sqs to use a worker")
    stop = stop or asyncio.Event()
    async with build_services(settings) as services:
        q = services.queue
        if isinstance(q, RedisQueue):
            if n := await q.requeue_stuck():
                log.warning("requeued %d job(s) left by a previous worker", n)
        log.info("worker started: queue=%s adapters=%s", q.name, services.adapters.describe())
        while not stop.is_set():
            try:
                job = await q.dequeue(wait_s=5)
            except Exception:
                log.exception("queue unavailable; retrying in 5s")
                await asyncio.sleep(5)
                continue
            if job is None:
                continue
            log.info("job %s %s run=%s attempt=%d", job.id, job.type, job.run_id, job.attempts + 1)
            try:
                await handle_job(services, job)
                await q.ack(job)
            except Exception as exc:
                log.exception("job %s failed", job.id)
                if not await q.retry_or_dead_letter(job, settings.job_max_attempts, repr(exc)):
                    await mark_failed(services, job, repr(exc))


def main() -> None:
    logging.basicConfig(level=get_settings().log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    stop = asyncio.Event()

    async def runner() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:  # Windows
                pass
        await run_worker(stop)

    asyncio.run(runner())


if __name__ == "__main__":
    main()
