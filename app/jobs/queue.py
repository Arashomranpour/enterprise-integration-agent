"""Background job queue. Same interface over three backends:

* inline: runs jobs as asyncio tasks in the API process (local dev, tests).
* redis:  reliable list queue (BLMOVE into a processing list, ack removes it, failures retry then dead-letter).
* sqs:    AWS SQS; un-acked messages reappear after the visibility timeout, and the queue's redrive policy
          moves them to a dead-letter queue after N receives (see infra/terraform).

Jobs carry ids and decisions only, never secrets.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from typing import Any, Literal, Protocol

from app.config import Settings

log = logging.getLogger(__name__)

JobType = Literal["start_workflow", "resume_workflow"]


@dataclass
class Job:
    type: JobType
    run_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    attempts: int = 0
    receipt: str | None = None  # backend handle, not serialized

    def to_json(self) -> str:
        d = asdict(self)
        d.pop("receipt")
        return json.dumps(d)

    @classmethod
    def from_json(cls, raw: str | bytes, receipt: str | None = None) -> Job:
        return cls(**json.loads(raw), receipt=receipt)


Handler = Callable[[Job], Awaitable[None]]


class JobQueue(Protocol):
    name: str

    async def enqueue(self, job: Job) -> None: ...

    async def dequeue(self, wait_s: float = 5.0) -> Job | None: ...

    async def ack(self, job: Job) -> None: ...

    async def retry_or_dead_letter(self, job: Job, max_attempts: int, error: str) -> bool:
        """Returns True if the job will be retried."""
        ...

    async def close(self) -> None: ...


class InlineQueue:
    """Executes jobs in-process right away (with retries). `bind()` sets the handler."""

    name = "inline"

    def __init__(self, max_attempts: int = 3, backoff_s: float = 0.2, in_request: bool = False):
        # in_request: enqueue() runs the job to completion before returning (serverless).
        self.in_request = in_request
        self._handler: Handler | None = None
        self._on_dead: Callable[[Job, str], Awaitable[None]] | None = None
        self._tasks: set[asyncio.Task] = set()
        self.max_attempts = max_attempts
        self.backoff_s = backoff_s
        self.dead_letters: list[tuple[Job, str]] = []

    def bind(self, handler: Handler, on_dead: Callable[[Job, str], Awaitable[None]] | None = None) -> None:
        self._handler = handler
        self._on_dead = on_dead

    async def enqueue(self, job: Job) -> None:
        if self._handler is None:
            raise RuntimeError("InlineQueue has no handler bound")
        if self.in_request:
            await self._run(job)
            return
        task = asyncio.create_task(self._run(job))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run(self, job: Job) -> None:
        while True:
            job.attempts += 1
            try:
                await self._handler(job)
                return
            except Exception as exc:
                log.warning("job %s attempt %s failed: %s", job.id, job.attempts, exc)
                if job.attempts >= self.max_attempts:
                    self.dead_letters.append((job, repr(exc)))
                    if self._on_dead is not None:
                        await self._on_dead(job, repr(exc))
                    return
                await asyncio.sleep(self.backoff_s * job.attempts)

    async def drain(self) -> None:
        """Wait for all in-flight jobs (tests)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def dequeue(self, wait_s: float = 5.0) -> Job | None:
        return None

    async def ack(self, job: Job) -> None:
        return None

    async def retry_or_dead_letter(self, job: Job, max_attempts: int, error: str) -> bool:
        return False

    async def close(self) -> None:
        await self.drain()


class RedisQueue:
    name = "redis"

    def __init__(self, url: str, key: str = "eia:jobs"):
        from redis.asyncio import Redis

        # The socket timeout must outlast the blocking BLMOVE wait, or idle polls raise TimeoutError.
        self.redis = Redis.from_url(url, decode_responses=True, socket_timeout=60, health_check_interval=30)
        self.key, self.processing, self.dlq = key, f"{key}:processing", f"{key}:dead"

    async def enqueue(self, job: Job) -> None:
        await self.redis.lpush(self.key, job.to_json())

    async def dequeue(self, wait_s: float = 5.0) -> Job | None:
        raw = await self.redis.blmove(self.key, self.processing, wait_s, "RIGHT", "LEFT")
        return Job.from_json(raw, receipt=raw) if raw else None

    async def ack(self, job: Job) -> None:
        await self.redis.lrem(self.processing, 1, job.receipt)

    async def retry_or_dead_letter(self, job: Job, max_attempts: int, error: str) -> bool:
        await self.ack(job)
        job.attempts += 1
        if job.attempts >= max_attempts:
            await self.redis.lpush(self.dlq, json.dumps({"job": json.loads(job.to_json()), "error": error}))
            return False
        await self.redis.lpush(self.key, job.to_json())
        return True

    async def requeue_stuck(self) -> int:
        """On worker start: jobs left in processing by a crashed worker go back to the queue."""
        n = 0
        while await self.redis.lmove(self.processing, self.key, "RIGHT", "LEFT"):
            n += 1
        return n

    async def close(self) -> None:
        await self.redis.aclose()


class SQSQueue:
    name = "sqs"

    def __init__(self, queue_url: str, region: str):
        import aioboto3

        self.queue_url = queue_url
        self.region = region
        self._session = aioboto3.Session()

    def _client(self):
        return self._session.client("sqs", region_name=self.region)

    async def enqueue(self, job: Job) -> None:
        async with self._client() as sqs:
            await sqs.send_message(QueueUrl=self.queue_url, MessageBody=job.to_json())

    async def dequeue(self, wait_s: float = 5.0) -> Job | None:
        async with self._client() as sqs:
            resp = await sqs.receive_message(
                QueueUrl=self.queue_url,
                MaxNumberOfMessages=1,
                WaitTimeSeconds=min(int(wait_s), 20),
                MessageSystemAttributeNames=["ApproximateReceiveCount"],
            )
        msgs = resp.get("Messages", [])
        if not msgs:
            return None
        m = msgs[0]
        job = Job.from_json(m["Body"], receipt=m["ReceiptHandle"])
        job.attempts = int(m.get("Attributes", {}).get("ApproximateReceiveCount", "1")) - 1
        return job

    async def ack(self, job: Job) -> None:
        async with self._client() as sqs:
            await sqs.delete_message(QueueUrl=self.queue_url, ReceiptHandle=job.receipt)

    async def retry_or_dead_letter(self, job: Job, max_attempts: int, error: str) -> bool:
        # Leave the message: SQS re-delivers it after the visibility timeout and the redrive policy
        # dead-letters it after maxReceiveCount. Shorten the wait so the retry comes sooner.
        async with self._client() as sqs:
            await sqs.change_message_visibility(
                QueueUrl=self.queue_url, ReceiptHandle=job.receipt, VisibilityTimeout=min(30 * (job.attempts + 1), 300)
            )
        return job.attempts + 1 < max_attempts

    async def close(self) -> None:
        return None


def build_queue(settings: Settings) -> JobQueue:
    if settings.queue_backend == "redis":
        return RedisQueue(settings.redis_url)
    if settings.queue_backend == "sqs":
        if not settings.sqs_queue_url:
            raise ValueError("QUEUE_BACKEND=sqs needs SQS_QUEUE_URL")
        return SQSQueue(settings.sqs_queue_url, settings.aws_region)
    return InlineQueue(max_attempts=settings.job_max_attempts, in_request=settings.run_jobs_in_request)
