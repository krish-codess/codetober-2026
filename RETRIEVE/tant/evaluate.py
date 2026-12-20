"""The evaluation harness: the same questions through the table pipeline and through text-only RAG.

Question sets (each answer comes from outside the pipeline under test):
  synthetic  generated with the corpus; gold computed from the generator's ground truth
  real       eval/real_questions.jsonl; gold read from named cells of the Census/OMB files
  wtq        a seeded sample of WikiTableQuestions' unseen-table test split; gold from the benchmark

Reported per set:
  table retrieval  P@1 and recall@3 of the gold table, after stage 1 alone and after stage 2
  table pipeline   answer accuracy (numeric to 1e-6 relative, text normalised), answered rate, latency
  text-only RAG    the same embeddings over rows flattened to prose, top-5 chunks:
                     gold-table hit rate, and an upper bound on what any reader could get right from that
                     context (the gold answer is written in it, or every row the answer needs is in it);
                     with Claude configured, also a real reader's accuracy
Accuracies carry 95% bootstrap intervals (1000 resamples, fixed seed).
"""

from __future__ import annotations

import json
import logging
import random
import re
import statistics
import time
from pathlib import Path
from typing import Any

import psycopg

from tant import answer, embed, retrieve, rules
from tant.config import Settings, log

logger = logging.getLogger("tant.evaluate")
REPO = Path(__file__).resolve().parent.parent
BOOTSTRAP = 1000


def load(
    settings: Settings, name: str, wtq_root: Path | None = None, n: int = 200, seed: int = 11
) -> list[dict[str, Any]]:
    if name == "synthetic":
        path = settings.data_dir / "generated" / "questions.jsonl"
    elif name == "real":
        path = REPO / "eval" / "real_questions.jsonl"
    elif name == "wtq":
        assert wtq_root is not None
        rows = []
        with (wtq_root / "data" / "pristine-unseen-tables.tsv").open(encoding="utf-8") as fh:
            next(fh)
            for line in fh:
                qid, utterance, context, target = line.rstrip("\n").split("\t")
                rows.append({"id": qid, "kind": "wtq", "question": utterance, "answer": target.split("|"),
                             "numeric": bool(re.fullmatch(r"-?[\d,]+(\.\d+)?", target)), "files": [context]})  # fmt: skip
        return random.Random(seed).sample(rows, min(n, len(rows)))
    else:
        raise ValueError(f"unknown question set {name!r}")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def gold_tables(conn: psycopg.Connection[Any], q: dict[str, Any], dataset: str) -> set[int]:
    if "files" in q:
        rows = conn.execute(
            """SELECT t.id FROM extracted_table t JOIN source_file f ON f.id = t.source_file_id
               WHERE t.is_current AND f.dataset = %s AND f.filename = ANY(%s)""",
            (dataset, q["files"]),
        ).fetchall()
    else:
        # Synthetic questions name their tables by title or file stem; a statement's two files (FY2021-22 and
        # FY2023-24) both count, since the question names the company, not the file.
        rows = conn.execute(
            """SELECT t.id FROM extracted_table t JOIN source_file f ON f.id = t.source_file_id
               WHERE t.is_current AND t.dataset = %s
                 AND EXISTS (SELECT 1 FROM unnest(%s::text[]) g
                             WHERE t.title ILIKE '%%' || g || '%%' OR f.filename ILIKE g || '.%%')""",
            (dataset, q["tables"]),
        ).fetchall()
    return {r["id"] for r in rows}


def _num(x: Any) -> float | None:
    if isinstance(x, bool):
        return None
    if isinstance(x, int | float):
        return float(x)
    if isinstance(x, str):
        m = re.fullmatch(r"\s*\$?(-?[\d,]*\.?\d+)\s*%?\s*", x)
        if m:
            try:
                return float(m.group(1).replace(",", ""))
            except ValueError:
                return None
    return None


def _norm(x: Any) -> str:
    return re.sub(r"[^a-z0-9.]+", " ", str(x).lower()).strip()


def correct(pred: Any, gold: Any) -> bool:
    """Numbers to 1e-6 relative; text after normalisation; lists as sets."""
    if pred is None or gold is None:
        return pred is None and gold is None
    golds = gold if isinstance(gold, list) else [gold]
    preds = pred if isinstance(pred, list) else [pred]
    if len(golds) != len(preds):
        return False
    remaining = list(golds)
    for p in preds:
        for g in remaining:
            gp, pp = _num(g), _num(p)
            if gp is not None and pp is not None:
                if abs(gp - pp) <= max(1e-6 * abs(gp), 1e-6):
                    remaining.remove(g)
                    break
            elif _norm(g) == _norm(p):
                remaining.remove(g)
                break
        else:
            return False
    return True


def _forms(gold: Any) -> list[str]:
    """How a gold answer could be written in prose: 1234567, 1,234,567, 1234567.0."""
    out = []
    for g in gold if isinstance(gold, list) else [gold]:
        v = _num(g)
        if v is not None and v.is_integer():
            out += [str(int(v)), f"{int(v):,}"]
        elif v is not None:
            out += [f"{v}", f"{v:,}"]
        else:
            out.append(str(g))
    return [f for f in out if f]


def ci(values: list[bool], seed: int = 3) -> tuple[float, float, float]:
    if not values:
        return (0.0, 0.0, 0.0)
    rng = random.Random(seed)
    n = len(values)
    means = sorted(sum(rng.choice(values) for _ in range(n)) / n for _ in range(BOOTSTRAP))
    return (sum(values) / n, means[int(0.025 * BOOTSTRAP)], means[int(0.975 * BOOTSTRAP) - 1])


def _rank(ids: list[int], gold: set[int]) -> int | None:
    return next((i for i, t in enumerate(ids) if t in gold), None)


def run(settings: Settings, conn: psycopg.Connection[Any], qs: list[dict[str, Any]], dataset: str, planner: str,
        reader: Any = None) -> dict[str, Any]:  # fmt: skip
    rows: list[dict[str, Any]] = []
    for q in qs:
        gold = gold_tables(conn, q, dataset)
        nq = rules.normalize_question(q["question"])
        qvec = embed.literal(embed.query(nq, settings.embed_model, settings.model_dir))
        s1 = [tid for tid, _ in retrieve.stage1(conn, nq, qvec, k=8, dataset=dataset)]
        t0 = time.perf_counter()
        ans = answer.ask(settings, conn, q["question"], principal="admin", dataset=dataset, planner=planner)
        latency = (time.perf_counter() - t0) * 1000
        s2 = [t.id for t in ans.tables]
        pred = ans.answer.value if ans.answer else None
        ok = ans.status == "answered" and correct(pred, q["answer"])

        chunks = retrieve.search_chunks(conn, qvec, k=5, dataset=dataset)
        context = "\n".join(c["content"] for c in chunks)
        in_context = any(re.search(rf"(?<![\d.,]){re.escape(f)}(?![\d]|[.,]\d)", context) for f in _forms(q["answer"]))
        needed = {(e.table_id, r.row) for e in ans.evidence for r in e.rows} if ok else set()
        covered = {(c["table_id"], r) for c in chunks for r in range(c["first_row"], c["last_row"] + 1)}
        rows_in_context = bool(needed) and needed <= covered and not any(e.truncated for e in ans.evidence)
        row: dict[str, Any] = {
            "id": q["id"], "kind": q["kind"], "question": q["question"], "gold": q["answer"], "pred": pred,
            "status": ans.status, "correct": ok, "planner": ans.computation.planner if ans.computation else None,
            "reason": ans.reason, "degraded": ans.degraded, "gold_tables": sorted(gold),
            "stage1_rank": _rank(s1, gold), "stage2_rank": _rank(s2, gold), "latency_ms": round(latency, 1),
            "sql": ans.computation.sql if ans.computation else None, "numeric": q.get("numeric", True),
            "text_table_hit": any(c["table_id"] in gold for c in chunks),
            "text_upper_bound": in_context or rows_in_context, "text_answer_in_context": in_context,
        }  # fmt: skip
        if reader is not None:
            row["text_reader_pred"] = reader(q["question"], context)
            row["text_reader_correct"] = correct(row["text_reader_pred"], q["answer"])
        rows.append(row)
        log(
            logger,
            "eval question",
            id=q["id"],
            correct=ok,
            status=ans.status,
            s1=row["stage1_rank"],
            s2=row["stage2_rank"],
        )
    return summarize(rows) | {"questions": rows}


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    def rate(key: str, subset: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        vals = [bool(r[key]) for r in (subset if subset is not None else rows)]
        m, lo, hi = ci(vals)
        return {"value": round(m, 4), "ci95": [round(lo, 4), round(hi, 4)], "n": len(vals)}

    for r in rows:
        r["s1_at1"] = r["stage1_rank"] == 0
        r["s1_at3"] = r["stage1_rank"] is not None and r["stage1_rank"] < 3
        r["s2_at1"] = r["stage2_rank"] == 0
        r["s2_at3"] = r["stage2_rank"] is not None and r["stage2_rank"] < 3
        r["answered"] = r["status"] == "answered"
    numeric = [r for r in rows if r["numeric"]]
    lat = [r["latency_ms"] for r in rows]
    out: dict[str, Any] = {
        "n": len(rows),
        "table_retrieval": {
            "stage1_p_at_1": rate("s1_at1"),
            "stage1_recall_at_3": rate("s1_at3"),
            "two_stage_p_at_1": rate("s2_at1"),
            "two_stage_recall_at_3": rate("s2_at3"),
        },  # fmt: skip
        "table_pipeline": {
            "accuracy": rate("correct"),
            "numeric_accuracy": rate("correct", numeric),
            "answered": rate("answered"),
            "latency_ms": {"p50": _pct(lat, 50), "p95": _pct(lat, 95)},
        },  # fmt: skip
        "text_rag": {
            "gold_table_in_top5_chunks": rate("text_table_hit"),
            "numeric_upper_bound": rate("text_upper_bound", numeric),
            "numeric_answer_written_in_context": rate("text_answer_in_context", numeric),
        },  # fmt: skip
        "by_kind": {},
    }
    if rows and "text_reader_correct" in rows[0]:
        out["text_rag"]["numeric_reader_accuracy"] = rate("text_reader_correct", numeric)
    for kind in sorted({r["kind"] for r in rows}):
        sub = [r for r in rows if r["kind"] == kind]
        out["by_kind"][kind] = {"n": len(sub), "table_accuracy": round(statistics.fmean(r["correct"] for r in sub), 4),
                                "text_upper_bound": round(statistics.fmean(r["text_upper_bound"] for r in sub), 4)}  # fmt: skip
    return out


def _pct(values: list[float], p: int) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    return round(s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))], 1)


def claude_reader(settings: Settings) -> Any:
    """Text-only RAG with a real reader: Claude answers from the retrieved prose and nothing else."""
    import anthropic
    from pydantic import BaseModel

    class ReaderOut(BaseModel):
        answer: str

    client = anthropic.Anthropic(timeout=settings.claude_timeout_s, max_retries=2)

    def read(question: str, context: str) -> str | None:
        try:
            resp = client.messages.parse(
                model=settings.claude_model, max_tokens=2000, output_format=ReaderOut,
                system="Answer the question using only the context. Reply with just the value (a number with no units "
                       "or commas, or a short name). If the context does not contain enough to answer, reply UNKNOWN.",
                messages=[{"role": "user", "content": f"Context:\n{context}\n\nQuestion: {question}"}],
            )  # fmt: skip
        except anthropic.AnthropicError:
            return None
        out = resp.parsed_output
        return None if out is None or out.answer.strip().upper() == "UNKNOWN" else out.answer.strip()

    return read


def gate(results: dict[str, dict[str, Any]], path: Path) -> list[str]:
    """Fails (returns problems) when a metric falls more than the allowed drop below its committed floor."""
    spec = json.loads(path.read_text(encoding="utf-8"))
    problems = []
    for key, floors in spec.items():
        res = results.get(key)
        if res is None:
            continue
        for metric, floor in floors.items():
            section, name = metric.split(".")
            got = res[section][name]["value"]
            if got < floor:
                problems.append(f"{key} {metric} = {got:.3f}, below the floor {floor:.3f}")
    return problems
