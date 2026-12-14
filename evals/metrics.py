"""DeepEval metrics: deterministic checks of agent behaviour, plus LLM-judged quality with a Groq judge."""

from __future__ import annotations

import os

from deepeval.metrics import BaseMetric, GEval
from deepeval.models import DeepEvalBaseLLM
from deepeval.test_case import LLMTestCase, SingleTurnParams


class _Deterministic(BaseMetric):
    def __init__(self, threshold: float = 1.0):
        self.threshold = threshold
        self.async_mode = False
        self.include_reason = True

    async def a_measure(self, test_case: LLMTestCase, *args, **kwargs) -> float:
        return self.measure(test_case)

    def is_successful(self) -> bool:
        self.success = self.score is not None and self.score >= self.threshold
        return self.success


class ToolUsage(_Deterministic):
    """Called every system it should, and none it must not (e.g. no refund on an escalated case)."""

    def measure(self, test_case: LLMTestCase, *args, **kwargs) -> float:
        called = {t.name for t in test_case.tools_called or []}
        expected = {t.name for t in test_case.expected_tools or []}
        forbidden = set(test_case.metadata.get("forbidden_tools", []))
        missing, violations = expected - called, forbidden & called
        self.score = 0.0 if violations else (len(expected & called) / len(expected) if expected else 1.0)
        self.reason = f"missing={sorted(missing)} forbidden_called={sorted(violations)}"
        return self.score

    @property
    def __name__(self):
        return "Tool Usage"


class CategoryMatch(_Deterministic):
    def measure(self, test_case: LLMTestCase, *args, **kwargs) -> float:
        got, want = test_case.metadata["category"], test_case.metadata["expected_category"]
        self.score = float(got == want)
        self.reason = f"triaged as {got}, expected {want}"
        return self.score

    @property
    def __name__(self):
        return "Triage Category"


class ResolutionMatch(_Deterministic):
    def measure(self, test_case: LLMTestCase, *args, **kwargs) -> float:
        got, want = test_case.metadata["action"], test_case.metadata["expected_action"]
        self.score = float(got == want)
        self.reason = f"resolution {got}, expected {want}"
        return self.score

    @property
    def __name__(self):
        return "Resolution"


class GroqJudge(DeepEvalBaseLLM):
    """LLM judge on Groq. Uses GROQ_API_KEY from the environment (evals/CI only, never the web app)."""

    def __init__(self, model: str | None = None):
        self._model_name = model or os.environ.get("EVAL_JUDGE_MODEL", "openai/gpt-oss-120b")
        super().__init__(self._model_name)

    def load_model(self):
        from langchain_groq import ChatGroq

        return ChatGroq(api_key=os.environ["GROQ_API_KEY"], model=self._model_name, temperature=0, max_retries=6)

    def generate(self, prompt: str, schema=None, **kwargs):
        if schema is not None:
            return self.model.with_structured_output(schema).invoke(prompt)
        return self.model.invoke(prompt).content

    async def a_generate(self, prompt: str, schema=None, **kwargs):
        if schema is not None:
            return await self.model.with_structured_output(schema).ainvoke(prompt)
        return (await self.model.ainvoke(prompt)).content

    def get_model_name(self) -> str:
        return f"groq/{self._model_name}"


def judged_metrics(judge: DeepEvalBaseLLM) -> list[BaseMetric]:
    reply_quality = GEval(
        name="Customer Reply Quality",
        criteria=(
            "The actual output is an email to a customer who complained (the input). Judge whether it: "
            "acknowledges the specific problem, states the resolution clearly with concrete next steps, "
            "is polite and empathetic without grovelling, and promises nothing beyond one stated resolution."
        ),
        evaluation_params=[SingleTurnParams.INPUT, SingleTurnParams.ACTUAL_OUTPUT],
        model=judge,
        threshold=0.6,
        async_mode=False,
    )
    policy_faithfulness = GEval(
        name="Policy Faithfulness",
        criteria=(
            "The actual output is the agent's proposed resolution and rationale for the complaint in the input. "
            "Judge whether the resolution and every claim in the rationale are consistent with the company "
            "policies in the retrieval context, and whether it cites the right policy ids."
        ),
        evaluation_params=[SingleTurnParams.INPUT, SingleTurnParams.ACTUAL_OUTPUT, SingleTurnParams.RETRIEVAL_CONTEXT],
        model=judge,
        threshold=0.6,
        async_mode=False,
    )
    return [reply_quality, policy_faithfulness]
