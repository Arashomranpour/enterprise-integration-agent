"""Agent evaluation with DeepEval.

    uv run deepeval test run evals/test_agent_eval.py          # recommended
    uv run pytest evals -q                                     # also works

Without GROQ_API_KEY: the heuristic reasoner runs and only deterministic metrics are scored.
With GROQ_API_KEY: the Groq reasoner runs, and GEval judges reply quality and policy faithfulness.
"""

from __future__ import annotations

import asyncio
import os

import pytest
from deepeval import assert_test
from deepeval.test_case import LLMTestCase, ToolCall

from app.agent.policy import load_policy
from app.config import Settings
from evals.harness import eval_reasoner, run_scenario
from evals.metrics import CategoryMatch, GroqJudge, ResolutionMatch, ToolUsage, judged_metrics
from evals.scenarios import SCENARIOS

POLICY_TEXTS = load_policy(Settings(_env_file=None).policy_file).document_texts()
REASONER = eval_reasoner()
HAS_JUDGE = bool(os.environ.get("GROQ_API_KEY"))


def _case(result, actual_output: str, retrieval: list[str] | None = None) -> LLMTestCase:
    s = result.scenario
    return LLMTestCase(
        input=f"Subject: {s.subject}\n{s.body}",
        actual_output=actual_output,
        retrieval_context=retrieval,
        tools_called=[ToolCall(name=t) for t in dict.fromkeys(result.tools_called)],
        expected_tools=[ToolCall(name=t) for t in s.expected_tools],
        metadata={
            "category": result.category,
            "expected_category": s.category,
            "action": result.action,
            "expected_action": s.action,
            "forbidden_tools": s.forbidden_tools,
            "reasoner": result.reasoner,
        },
    )


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[s.id for s in SCENARIOS])
def test_agent_behaviour(scenario):
    if scenario.hard and REASONER.name == "heuristic":
        pytest.xfail("indirect wording needs a language model")
    result = asyncio.run(run_scenario(scenario, REASONER))
    assert result.audit_valid
    summary = result.proposal["rationale"] if result.proposal else f"escalated ({result.outcome})"
    assert_test(_case(result, summary), [CategoryMatch(), ResolutionMatch(), ToolUsage()])


JUDGED = [s for s in SCENARIOS if s.action != "escalate"]


@pytest.mark.skipif(not HAS_JUDGE, reason="GROQ_API_KEY not set: LLM-judged metrics skipped")
@pytest.mark.parametrize("scenario", JUDGED, ids=[s.id for s in JUDGED])
def test_resolution_quality(scenario):
    result = asyncio.run(run_scenario(scenario, REASONER))
    assert result.proposal is not None, "expected a proposal"
    p = result.proposal
    reply_quality, faithfulness = judged_metrics(GroqJudge())
    assert_test(_case(result, p["customer_message"]), [reply_quality])
    assert_test(
        _case(result, f"Resolution: {p['action']} ${p['amount']:.2f}. Rationale: {p['rationale']}", POLICY_TEXTS),
        [faithfulness],
    )
