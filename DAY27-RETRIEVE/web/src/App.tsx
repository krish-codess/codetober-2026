import { FormEvent, useEffect, useRef, useState } from "react";
import { Answer, ApiError, ask, Evidence, getToken, Page, RowsPage, setToken, Stage, TableDetail, TableRef, TableSummary } from "./api";
import { useResource } from "./useResource";

const EXAMPLES = [
  "What was total employment across all industries in Northland in 2023?",
  "What was the combined segment revenue in 2023 of companies headquartered in Germany?",
  "Which region had the highest manufacturing employment in 2024?",
  "What was the population estimate of Texas in 2024?",
];

const STAGES: { key: Stage; label: string }[] = [
  { key: "retrieving", label: "Find tables and rows" },
  { key: "planning", label: "Choose columns, filters, computation" },
  { key: "computing", label: "Run the query in DuckDB" },
];

export function App() {
  const [view, setView] = useState<"ask" | "tables">("ask");
  const [token, setTok] = useState(getToken());
  const [openTable, setOpenTable] = useState<{ id: number; around?: number } | null>(null);

  const showTable = (id: number, around?: number) => {
    setOpenTable({ id, around });
    setView("tables");
  };

  return (
    <div className="app">
      <header className="top">
        <h1>Tables are not text</h1>
        <p className="tagline">Answers computed by a query engine over the source tables, with the rows and SQL to prove it.</p>
        <TokenField token={token} onChange={(t) => (setToken(t), setTok(t))} />
        <nav aria-label="Views" className="tabs">
          <button aria-pressed={view === "ask"} onClick={() => setView("ask")}>Ask</button>
          <button aria-pressed={view === "tables"} onClick={() => setView("tables")}>Tables</button>
        </nav>
      </header>
      <main>
        {!token ? (
          <p className="notice" role="status">Enter an access token above to start.</p>
        ) : view === "ask" ? (
          <AskView key={token} onShowTable={showTable} />
        ) : (
          <TablesView key={token} open={openTable} onOpen={(id) => setOpenTable(id === null ? null : { id })} />
        )}
      </main>
    </div>
  );
}

function TokenField({ token, onChange }: { token: string; onChange: (t: string) => void }) {
  const [draft, setDraft] = useState(token);
  return (
    <form className="token" onSubmit={(e) => (e.preventDefault(), onChange(draft.trim()))}>
      <label htmlFor="token">Access token</label>
      <input id="token" type="password" autoComplete="off" value={draft} onChange={(e) => setDraft(e.target.value)} />
      <button type="submit">{token ? "Change" : "Use"}</button>
    </form>
  );
}

type AskState =
  | { status: "idle" }
  | { status: "running"; question: string; reached: Stage[]; tables: TableRef[] }
  | { status: "done"; answer: Answer }
  | { status: "error"; message: string; requestId?: string; unauthorized: boolean };

function AskView({ onShowTable }: { onShowTable: (id: number, around?: number) => void }) {
  const [question, setQuestion] = useState("");
  const [planner, setPlanner] = useState("auto");
  const [state, setState] = useState<AskState>({ status: "idle" });
  const resultHeading = useRef<HTMLHeadingElement>(null);
  const abort = useRef<AbortController | null>(null);

  useEffect(() => () => abort.current?.abort(), []);
  useEffect(() => {
    if (state.status === "done" || state.status === "error") resultHeading.current?.focus();
  }, [state.status]);

  async function submit(e?: FormEvent, text = question) {
    e?.preventDefault();
    const q = text.trim();
    if (q.length < 3 || state.status === "running") return;
    abort.current?.abort();
    abort.current = new AbortController();
    setState({ status: "running", question: q, reached: [], tables: [] });
    try {
      const answer = await ask(q, planner, (ev) => setState((s) => (s.status === "running" ? { ...s, reached: [...s.reached, ev.stage], tables: ev.tables ?? s.tables } : s)), abort.current.signal);
      setState({ status: "done", answer });
    } catch (err) {
      if ((err as Error).name === "AbortError") return;
      const error = err instanceof ApiError ? err : new ApiError(0, "unknown", "Something unexpected went wrong.");
      setState({ status: "error", message: error.message, requestId: error.requestId, unauthorized: error.status === 401 });
    }
  }

  return (
    <section aria-labelledby="ask-heading">
      <h2 id="ask-heading" className="sr-only">Ask a question</h2>
      <form className="ask" onSubmit={submit}>
        <label htmlFor="question">Question</label>
        <div className="ask-row">
          <input id="question" value={question} maxLength={500} placeholder="e.g. What was total employment in Northland in 2023?" onChange={(e) => setQuestion(e.target.value)} />
          <button type="submit" disabled={question.trim().length < 3 || state.status === "running"}>
            {state.status === "running" ? "Working…" : "Get answer"}
          </button>
        </div>
        <div className="ask-options">
          <label htmlFor="planner">Planner</label>
          <select id="planner" value={planner} onChange={(e) => setPlanner(e.target.value)}>
            <option value="auto">Automatic (Claude if configured)</option>
            <option value="rules">Rules only (deterministic)</option>
            <option value="claude">Claude</option>
          </select>
        </div>
        <div className="examples" aria-label="Example questions">
          {EXAMPLES.map((ex) => (
            <button type="button" key={ex} className="chip" onClick={() => (setQuestion(ex), submit(undefined, ex))}>
              {ex}
            </button>
          ))}
        </div>
      </form>

      {state.status === "running" && <Progress reached={state.reached} tables={state.tables} />}
      {state.status === "error" && (
        <div className="panel error" role="alert">
          <h3 ref={resultHeading} tabIndex={-1}>{state.unauthorized ? "That token was not accepted" : "The question could not be answered"}</h3>
          <p>{state.message}</p>
          {state.requestId && <p className="muted">Request id: <code>{state.requestId}</code></p>}
          {!state.unauthorized && <button onClick={() => submit()}>Try again</button>}
        </div>
      )}
      {state.status === "done" && <AnswerView answer={state.answer} headingRef={resultHeading} onShowTable={onShowTable} />}
    </section>
  );
}

function Progress({ reached, tables }: { reached: Stage[]; tables: TableRef[] }) {
  const done = (s: Stage) => (s === "retrieving" ? reached.includes("retrieved") : s === "planning" ? reached.includes("computing") : reached.includes("computed"));
  const active = STAGES.find((s) => !done(s.key))?.key;
  return (
    <div className="panel" aria-live="polite">
      <ol className="progress">
        {STAGES.map((s, i) => (
          <li key={s.key} className={done(s.key) ? "done" : s.key === active ? "active" : "todo"}>
            <span aria-hidden="true">{done(s.key) ? "✓" : s.key === active ? "…" : "○"}</span> Step {i + 1} of 3: {s.label}
            <span className="sr-only">{done(s.key) ? " (done)" : s.key === active ? " (in progress)" : " (waiting)"}</span>
          </li>
        ))}
      </ol>
      {tables.length > 0 && <p className="muted">Candidate tables: {tables.map((t) => t.title).join(" · ")}</p>}
    </div>
  );
}

function AnswerView({ answer, headingRef, onShowTable }: { answer: Answer; headingRef: React.RefObject<HTMLHeadingElement | null>; onShowTable: (id: number, around?: number) => void }) {
  const titles = Object.fromEntries(answer.tables.map((t) => [t.id, t]));
  return (
    <div className="result">
      <div className={`panel answer ${answer.status}`}>
        <h3 ref={headingRef} tabIndex={-1}>{answer.status === "answered" ? "Answer" : "No answer"}</h3>
        {answer.status === "answered" && answer.answer ? (
          <p className="value" data-testid="answer-value">{answer.answer.display}</p>
        ) : (
          <p>{answer.reason}</p>
        )}
        {answer.computation && (
          <p className="muted">
            Computed by DuckDB in {answer.computation.elapsed_ms} ms · planned by <strong>{answer.computation.planner === "claude" ? "Claude" : "rules"}</strong> · total {answer.timings_ms.total} ms
          </p>
        )}
        {answer.degraded.length > 0 && (
          <div className="warning" role="status">
            <strong>⚠ Partial service:</strong>
            <ul>{answer.degraded.map((d) => <li key={d}>{d}</li>)}</ul>
          </div>
        )}
        {answer.computation && answer.computation.excluded.length > 0 && (
          <p className="muted">Left out of the computation: {[...new Set(answer.computation.excluded)].join("; ")}.</p>
        )}
      </div>

      {answer.computation && (
        <div className="panel">
          <h3>Computation</h3>
          <p className="muted">The exact statement DuckDB ran, with its parameters shown inline. The model only chose columns and filters; it never produced the number.</p>
          <pre className="sql" data-testid="sql"><code>{answer.computation.sql}</code></pre>
          <CopyButton text={answer.computation.sql} />
          <details>
            <summary>Parameterized form and plan</summary>
            <pre className="sql"><code>{answer.computation.sql_parameterized}</code></pre>
            <p>Parameters: <code>{JSON.stringify(answer.computation.params)}</code></p>
            <pre className="plan"><code>{JSON.stringify(answer.computation.plan, null, 2)}</code></pre>
          </details>
        </div>
      )}

      {answer.evidence.map((ev) => (
        <EvidenceTable key={ev.table_id} ev={ev} table={titles[ev.table_id]} onShowTable={onShowTable} />
      ))}

      <div className="panel">
        <h3>Tables considered</h3>
        {answer.tables.length === 0 ? (
          <p>No table matched.</p>
        ) : (
          <ul className="tables">
            {answer.tables.map((t) => (
              <li key={t.id}>
                <span className={`badge ${t.role}`}>{t.role === "used" ? "Used" : "Candidate"}</span>{" "}
                <button className="link" onClick={() => onShowTable(t.id)}>{t.title}</button>
                <span className="muted"> — {t.filename}, {t.sheet} {t.cell_range} · score {t.score.toFixed(2)}</span>
                {t.matched.length > 0 && (
                  <div className="muted small">Matched: {t.matched.slice(0, 6).map((m) => `${m.column} = ${String(m.value)}`).join("; ")}</div>
                )}
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}

function CopyButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <button className="small-button" onClick={() => navigator.clipboard?.writeText(text).then(() => setCopied(true))}>
      {copied ? "Copied" : "Copy SQL"}
    </button>
  );
}

function EvidenceTable({ ev, table, onShowTable }: { ev: Evidence; table?: TableRef; onShowTable: (id: number, around?: number) => void }) {
  const hl = new Set(ev.highlight_columns);
  return (
    <div className="panel">
      <h3>Rows behind the answer{table ? `: ${table.title}` : ""}</h3>
      <p className="muted">
        {ev.total_rows} row{ev.total_rows === 1 ? "" : "s"} contributed{ev.truncated ? ` (first ${ev.rows.length} shown)` : ""}. Columns marked ▸ were used by the query. Cells are shown as published.
      </p>
      <div className="scroll" tabIndex={0} role="region" aria-label="Evidence rows">
        <table>
          <thead>
            <tr>
              <th scope="col">Sheet row</th>
              {ev.columns.map((c) => (
                <th scope="col" key={c} className={hl.has(c) ? "hl" : ""}>{hl.has(c) ? `▸ ${c}` : c}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {ev.rows.map((r) => (
              <tr key={r.row}>
                <th scope="row"><button className="link" onClick={() => onShowTable(ev.table_id, r.row)}>{r.source_row}</button></th>
                {ev.columns.map((c) => (
                  <td key={c} className={hl.has(c) ? "hl" : ""}>{r.cells[c]}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function TablesView({ open, onOpen }: { open: { id: number; around?: number } | null; onOpen: (id: number | null) => void }) {
  const [cursor, setCursor] = useState<string | null>(null);
  const [items, setItems] = useState<TableSummary[]>([]);
  const page = useResource<Page<TableSummary>>(`/v1/tables?limit=50${cursor ? `&cursor=${cursor}` : ""}`);
  useEffect(() => {
    if (page.state.status === "ready") {
      const got = page.state.data.items;
      setItems((prev) => [...prev.filter((p) => !got.some((g) => g.id === p.id)), ...got]);
    }
  }, [page.state]);

  if (open) return <TableView id={open.id} around={open.around} onBack={() => onOpen(null)} />;
  const s = page.state;
  return (
    <section aria-labelledby="tables-heading">
      <h2 id="tables-heading">Tables</h2>
      {s.status === "loading" && items.length === 0 && <p role="status">Loading tables (attempt {s.attempt} of {s.attempts})…</p>}
      {s.status === "unauthorized" && <p role="alert">That token was not accepted.</p>}
      {s.status === "error" && (
        <div role="alert" className="panel error">
          <p>{s.message}</p>
          <button onClick={page.reload}>Try again</button>
        </div>
      )}
      {s.status === "ready" && s.stale && <p className="warning" role="status">⚠ Showing a saved copy; the server did not answer just now.</p>}
      {s.status === "ready" && items.length === 0 && <p>No tables have been ingested yet. Upload a spreadsheet through POST /v1/files.</p>}
      {items.length > 0 && (
        <ul className="tables">
          {items.map((t) => (
            <li key={t.id}>
              <button className="link" onClick={() => onOpen(t.id)}>{t.title}</button>
              <span className="muted"> — {t.dataset} · {t.filename} · {t.n_rows} rows × {t.n_cols} columns{t.layout === "unpivoted" ? " · reshaped to long form" : ""}{t.restated ? " · restated" : ""}</span>
            </li>
          ))}
        </ul>
      )}
      {s.status === "ready" && s.data.next_cursor && <button onClick={() => setCursor(s.data.next_cursor)}>Load more tables</button>}
    </section>
  );
}

function TableView({ id, around, onBack }: { id: number; around?: number; onBack: () => void }) {
  const detail = useResource<TableDetail>(`/v1/tables/${id}`);
  const [cursor, setCursor] = useState<string | null>(null);
  const rows = useResource<RowsPage>(`/v1/tables/${id}/rows?limit=25${cursor ? `&cursor=${cursor}` : around !== undefined ? `&around=${around}` : ""}`);
  const heading = useRef<HTMLHeadingElement>(null);
  const d = detail.state;
  // The heading only exists once the table has loaded; focus it then, so keyboard users land on what they opened.
  const loaded = d.status === "ready";
  useEffect(() => {
    if (loaded) heading.current?.focus();
  }, [id, loaded]);
  const r = rows.state;
  return (
    <section>
      <button onClick={onBack}>← All tables</button>
      {d.status === "loading" && <p role="status">Loading table…</p>}
      {d.status === "empty" && <p role="alert">{d.message}</p>}
      {d.status === "error" && <p role="alert">{d.message}</p>}
      {d.status === "ready" && (
        <>
          <h2 ref={heading} tabIndex={-1}>{d.data.title}</h2>
          <p className="muted">
            {d.data.filename}, sheet {d.data.sheet}, cells {d.data.cell_range} · {d.data.header_rows} header row(s) · {d.data.is_current ? "current" : `superseded by table ${d.data.superseded_by}`}
          </p>
          {d.data.warnings.length > 0 && (
            <div className="warning"><strong>Extraction notes:</strong><ul>{d.data.warnings.map((w) => <li key={w}>{w}</li>)}</ul></div>
          )}
          <div className="scroll" tabIndex={0} role="region" aria-label="Columns">
            <table>
              <thead><tr><th scope="col">Column</th><th scope="col">Header as published</th><th scope="col">Type</th><th scope="col">Unit</th><th scope="col">Missing</th></tr></thead>
              <tbody>
                {d.data.columns.map((c) => (
                  <tr key={c.name}>
                    <th scope="row">{c.name}</th>
                    <td>{c.header_path.join(" › ")}</td>
                    <td>{c.dtype}{c.semantic ? ` (${c.semantic})` : ""}</td>
                    <td>{c.unit ?? ""}{c.scale !== 1 ? ` × ${c.scale.toLocaleString()}` : ""}</td>
                    <td>{c.null_count}{Object.keys(c.null_codes).length ? ` (${Object.entries(c.null_codes).map(([k, v]) => `${k}: ${v}`).join(", ")})` : ""}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
      {r.status === "loading" && <p role="status">Loading rows…</p>}
      {r.status === "ready" && (
        <>
          <h3>Cells</h3>
          <div className="scroll" tabIndex={0} role="region" aria-label="Rows">
            <table>
              <thead><tr><th scope="col">Sheet row</th>{r.data.columns.map((c) => <th scope="col" key={c}>{c}</th>)}</tr></thead>
              <tbody>
                {r.data.rows.map((row) => (
                  <tr key={String(row._row)} className={row._row === around ? "target" : ""}>
                    <th scope="row">{String(row._src_row)}{row._row === around ? " ◂" : ""}</th>
                    {r.data.columns.map((c) => <td key={c}>{String(row[c] ?? "")}</td>)}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {r.data.next_cursor && <button onClick={() => setCursor(r.data.next_cursor)}>Next rows</button>}
        </>
      )}
    </section>
  );
}
