"""Question -> stage-2 linking -> rule plan -> DuckDB, without a database: the deterministic path end to end."""

import pytest

from tant import compute, retrieve, rules
from tant.plan import compile_plan


def answer(question, corpus, parquet_dir, only=None):
    tables = [corpus[k] for k in (only or corpus)]
    q = rules.normalize_question(question)
    cands = retrieve.stage2(q, [retrieve.Candidate(t, 0.01) for t in tables], parquet_dir, "256MB")
    plan = rules.plan(q, cands)
    res = compute.run(compile_plan(plan, {t.id: t for t in tables}), parquet_dir)
    return plan, res.rows


@pytest.mark.parametrize(
    ("question", "only", "expected"),
    [
        ("What was Alpha Labs revenue in the third quarter of 2023?", ["statement"], 30),
        ("What was total research and development in 2024?", ["statement"], 8),
        ("What was the highest quarterly revenue in 2024?", ["statement"], 45),
        ("How much did revenue change from 2023 to 2024?", ["statement"], 20),
        ("How many Software companies are headquartered in Germany?", ["companies"], 2),
        ("What is the average number of employees of Software companies?", ["companies"], 800),
        ("What was the total EMEA segment revenue in 2023?", ["segments"], 200),
    ],
)
def test_rule_planner_answers(question, only, expected, corpus, parquet_dir):
    _, rows = answer(question, corpus, parquet_dir, only)
    assert rows and rows[0]["answer"] == expected


def test_which_question_answers_with_the_group(corpus, parquet_dir):
    plan, rows = answer("Which region brought ALP the most segment revenue in 2023?", corpus, parquet_dir, ["segments"])
    assert plan.answer_is == "group" and rows[0]["group_0"] == "EMEA"


def test_join_across_two_tables(corpus, parquet_dir):
    plan, rows = answer(
        "What was the combined segment revenue in 2023 of companies headquartered in Germany?",
        corpus,
        parquet_dir,
        ["segments", "companies"],
    )
    assert len(plan.tables) == 2 and rows[0]["answer"] == 185


def test_no_plan_when_nothing_picks_out_a_row(corpus, parquet_dir):
    with pytest.raises(rules.NoPlan):
        answer("What is the weather like?", corpus, parquet_dir, ["companies"])


def test_normalize_question_maps_ordinal_quarters():
    assert rules.normalize_question("the  fourth quarter of 2023") == "the Q4 of 2023"
