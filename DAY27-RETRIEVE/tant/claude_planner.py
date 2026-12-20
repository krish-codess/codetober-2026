"""Claude as the planner: it reads the question and the candidate tables' schemas and returns a QueryPlan.

Claude is treated as an unreliable component inside a reliable system:
  * structured output only (the QueryPlan schema); free text is never parsed
  * every plan is validated against the catalog; a rejected plan goes back once with the reason
  * calls per question, tokens per call, and wall-clock time are capped
  * it never sees the answer and never writes SQL or digits that reach the user
Any API failure raises PlannerUnavailable, and the caller falls back to the rule planner and says so.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import anthropic
from pydantic import BaseModel, Field

from tant import catalog
from tant.config import Settings, log
from tant.plan import PlanError, QueryPlan, validate
from tant.retrieve import Candidate

logger = logging.getLogger("tant.claude")

SYSTEM = """You plan queries over spreadsheet tables. You never compute answers yourself.

Given a question and up to three candidate tables (schema, example values, and cell values already matched to
the question), return a QueryPlan that a query engine will execute:
- Use only table_ids and exact column names from the candidates.
- Filter values must be exact cell values: prefer the matched values given, or the examples.
- "value" returns the cell itself (a lookup). Use count/sum/avg/min/max/median to aggregate matching rows.
- For "which/who ... most/highest" questions group by the label column, order desc, limit 1, answer_is "group".
- For comparisons ("how much more", "difference", "change from X to Y") use two parts and combine "difference"
  (part 1 minus part 2; for a change from an earlier to a later period, part 1 is the later one).
- Rows flagged is_total, is_period_total or is_duplicate are excluded from aggregates automatically; set
  include_totals only when the question asks about a total row itself.
- If a table has a "unit" or "section" column with several values, filter on it before aggregating.
- Use more than one table only when the question needs a column from each; join them on a shared key column.
- If the tables cannot answer the question, set answerable to false and say why in reason."""


class PlannerOutput(BaseModel):
    answerable: bool
    reason: str = Field(description="why the plan answers the question, or why it cannot be answered")
    plan: QueryPlan | None = None


class PlannerUnavailable(Exception):
    """Claude could not be reached or refused; the message is shown to the user as a degradation."""


class PlannerDeclined(Exception):
    """Claude looked at the tables and said they cannot answer the question."""


def _context(question: str, cands: list[Candidate]) -> str:
    tables = []
    for c in cands:
        d = catalog.describe(c.table)
        d["matched_values"] = [
            {"column": lk.column, "value": lk.value, "match": lk.kind} for lk in c.links if lk.kind != "number"
        ][:20]
        tables.append(d)
    return json.dumps({"question": question, "candidate_tables": tables}, default=str)


def plan(settings: Settings, question: str, cands: list[Candidate], client: Any = None) -> tuple[QueryPlan, int]:
    """Returns the validated plan and how many API calls it took."""
    client = client or anthropic.Anthropic(timeout=settings.claude_timeout_s, max_retries=2)
    tables = {c.table.id: c.table for c in cands}
    messages: list[dict[str, Any]] = [{"role": "user", "content": _context(question, cands)}]
    last_error = ""
    for call in range(1, settings.claude_max_calls_per_question + 1):
        try:
            resp = client.messages.parse(
                model=settings.claude_model,
                max_tokens=4000,
                system=SYSTEM,
                messages=messages,
                output_format=PlannerOutput,
            )
        except (anthropic.APIConnectionError, anthropic.APITimeoutError, anthropic.RateLimitError) as exc:
            raise PlannerUnavailable(f"Claude unreachable ({type(exc).__name__})") from exc
        except anthropic.APIStatusError as exc:
            raise PlannerUnavailable(f"Claude returned HTTP {exc.status_code}") from exc
        except anthropic.AnthropicError as exc:  # missing credentials, malformed structured output
            raise PlannerUnavailable(f"Claude call failed ({type(exc).__name__})") from exc
        usage = getattr(resp, "usage", None)
        log(logger, "claude plan", call=call, stop=resp.stop_reason, model=settings.claude_model,
            input_tokens=getattr(usage, "input_tokens", None), output_tokens=getattr(usage, "output_tokens", None))  # fmt: skip
        if resp.stop_reason == "refusal":
            raise PlannerUnavailable("Claude declined to plan this question")
        if resp.stop_reason == "max_tokens" or resp.parsed_output is None:
            last_error = "the plan was cut off"
            break
        out: PlannerOutput = resp.parsed_output
        if not out.answerable or out.plan is None:
            raise PlannerDeclined(out.reason or "the candidate tables cannot answer this question")
        try:
            validate(out.plan, tables)
            return out.plan, call
        except PlanError as exc:
            last_error = str(exc)
            messages.append({"role": "assistant", "content": resp.content})
            messages.append({"role": "user", "content": f"That plan was rejected: {exc}. Return a corrected plan."})
    raise PlannerUnavailable(
        f"no valid plan from Claude after {settings.claude_max_calls_per_question} calls: {last_error}"
    )
