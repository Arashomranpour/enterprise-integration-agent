"""Runs and resumes workflow instances on top of a durable LangGraph checkpointer."""

from __future__ import annotations

import contextlib
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from app.agent.gateway import ToolGateway
from app.agent.graph import Deps, build_graph
from app.agent.llm import HeuristicReasoner, Reasoner
from app.agent.policy import Policy
from app.audit import AuditLog
from app.runs import RunStore


@contextlib.asynccontextmanager
async def open_checkpointer(url: str, iam_region: str | None = None):
    """memory | sqlite:///path | postgresql://..."""
    if url == "memory":
        yield InMemorySaver()
    elif url.startswith("sqlite"):
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        async with AsyncSqliteSaver.from_conn_string(url.removeprefix("sqlite:///")) as saver:
            yield saver
    elif url.startswith("postgres"):
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
        from psycopg.rows import dict_row
        from psycopg_pool import AsyncConnectionPool

        # A pool that checks each connection before use: serverless Postgres (and Lambda freezing
        # between requests) drops idle connections, which a single long-lived connection can't survive.
        extra: dict[str, Any] = {}
        if iam_region:
            from app.db_auth import iam_connection_class

            extra["connection_class"] = iam_connection_class(url, iam_region)
        async with AsyncConnectionPool(
            url,
            **extra,
            min_size=0,
            max_size=5,
            open=False,
            check=AsyncConnectionPool.check_connection,
            kwargs={"autocommit": True, "prepare_threshold": None, "row_factory": dict_row},
        ) as pool:
            saver = AsyncPostgresSaver(pool)
            await saver.setup()
            yield saver
    else:
        raise ValueError(f"unsupported checkpoint url {url!r}")


class WorkflowEngine:
    def __init__(
        self, checkpointer: BaseCheckpointSaver, gateway: ToolGateway, policy: Policy, audit: AuditLog, runs: RunStore
    ):
        self.checkpointer = checkpointer
        self.gateway = gateway
        self.policy = policy
        self.audit = audit
        self.runs = runs

    def _graph(self, reasoner: Reasoner | None):
        deps = Deps(
            gateway=self.gateway,
            reasoner=reasoner or HeuristicReasoner(),
            policy=self.policy,
            audit=self.audit,
            runs=self.runs,
        )
        # Compiled per call so a per-request (BYOK) model client never outlives the call or hits the checkpoint.
        return build_graph(deps).compile(checkpointer=self.checkpointer)

    @staticmethod
    def _config(run_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": run_id}}

    async def start(self, run_id: str, reasoner: Reasoner | None = None) -> dict[str, Any]:
        """Run until the workflow finishes or waits for a human. Safe to call again after a crash."""
        graph, config = self._graph(reasoner), self._config(run_id)
        snapshot = await graph.aget_state(config)
        if not snapshot.values:
            run = await self.runs.get(run_id)
            if run is None:
                raise KeyError(run_id)
            await graph.ainvoke({"run_id": run_id, "complaint": run.complaint, "executed": []}, config)
        elif snapshot.next and not self._pending_interrupt(snapshot):
            await graph.ainvoke(None, config)  # continue a run that crashed mid-way
        return await self.state(run_id)

    async def resume(self, run_id: str, decision: dict[str, Any]) -> dict[str, Any]:
        """Deliver a human decision. If the decision was already delivered (job retry), just continue."""
        graph, config = self._graph(None), self._config(run_id)
        snapshot = await graph.aget_state(config)
        if self._pending_interrupt(snapshot):
            await graph.ainvoke(Command(resume=decision), config)
        elif snapshot.next:
            await graph.ainvoke(None, config)
        return await self.state(run_id)

    @staticmethod
    def _pending_interrupt(snapshot) -> bool:
        return any(task.interrupts for task in snapshot.tasks)

    async def state(self, run_id: str) -> dict[str, Any]:
        graph = self._graph(None)
        snapshot = await graph.aget_state(self._config(run_id))
        return {
            "values": snapshot.values,
            "next": list(snapshot.next),
            "waiting_for_human": self._pending_interrupt(snapshot),
        }
