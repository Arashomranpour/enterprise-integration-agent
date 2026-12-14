"""Runs one scenario through the real workflow (mock systems, temp databases) and returns what happened."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from typing import Any

from app.agent.llm import Reasoner, make_reasoner
from app.config import Settings
from app.jobs.queue import InlineQueue
from app.services import build_services
from evals.scenarios import Scenario


@dataclass
class RunResult:
    scenario: Scenario
    category: str
    action: str
    tools_called: list[str]
    proposal: dict[str, Any] | None
    outcome: str
    audit_valid: bool
    reasoner: str


def eval_reasoner() -> Reasoner:
    """EVAL_REASONER=heuristic|groq (default: groq when GROQ_API_KEY is set)."""
    key = os.environ.get("GROQ_API_KEY")
    choice = os.environ.get("EVAL_REASONER", "groq" if key else "heuristic")
    return make_reasoner(choice, key, os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b"))


async def run_scenario(scenario: Scenario, reasoner: Reasoner) -> RunResult:
    with tempfile.TemporaryDirectory() as tmp:
        root = tmp.replace("\\", "/")
        settings = Settings(
            _env_file=None,
            database_url=f"sqlite+aiosqlite:///{root}/app.db",
            checkpoint_url="memory",
            queue_backend="inline",
            API_KEYS=json.dumps({}),
        )
        async with build_services(settings, queue=InlineQueue()) as svc:
            run = await svc.runs.create(
                {
                    "customer_email": scenario.customer_email,
                    "subject": scenario.subject,
                    "body": scenario.body,
                    "channel": "email",
                },
                created_by="eval",
            )
            state = await svc.engine.start(run.id, reasoner)
            proposal = state["values"].get("proposal")
            if state["waiting_for_human"]:
                # The eval approves whatever the agent proposed, to check the execution path too.
                state = await svc.engine.resume(
                    run.id,
                    {
                        "approved": True,
                        "approver_id": "eval-finance",
                        "approver_role": "finance_manager",
                        "option_index": proposal["option_index"],
                    },
                )
            values = state["values"]
            events = await svc.audit.events(run.id)
            tools = [e.data["tool"] for e in events if e.event_type == "tool.called"]
            verified = (await svc.audit.verify(run.id))["valid"]
            mock_store = getattr(svc.adapters.crm, "store", None)
        if mock_store is not None:
            await mock_store.engine.dispose()
    return RunResult(
        scenario=scenario,
        category=values.get("triage", {}).get("category", "?"),
        action=proposal["action"] if proposal else "escalate",
        tools_called=tools,
        proposal=proposal,
        outcome=values.get("outcome", "?"),
        audit_valid=verified,
        reasoner=reasoner.name,
    )
