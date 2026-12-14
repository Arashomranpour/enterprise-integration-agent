"""Tamper-evident audit trail: every event carries the hash of the previous one in its run."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select

from app.db import AuditEvent, Database

GENESIS = "0" * 64
REDACT_KEYS = {"api_key", "access_token", "password", "authorization", "groq_api_key"}


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: ("***" if k.lower() in REDACT_KEYS else _redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    return value


def _digest(prev_hash: str, run_id: str, seq: int, ts: str, actor: str, event_type: str, data: dict) -> str:
    payload = json.dumps(
        {"prev": prev_hash, "run": run_id, "seq": seq, "ts": ts, "actor": actor, "type": event_type, "data": data},
        sort_keys=True,
        default=str,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _ts(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="microseconds")


class AuditLog:
    def __init__(self, db: Database):
        self.db = db

    async def record(self, run_id: str, actor: str, event_type: str, data: dict[str, Any] | None = None) -> None:
        data = json.loads(json.dumps(_redact(data or {}), default=str))
        async with self.db.session() as s, s.begin():
            last = (
                await s.execute(
                    select(AuditEvent.seq, AuditEvent.hash)
                    .where(AuditEvent.run_id == run_id)
                    .order_by(AuditEvent.seq.desc())
                    .limit(1)
                    .with_for_update()
                )
            ).first()
            seq, prev = (last[0] + 1, last[1]) if last else (1, GENESIS)
            now = datetime.now(UTC)
            s.add(
                AuditEvent(
                    run_id=run_id,
                    seq=seq,
                    timestamp=now,
                    actor=actor,
                    event_type=event_type,
                    data=data,
                    prev_hash=prev,
                    hash=_digest(prev, run_id, seq, _ts(now), actor, event_type, data),
                )
            )

    async def events(self, run_id: str) -> list[AuditEvent]:
        async with self.db.session() as s:
            rows = await s.execute(select(AuditEvent).where(AuditEvent.run_id == run_id).order_by(AuditEvent.seq))
            return list(rows.scalars())

    async def verify(self, run_id: str) -> dict[str, Any]:
        prev = GENESIS
        events = await self.events(run_id)
        for i, ev in enumerate(events, start=1):
            expected = _digest(prev, ev.run_id, ev.seq, _ts(ev.timestamp), ev.actor, ev.event_type, ev.data)
            if ev.seq != i or ev.prev_hash != prev or ev.hash != expected:
                return {"valid": False, "events": len(events), "broken_at_seq": ev.seq}
            prev = ev.hash
        return {"valid": True, "events": len(events), "head": prev}

    async def count(self, run_id: str) -> int:
        async with self.db.session() as s:
            return (await s.execute(select(func.count()).where(AuditEvent.run_id == run_id))).scalar_one()
