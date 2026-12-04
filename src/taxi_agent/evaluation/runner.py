import json
import math
from collections import Counter
from decimal import Decimal

from opentelemetry import trace

from taxi_agent.agent.llm_client import client, run_agent
from taxi_agent.config import get_env

judge_model_id = get_env("OPENROUTER_JUDGE_MODEL")
tracer = trace.get_tracer(__name__)


def evaluate_tool_calls(expect: list, actual: list) -> dict:
    def signature(call):
        return (call["name"], json.dumps(call["arguments"], sort_keys=True))

    required = Counter(map(signature, expect))
    executed = Counter(map(signature, actual))

    missing = required - executed
    extra = executed - required

    return {
        "passed": not missing and (bool(expect) or not actual),
        "missing_calls": sum(missing.values()),
        "extra_calls": sum(extra.values()),
    }


def evaluate_numerical_answer(expect: list, actual: list, delta=1e-3) -> dict:
    used = set()
    failures = []
    checked = 0

    for criterion in expect:
        if criterion["type"] != "numeric":
            continue

        checked += 1
        metric = criterion["metric"]
        target = criterion["value"]

        # Infer rounding tolerance from expected precision.
        exponent = Decimal(str(target)).as_tuple().exponent
        tolerance = max(delta, 0.5 * 10**exponent) if isinstance(target, float) else 0

        for i, call in enumerate(actual):
            value = call.get("result", {}).get(metric)

            if (i, metric) in used or type(value) not in (int, float):
                continue

            if math.isclose(value, target, rel_tol=0, abs_tol=tolerance):
                used.add((i, metric))
                break
        else:
            failures.append({"metric": metric, "expected": target})

    return {
        "passed": not failures,
        "checked": checked,
        "failures": failures,
    }


def evaluate_text_criterion(question: str, answer: str, criterion: dict) -> dict:
    response = client.chat.completions.create(
        model=judge_model_id,
        temperature=0,
        messages=[
            {
                "role": "system",
                "content": """
                You are an impartial evaluation judge.
                Determine whether the agent's answer satisfies
                the provided criterion.

                Accept semantically equivalent wording.
                Reject missing or contradictory information.
                Do not infer facts absent from the answer.

                Return only JSON:
                {"passed": true/false, "reason": "..."}
                """,
            },
            {
                "role": "user",
                "content": json.dumps(
                    {"question": question, "answer": answer, "criterion": criterion}
                ),
            },
        ],
    )

    return json.loads(response.choices[0].message.content)


# def evaluate_case(case: dict) -> dict:
#     question = case["question"]
#     output = {}
#     try:
#         with tracer.start_as_current_span("evaluate_case") as span:
#             result = run_agent(user_question=question)
#             print("================")
#             print(result)
#             print("================")
#             executed = result["tool_calls"]
#             expected = case["required_tool_calls"]
#
#             tool_result = evaluate_tool_calls(expected, executed)
#
#             # evaluate numerical answer
#             numeric_result = evaluate_numerical_answer(
#                 case["expected_answer"]["criteria"],
#                 result["tool_calls"],
#             )
#
#             # semantic evaluation
#             evaluate_text_criterion(
#                 question=case["question"],
#                 answer=result["answer"],
#                 criterion=case["expected_answer"]["criteria"],
#             )
#
#             return {"tool_result": tool_result, "numeric_result": numeric_result}
#
#     except Exception as ex:
#         print(ex)
#         return {
#             "case_id": case["id"],
#             "status": "error",
#             "passed": False,
#             "error_type": type(ex).__name__,
#             "error_message": str(ex),
#         }
#
#     return output


def evaluate_case(case: dict) -> dict:
    try:
        with tracer.start_as_current_span("evaluate_case") as span:
            span.set_attribute("case.id", case["id"])

            result = run_agent(user_question=case["question"])
            criteria = case["expected_answer"]["criteria"]

            tool_result = evaluate_tool_calls(
                case["required_tool_calls"],
                result["tool_calls"],
            )

            numeric_result = evaluate_numerical_answer(
                criteria,
                result["tool_calls"],
            )

            text_results = []

            for criterion in criteria:
                if criterion["type"] not in ("categorical", "semantic"):
                    continue

                judgment = evaluate_text_criterion(
                    question=case["question"],
                    answer=result["answer"],
                    criterion=criterion,
                )

                if type(judgment.get("passed")) is not bool:
                    raise ValueError("Invalid LLM judge response")

                text_results.append(
                    {
                        "metric": criterion["metric"],
                        **judgment,
                    }
                )

            passed = (
                tool_result["passed"]
                and numeric_result["passed"]
                and all(r["passed"] for r in text_results)
            )

            span.set_attribute("evaluation.passed", passed)

            return {
                "case_id": case["id"],
                "status": "completed",
                "passed": passed,
                "tool_result": tool_result,
                "numeric_result": numeric_result,
                "text_results": text_results,
            }

    except Exception as ex:
        return {
            "case_id": case["id"],
            "status": "error",
            "passed": False,
            "error_type": type(ex).__name__,
            "error_message": str(ex),
        }


def run_evaluation(cases: list[dict]) -> list[dict]:
    # Evaluate all cases
    # Return aggregated results
    results = []
    for case in cases:
        result = evaluate_case(case)
        results.append(result)
    return results


if __name__ == "__main__":
    with open("./src/taxi_agent/evaluation/cases.json", "r") as pf:
        cases = json.load(pf)
        print(run_evaluation(cases=cases))
