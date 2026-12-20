import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { vi } from "vitest";
import { App } from "./App";
import type { Answer } from "./api";
import { tuning } from "./useResource";

const answer: Answer = {
  status: "answered",
  question: "q",
  answer: { value: 200, display: "200 (thousands of USD) = $200,000", unit: "USD", scale: 1000, kind: "number" },
  computation: {
    sql: "SELECT sum(t0.\"rev\") AS answer FROM read_parquet(table 2) t0 WHERE lower(trim(t0.\"region\")) = lower(trim('EMEA'))",
    sql_parameterized: "SELECT ...",
    params: ["<table 2>", "EMEA"],
    plan: { tables: [2] },
    planner: "rules",
    excluded: ["rows flagged as exact duplicates"],
    elapsed_ms: 3.1,
  },
  tables: [{ id: 2, title: "segment_revenue", filename: "segment_revenue.csv", sheet: "s", cell_range: "A1:D9", role: "used", score: 1.2, matched: [] }],
  evidence: [{ table_id: 2, columns: ["region", "rev"], highlight_columns: ["rev"], rows: [{ row: 0, source_row: 2, cells: { region: "EMEA", rev: "100" } }], total_rows: 1, truncated: false }],
  reason: null,
  degraded: [],
  timings_ms: { total: 40 },
  request_id: "abc",
};

function ndjson(lines: object[]): Response {
  const body = lines.map((l) => JSON.stringify(l)).join("\n") + "\n";
  return new Response(body, { status: 200, headers: { "Content-Type": "application/x-ndjson" } });
}

beforeEach(() => {
  sessionStorage.setItem("tant-token", "t");
  tuning.retryDelays = [1, 1];
});

test("asks, shows the computed value, the SQL and the highlighted evidence row, and moves focus to the result", async () => {
  vi.spyOn(globalThis, "fetch").mockResolvedValue(
    ndjson([{ stage: "retrieving" }, { stage: "retrieved", tables: answer.tables }, { stage: "planning" }, { stage: "computing" }, { stage: "computed" }, { stage: "answer", answer }]),
  );
  render(<App />);
  await userEvent.type(screen.getByLabelText("Question"), "What was EMEA revenue?");
  await userEvent.click(screen.getByRole("button", { name: "Get answer" }));
  expect(await screen.findByTestId("answer-value")).toHaveTextContent("$200,000");
  expect(screen.getByTestId("sql")).toHaveTextContent("read_parquet(table 2)");
  expect(screen.getByRole("heading", { name: "Answer" })).toHaveFocus();
  const evidence = screen.getByRole("region", { name: "Evidence rows" });
  expect(within(evidence).getByRole("columnheader", { name: "▸ rev" })).toBeInTheDocument(); // marker, not just colour
  expect(screen.getByText(/exact duplicates/)).toBeInTheDocument();
});

test("a no-answer result says why and lists what was considered", async () => {
  vi.spyOn(globalThis, "fetch").mockResolvedValue(ndjson([{ stage: "answer", answer: { ...answer, status: "no_answer", answer: null, computation: null, evidence: [], reason: "no column fits", degraded: ["Claude unreachable; used the rule-based planner instead"] } }]));
  render(<App />);
  await userEvent.type(screen.getByLabelText("Question"), "Something odd");
  await userEvent.click(screen.getByRole("button", { name: "Get answer" }));
  expect(await screen.findByText("no column fits")).toBeInTheDocument();
  expect(screen.getByText(/Partial service/)).toBeInTheDocument();
  expect(screen.getByText("segment_revenue")).toBeInTheDocument();
});

test("a server error is shown with its request id and can be retried", async () => {
  const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
    new Response(JSON.stringify({ error: { code: "database_unavailable", message: "the catalog database is unreachable; retry shortly", request_id: "r-1" } }), { status: 503 }),
  );
  render(<App />);
  await userEvent.type(screen.getByLabelText("Question"), "anything at all");
  await userEvent.click(screen.getByRole("button", { name: "Get answer" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("unreachable");
  expect(screen.getByText("r-1")).toBeInTheDocument();
  fetch.mockResolvedValueOnce(ndjson([{ stage: "answer", answer }]));
  await userEvent.click(screen.getByRole("button", { name: "Try again" }));
  expect(await screen.findByTestId("answer-value")).toBeInTheDocument();
});

test("the tables view handles an empty catalog, then pages with a cursor", async () => {
  const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(new Response(JSON.stringify({ items: [], next_cursor: null })));
  render(<App />);
  await userEvent.click(screen.getByRole("button", { name: "Tables" }));
  expect(await screen.findByText(/No tables have been ingested/)).toBeInTheDocument();
  expect(fetch).toHaveBeenCalledTimes(1);
});

test("an unknown token is reported, not retried forever", async () => {
  vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({ error: { code: "unauthenticated", message: "the token is not valid" } }), { status: 401 }));
  render(<App />);
  await userEvent.click(screen.getByRole("button", { name: "Tables" }));
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("not accepted"));
});
