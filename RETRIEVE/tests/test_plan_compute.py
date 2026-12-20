"""Plans compiled to SQL and executed in DuckDB against real Parquet: the arithmetic is the engine's."""

import pytest

from tant import compute
from tant.plan import ColRef, Filter, Join, Measure, Part, PlanError, QueryPlan, compile_plan


def run(plan, corpus, parquet_dir):
    tables = {t.id: t for t in corpus.values()}
    compiled = compile_plan(plan, tables)
    return compiled, compute.run(compiled, parquet_dir)


def F(table, column, value, op="="):
    return Filter(table=table, column=column, op=op, value=value)


def test_sum_excludes_exact_duplicates_and_matches_labels_case_insensitively(corpus, parquet_dir):
    plan = QueryPlan(
        tables=[2],
        filters=[F(2, "region", "emea"), F(2, "fiscal_year", "2023")],
        parts=[Part(measure=Measure(agg="sum", table=2, column="segment_revenue_usd_thousands"))],
    )
    compiled, res = run(plan, corpus, parquet_dir)
    assert res.rows[0]["answer"] == 200  # 100 + 70 + 30; the duplicated ALP row is not counted twice
    assert "rows flagged as exact duplicates" in compiled.excluded
    assert compiled.units == ("USD", 1000.0)
    assert len(res.evidence[2]) == 3
    assert "?" in compiled.sql and "emea" not in compiled.sql  # values are bound, never inlined


def test_join_filters_one_table_and_sums_the_other(corpus, parquet_dir):
    plan = QueryPlan(
        tables=[2, 1],
        joins=[Join(left=ColRef(table=2, column="ticker"), right=ColRef(table=1, column="Ticker"))],
        filters=[F(1, "HQ country", "Germany"), F(2, "fiscal_year", "2023")],
        parts=[Part(measure=Measure(agg="sum", table=2, column="segment_revenue_usd_thousands"))],
    )
    _, res = run(plan, corpus, parquet_dir)
    assert res.rows[0]["answer"] == 100 + 50 + 30 + 5
    assert set(res.evidence) == {1, 2}  # rows from both tables are shown


def test_quarter_sum_leaves_out_the_full_year_row_and_total_line_items(corpus, parquet_dir):
    plan = QueryPlan(
        tables=[3],
        filters=[F(3, "Line item", "Revenue"), F(3, "year", "2023")],
        parts=[Part(measure=Measure(agg="sum", table=3, column="value"))],
    )
    compiled, res = run(plan, corpus, parquet_dir)
    assert res.rows[0]["answer"] == 100
    assert any("full-year" in e for e in compiled.excluded)


def test_lookup_of_a_quarter_and_a_missing_cell(corpus, parquet_dir):
    plan = QueryPlan(
        tables=[3],
        filters=[F(3, "Line item", "Research and development"), F(3, "year", "2023"), F(3, "period", "Q4")],
        parts=[Part(measure=Measure(agg="value", table=3, column="value"))],
    )
    _, res = run(plan, corpus, parquet_dir)
    assert res.rows == []  # "—" was published: no value, and the answer says so rather than inventing 0


def test_difference_of_two_parts_is_one_statement(corpus, parquet_dir):
    plan = QueryPlan(
        tables=[3],
        filters=[F(3, "Line item", "Revenue")],
        parts=[
            Part(filters=[F(3, "year", "2024")], measure=Measure(agg="sum", table=3, column="value")),
            Part(filters=[F(3, "year", "2023")], measure=Measure(agg="sum", table=3, column="value")),
        ],
        combine="difference",
    )
    compiled, res = run(plan, corpus, parquet_dir)
    assert res.rows[0]["answer"] == 20
    assert compiled.sql.count("SELECT") == 3


def test_argmax_group_answer_and_its_evidence_is_the_winning_group(corpus, parquet_dir):
    plan = QueryPlan(
        tables=[1],
        filters=[F(1, "Sector", "Software")],
        parts=[Part(measure=Measure(agg="count"))],
        group_by=[ColRef(table=1, column="HQ country")],
        order="desc",
        limit=1,
        answer_is="group",
    )
    _, res = run(plan, corpus, parquet_dir)
    assert res.rows[0]["group_0"] == "Germany" and res.rows[0]["answer"] == 2
    assert len(res.evidence[1]) == 2


def test_average_ignores_missing_values(corpus, parquet_dir):
    plan = QueryPlan(
        tables=[1],
        filters=[F(1, "HQ country", "Germany")],
        parts=[Part(measure=Measure(agg="avg", table=1, column="Employees"))],
    )
    _, res = run(plan, corpus, parquet_dir)
    assert res.rows[0]["answer"] == 800  # (1200 + 400) / 2; "n/a" is not zero


@pytest.mark.parametrize(
    ("plan", "message"),
    [
        (QueryPlan(tables=[9], parts=[Part(measure=Measure(agg="count"))]), "not among the candidate tables"),
        (
            QueryPlan(tables=[1], parts=[Part(measure=Measure(agg="sum", table=1, column="Sector"))]),
            "needs a numeric column",
        ),
        (QueryPlan(tables=[1], parts=[Part(measure=Measure(agg="sum", table=1, column="Nope"))]), "has no column"),
        (
            QueryPlan(tables=[1], filters=[F(1, "Employees", "lots")], parts=[Part(measure=Measure(agg="count"))]),
            "not a number",
        ),
        (QueryPlan(tables=[1, 2], parts=[Part(measure=Measure(agg="count"))]), "need 1 join"),
        (
            QueryPlan(tables=[1], parts=[Part(measure=Measure(agg="count")), Part(measure=Measure(agg="count"))]),
            "combine",
        ),
    ],
)
def test_invalid_plans_are_rejected_with_a_reason(plan, message, corpus):
    with pytest.raises(PlanError, match=message):
        compile_plan(plan, {t.id: t for t in corpus.values()})


def test_injection_in_a_filter_value_is_just_a_value(corpus, parquet_dir):
    plan = QueryPlan(
        tables=[1], filters=[F(1, "Company", "x'); DROP TABLE t; --")], parts=[Part(measure=Measure(agg="count"))]
    )
    _, res = run(plan, corpus, parquet_dir)
    assert res.rows[0]["answer"] == 0


def test_sandbox_blocks_files_outside_the_parquet_directory(tmp_path):
    con = compute.connect(tmp_path, "128MB")
    with pytest.raises(Exception, match="Permission"):
        con.execute("SELECT * FROM read_csv('C:/Windows/win.ini')").fetchall()


def test_render_shows_parameters_inline_for_people(corpus):
    sql = compute.render(
        "SELECT * FROM read_parquet(?) WHERE a = ? AND b > ?", ["/p.parquet", "O'Neil", 2.5], {"/p.parquet": "table 1"}
    )
    assert sql == "SELECT * FROM read_parquet(table 1) WHERE a = 'O''Neil' AND b > 2.5"
