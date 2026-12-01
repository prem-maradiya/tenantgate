"""Quality evals: DeepEval with an LLM judge, or an offline heuristic scorer.

Two ways answers get scored:
  * Live sampling: a fraction of real gateway traffic (tenant.eval_sample_rate)
    is scored for answer relevancy in the background, after the response is sent.
  * Eval runs: a tenant submits a dataset of test cases; each case is sent to
    a chosen model and scored on the selected metrics. Runs can be compared on
    the dashboard (e.g. gpt-4o-mini vs claude-haiku-4-5 on the same dataset).

EVAL_JUDGE_MODEL set   -> DeepEval metrics, judged by that model via LiteLLM.
EVAL_JUDGE_MODEL empty -> transparent keyword-overlap heuristics (offline, free).
Every stored score records which evaluator produced it.
"""

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass
from statistics import mean
from uuid import UUID

from app.config import get_settings
from app.db import tenant_tx
from app.deps import Principal

os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "YES")
log = logging.getLogger("tenantgate.evals")

METRIC_REQUIREMENTS = {
    "answer_relevancy": None,
    "correctness": "expected_output",
    "faithfulness": "context",
}


@dataclass(frozen=True)
class MetricScore:
    score: float
    passed: bool
    reason: str
    evaluator: str


# ----------------------------------------------------------------- heuristics

_WORD = re.compile(r"[a-z0-9]+")
_STOP = frozenset(
    "a an the is are was were be been being of to in on at for and or but with what whats how "
    "why when where which who do does did can could should would will please me my i you your "
    "it its this that these those there their they them as by from about into than then so "
    "if not no yes s t just also more most such any some all each other".split()
)


def _terms(text: str) -> list[str]:
    return [w for w in _WORD.findall(text.lower()) if w not in _STOP and len(w) > 1]


def _heuristic(metric: str, *, input: str, actual: str, expected: str | None,
               context: list[str] | None, threshold: float) -> MetricScore:
    answer_terms = set(_terms(actual))

    if metric == "answer_relevancy":
        question_terms = set(_terms(input))
        if not question_terms:
            score, reason = 1.0, "Question has no key terms to check."
        else:
            covered = question_terms & answer_terms
            score = len(covered) / len(question_terms)
            missing = sorted(question_terms - covered)[:5]
            reason = f"Answer addresses {len(covered)}/{len(question_terms)} key terms of the question"
            reason += f"; missing: {', '.join(missing)}." if missing else "."

    elif metric == "correctness":
        exp, act = _terms(expected or ""), _terms(actual)
        common = set(exp) & set(act)
        if not exp or not act or not common:
            score, reason = 0.0, "No overlap with the expected answer."
        else:
            precision = len(common) / len(set(act))
            recall = len(common) / len(set(exp))
            score = 2 * precision * recall / (precision + recall)
            reason = f"Token F1 vs expected answer: recall {recall:.2f}, precision {precision:.2f}."

    elif metric == "faithfulness":
        ctx_terms = set(_terms(" ".join(context or [])))
        if not answer_terms:
            score, reason = 0.0, "Empty answer."
        else:
            supported = answer_terms & ctx_terms
            score = len(supported) / len(answer_terms)
            unsupported = sorted(answer_terms - ctx_terms)[:5]
            reason = f"{score:.0%} of the answer's key terms appear in the context"
            reason += f"; unsupported: {', '.join(unsupported)}." if unsupported else "."
    else:
        raise ValueError(f"Unknown metric {metric}")

    score = round(max(0.0, min(1.0, score)), 4)
    return MetricScore(score, score >= threshold, reason + " (heuristic)", "heuristic")


# ------------------------------------------------------------------- deepeval

def _judge():
    """A DeepEval judge that calls any model through LiteLLM."""
    import litellm
    from deepeval.models import DeepEvalBaseLLM

    class LiteLLMJudge(DeepEvalBaseLLM):
        def __init__(self, model: str):
            self._name = model
            super().__init__(model)

        def load_model(self):
            return self._name

        def get_model_name(self):
            return self._name

        def _kwargs(self, prompt: str, schema) -> dict:
            kw = {"model": self._name, "messages": [{"role": "user", "content": prompt}],
                  "temperature": 0}
            if schema is not None and litellm.supports_response_schema(model=self._name):
                kw["response_format"] = schema
            return kw

        @staticmethod
        def _parse(text: str, schema):
            if schema is None:
                return text
            try:
                return schema.model_validate_json(text)
            except Exception:
                start, end = text.find("{"), text.rfind("}")
                return schema.model_validate(json.loads(text[start:end + 1]))

        def generate(self, prompt: str, schema=None, **_):
            resp = litellm.completion(**self._kwargs(prompt, schema))
            return self._parse(resp.choices[0].message.content, schema)

        async def a_generate(self, prompt: str, schema=None, **_):
            resp = await litellm.acompletion(**self._kwargs(prompt, schema))
            return self._parse(resp.choices[0].message.content, schema)

    return LiteLLMJudge(get_settings().eval_judge_model)


async def _deepeval(metric: str, *, input: str, actual: str, expected: str | None,
                    context: list[str] | None, threshold: float) -> MetricScore:
    from deepeval.metrics import AnswerRelevancyMetric, FaithfulnessMetric, GEval
    from deepeval.test_case import LLMTestCase, LLMTestCaseParams

    judge = _judge()
    if metric == "answer_relevancy":
        m = AnswerRelevancyMetric(threshold=threshold, model=judge, include_reason=True)
    elif metric == "faithfulness":
        m = FaithfulnessMetric(threshold=threshold, model=judge, include_reason=True)
    elif metric == "correctness":
        m = GEval(
            name="Correctness",
            criteria=(
                "Judge whether the actual output is factually correct and consistent with "
                "the expected output. Missing key facts or contradicting it lowers the score; "
                "different wording is fine."
            ),
            evaluation_params=[
                LLMTestCaseParams.INPUT,
                LLMTestCaseParams.ACTUAL_OUTPUT,
                LLMTestCaseParams.EXPECTED_OUTPUT,
            ],
            model=judge,
            threshold=threshold,
        )
    else:
        raise ValueError(f"Unknown metric {metric}")

    case = LLMTestCase(input=input, actual_output=actual, expected_output=expected,
                       retrieval_context=context)
    await m.a_measure(case, _show_indicator=False)
    return MetricScore(float(m.score), bool(m.is_successful()), m.reason or "", "deepeval")


async def score(metric: str, *, input: str, actual: str, expected: str | None = None,
                context: list[str] | None = None, threshold: float = 0.5) -> MetricScore:
    args = dict(input=input, actual=actual, expected=expected, context=context, threshold=threshold)
    if get_settings().evaluator_name == "deepeval":
        try:
            return await _deepeval(metric, **args)
        except Exception as exc:  # judge down / bad key: degrade, but say so
            log.warning("DeepEval failed for %s, using heuristic: %s", metric, exc)
            fallback = _heuristic(metric, **args)
            return MetricScore(fallback.score, fallback.passed,
                               f"DeepEval failed ({type(exc).__name__}); {fallback.reason}",
                               "heuristic")
    return _heuristic(metric, **args)


# --------------------------------------------------------------- live sampling

LIVE_METRIC = "answer_relevancy"
LIVE_THRESHOLD = 0.5


async def evaluate_live_request(tenant_id: UUID, request_id: UUID, question: str, answer: str) -> None:
    try:
        s = await score(LIVE_METRIC, input=question, actual=answer, threshold=LIVE_THRESHOLD)
        async with tenant_tx(tenant_id) as conn:
            await conn.execute(
                """
                INSERT INTO eval_results (request_id, input, actual_output, metric, score,
                                          threshold, passed, reason, evaluator)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                """,
                request_id, question, answer, LIVE_METRIC, s.score, LIVE_THRESHOLD,
                s.passed, s.reason, s.evaluator,
            )
    except Exception:
        log.exception("Live eval failed for request %s", request_id)


# ------------------------------------------------------------------ eval runs

async def run_eval(principal: Principal, run_id: UUID, model: str, metrics: list[str],
                   threshold: float, cases: list[dict]) -> None:
    # Imported here to avoid a cycle (gateway imports this module).
    from app.services import budget, llm
    from app.services.request_log import log_request

    tenant_id = principal.tenant_id
    async with tenant_tx(tenant_id) as conn:
        await conn.execute("UPDATE eval_runs SET status = 'running' WHERE id = $1", run_id)

    sem = asyncio.Semaphore(4)

    async def run_case(i: int, case: dict) -> dict:
        async with sem:
            messages = []
            if case.get("context"):
                messages.append({
                    "role": "system",
                    "content": "Answer using only this context:\n" + "\n".join(case["context"]),
                })
            messages.append({"role": "user", "content": case["input"]})

            result, error = None, None
            try:
                result = await llm.chat(model, messages)
            except llm.LLMUnavailableError as exc:
                error = str(exc)

            async with tenant_tx(tenant_id) as conn:
                request_id = await log_request(
                    conn, principal, source="eval", model_requested=model,
                    model_used=result.model_used if result else None, messages=messages,
                    response=result.content if result else None,
                    prompt_tokens=result.prompt_tokens if result else 0,
                    completion_tokens=result.completion_tokens if result else 0,
                    cost_usd=result.cost_usd if result else 0.0,
                    latency_ms=result.latency_ms if result else 0,
                    status="ok" if result else "error", error=error,
                )
            if result:
                await budget.charge(tenant_id, result.total_tokens)

            actual = result.content if result else ""
            scores = {}
            for metric in metrics:
                if result:
                    scores[metric] = await score(
                        metric, input=case["input"], actual=actual,
                        expected=case.get("expected_output"), context=case.get("context"),
                        threshold=threshold,
                    )
                else:
                    scores[metric] = MetricScore(0.0, False, f"Model call failed: {error}",
                                                 get_settings().evaluator_name)

            async with tenant_tx(tenant_id) as conn:
                await conn.executemany(
                    """
                    INSERT INTO eval_results (run_id, request_id, case_index, input, actual_output,
                        expected_output, metric, score, threshold, passed, reason, evaluator)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                    """,
                    [
                        (run_id, request_id, i, case["input"], actual, case.get("expected_output"),
                         metric, s.score, threshold, s.passed, s.reason, s.evaluator)
                        for metric, s in scores.items()
                    ],
                )
            return {"result": result, "scores": scores}

    try:
        outcomes = await asyncio.gather(*(run_case(i, c) for i, c in enumerate(cases)))
        ok = [o["result"] for o in outcomes if o["result"]]
        summary = {
            "metrics": {
                m: {
                    "avg_score": round(mean(o["scores"][m].score for o in outcomes), 4),
                    "pass_rate": round(mean(o["scores"][m].passed for o in outcomes), 4),
                }
                for m in metrics
            },
            "pass_rate": round(mean(all(s.passed for s in o["scores"].values()) for o in outcomes), 4),
            "avg_score": round(mean(s.score for o in outcomes for s in o["scores"].values()), 4),
            "failed_calls": len(outcomes) - len(ok),
            "total_tokens": sum(r.total_tokens for r in ok),
            "cost_usd": round(sum(r.cost_usd for r in ok), 6),
            "avg_latency_ms": round(mean(r.latency_ms for r in ok)) if ok else None,
            "evaluators": sorted({s.evaluator for o in outcomes for s in o["scores"].values()}),
        }
        async with tenant_tx(tenant_id) as conn:
            await conn.execute(
                "UPDATE eval_runs SET status = 'completed', summary = $2::jsonb, "
                "completed_at = now() WHERE id = $1",
                run_id, summary,
            )
    except Exception as exc:
        log.exception("Eval run %s failed", run_id)
        async with tenant_tx(tenant_id) as conn:
            await conn.execute(
                "UPDATE eval_runs SET status = 'failed', error = $2, completed_at = now() "
                "WHERE id = $1",
                run_id, f"{type(exc).__name__}: {exc}"[:1000],
            )
