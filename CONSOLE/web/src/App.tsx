import { useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import {
  ApiError,
  createAnnotation,
  deleteAnnotation,
  getJson,
  getToken,
  setToken,
  type Annotation,
  type Briefing,
  type Card,
  type ChangeDetail,
  type ChangeSummary,
  type Kind,
  type Me,
  type Page,
} from "./api";
import { AttributionBars, TrendChart } from "./Charts";
import { KIND_LABEL, age, amount, day, percent, period } from "./format";
import { invalidate, useResource, type Resource } from "./useResource";

const TITLE = "Why did the number move";
const time = (at: number) => new Date(at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });

// ---------------------------------------------------------------- routing: the hash, so links and Back work with static hosting

type Route = { view: "overview" } | { view: "metric"; name: string } | { view: "change"; id: number } | { view: "briefings" };

export function parseRoute(hash: string): Route {
  const [, view, arg] = hash.replace(/^#/, "").split("/");
  if (view === "metric" && /^[a-z][a-z0-9_]{1,40}$/.test(arg ?? "")) return { view: "metric", name: arg };
  if (view === "change" && /^\d{1,15}$/.test(arg ?? "")) return { view: "change", id: Number(arg) };
  if (view === "briefings") return { view: "briefings" };
  return { view: "overview" };
}

function useRoute(): Route {
  const [route, setRoute] = useState(() => parseRoute(window.location.hash));
  useEffect(() => {
    const on = () => setRoute(parseRoute(window.location.hash));
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return route;
}

/** One place decides what loading, empty, error, and stale look like, so no view can forget one. */
function Gate<T>({ r, what, reload, onUnauthorized, children }: { r: Resource<T>; what: string; reload: () => void; onUnauthorized: () => void; children: (data: T) => ReactNode }) {
  useEffect(() => {
    if (r.status === "unauthorized") onUnauthorized();
  }, [r.status, onUnauthorized]);
  if (r.status === "loading")
    return (
      <p role="status" className="state">
        <progress max={r.attempts} value={r.attempt - 0.5} aria-label={`Loading ${what}`} /> Loading {what}
        {r.attempt > 1 ? `: attempt ${r.attempt} of ${r.attempts} after a failed try` : "…"}
      </p>
    );
  if (r.status === "unauthorized") return null;
  if (r.status === "empty")
    return (
      <p className="state" role="status">
        <strong>Nothing here.</strong> {r.message}
      </p>
    );
  if (r.status === "error")
    return (
      <div className="state error" role="alert">
        <p>
          <strong>Could not load {what}.</strong> {r.message}
          {r.requestId && <small> Reference: {r.requestId}</small>}
        </p>
        <button onClick={reload}>Try again</button>
      </div>
    );
  return (
    <>
      {r.stale && (
        <div className="banner" role="status">
          ⚠ <strong>Showing saved results from {time(r.at)}.</strong> The server could not be reached to refresh {what}. <button onClick={reload}>Retry now</button>
        </div>
      )}
      {children(r.data)}
    </>
  );
}

export function App() {
  const [token, setTok] = useState(getToken());
  const [rejected, setRejected] = useState(false);
  const signOut = (wasRejected: boolean) => {
    setToken("");
    setTok("");
    invalidate("/");
    setRejected(wasRejected);
  };
  if (!token)
    return (
      <SignIn
        rejected={rejected}
        onToken={(t) => {
          setToken(t);
          setTok(t);
        }}
      />
    );
  return <Console onUnauthorized={() => signOut(true)} onSignOut={() => signOut(false)} />;
}

function SignIn({ rejected, onToken }: { rejected: boolean; onToken: (t: string) => void }) {
  const [value, setValue] = useState("");
  return (
    <main className="signin">
      <h1>{TITLE}</h1>
      <p>A metrics console where every number comes with its reason: whether the move is real, which segment drove it, and who owns it.</p>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          if (value.trim()) onToken(value.trim());
        }}
      >
        <label htmlFor="token">Access token</label>
        <input id="token" type="password" autoComplete="off" autoFocus value={value} onChange={(e) => setValue(e.target.value)} aria-describedby={rejected ? "token-error" : undefined} />
        {rejected && (
          <p id="token-error" role="alert" className="error">
            That token was not accepted. Check it and try again.
          </p>
        )}
        <button type="submit">Open console</button>
      </form>
    </main>
  );
}

function Console({ onUnauthorized, onSignOut }: { onUnauthorized: () => void; onSignOut: () => void }) {
  const route = useRoute();
  const me = useResource<Me>("/v1/me");
  const heading = useRef<HTMLHeadingElement>(null);
  const first = useRef(true);
  useEffect(() => {
    if (first.current) {
      first.current = false;
      return;
    }
    heading.current?.focus(); // after navigating, keyboard and screen-reader users land on the new page's heading
    window.scrollTo(0, 0);
  }, [route]);

  return (
    <>
      <a className="skip" href="#content" onClick={(e) => (e.preventDefault(), document.getElementById("content")?.focus())}>
        Skip to content
      </a>
      <header>
        <a href="#/" className="brand">
          {TITLE}
        </a>
        <nav aria-label="Main">
          <a href="#/" aria-current={route.view === "overview" ? "page" : undefined}>
            Metrics
          </a>
          <a href="#/briefings" aria-current={route.view === "briefings" ? "page" : undefined}>
            Briefings
          </a>
          {me.state.status === "ready" && <span className="who">{me.state.data.display_name}</span>}
          <button className="quiet" onClick={onSignOut}>
            Sign out
          </button>
        </nav>
      </header>
      <main id="content" tabIndex={-1}>
        {route.view === "overview" && <Overview heading={heading} onUnauthorized={onUnauthorized} />}
        {route.view === "metric" && <MetricView key={route.name} name={route.name} heading={heading} onUnauthorized={onUnauthorized} />}
        {route.view === "change" && <ChangeView key={route.id} id={route.id} heading={heading} onUnauthorized={onUnauthorized} />}
        {route.view === "briefings" && <Briefings heading={heading} onUnauthorized={onUnauthorized} />}
      </main>
    </>
  );
}

type ViewProps = { heading: React.RefObject<HTMLHeadingElement | null>; onUnauthorized: () => void };

// ---------------------------------------------------------------- overview: one card per metric

function Overview({ heading, onUnauthorized }: ViewProps) {
  const cards = useResource<Card[]>("/v1/metrics");
  return (
    <>
      <h1 ref={heading} tabIndex={-1}>
        Metrics
      </h1>
      <Gate r={cards.state} what="metrics" reload={cards.reload} onUnauthorized={onUnauthorized}>
        {(data) =>
          data.length === 0 ? (
            <p className="state">No metrics are defined yet. An admin adds them to metrics.toml and runs <code>whymoved define</code>.</p>
          ) : (
            <ul className="cards">
              {data.map((c) => (
                <li key={c.name}>
                  <MetricCard card={c} />
                </li>
              ))}
            </ul>
          )
        }
      </Gate>
    </>
  );
}

export function Status({ card }: { card: Card }) {
  const f = card.freshness;
  return (
    <p className="badges">
      {f.latest_period === null ? (
        <span className="badge bad">✗ No data</span>
      ) : f.stale ? (
        <span className="badge bad" title={`Allowed ${card.freshness.allowed_hours} h`}>
          ⚠ Stale: {age(f.age_hours)}
        </span>
      ) : (
        <span className="badge ok">✓ Fresh: {age(f.age_hours)}</span>
      )}
      {card.latest?.partial && <span className="badge warn">◌ Latest {card.grain} still partial</span>}
      <span className="owner">Owner: {card.owner.display_name}</span>
    </p>
  );
}

function MetricCard({ card }: { card: Card }) {
  const shown = [...card.trend].reverse().find((p) => !p.partial) ?? card.latest;
  const change = card.latest_change;
  return (
    <article className="card" aria-labelledby={`card-${card.name}`}>
      <h2 id={`card-${card.name}`}>
        <a href={`#/metric/${card.name}`}>{card.title}</a>
      </h2>
      <Status card={card} />
      {shown ? (
        <>
          <p className="value">
            <strong>{amount(shown.value, card.unit)}</strong> <span className="muted">{period(shown.period, card.grain)}</span>
          </p>
          {card.target && (
            <p className={card.target.met ? "target met" : "target missed"}>
              {card.target.met === null ? "–" : card.target.met ? "✓ Meets" : "✗ Misses"} target of {card.target.kind === "at_least" ? "at least" : "at most"}{" "}
              {amount(card.target.value, card.unit)}
            </p>
          )}
          <TrendChart points={card.trend} unit={card.unit} target={card.target?.value ?? null} annotations={card.annotations} height={90} label={`${card.title} trend`} />
          {change ? (
            <p className="change">
              <a href={`#/change/${change.id}`}>
                {change.relative >= 0 ? "▲" : "▼"} {period(change.period, card.grain)}: {change.headline}
              </a>
            </p>
          ) : (
            <p className="change muted">No significant change in this window.</p>
          )}
        </>
      ) : (
        <p className="state">No data has been loaded for this metric yet.</p>
      )}
    </article>
  );
}

// ---------------------------------------------------------------- one metric: long trend, change feed, annotations

const RANGES = [
  ["120", "4 months"],
  ["365", "1 year"],
  ["1500", "Everything"],
] as const;

function MetricView({ name, heading, onUnauthorized }: ViewProps & { name: string }) {
  const [range, setRange] = useState<(typeof RANGES)[number][0]>("365");
  const until = new Date().toISOString().slice(0, 10);
  const since = new Date(Date.now() - Number(range) * 86_400_000).toISOString().slice(0, 10);
  const card = useResource<Card>(`/v1/metrics/${name}?from=${since}&to=${until}`);
  return (
    <Gate r={card.state} what="the metric" reload={card.reload} onUnauthorized={onUnauthorized}>
      {(c) => (
        <>
          <p className="crumbs">
            <a href="#/">Metrics</a> ›
          </p>
          <h1 ref={heading} tabIndex={-1}>
            {c.title}
          </h1>
          <p>{c.description}</p>
          <Status card={c} />
          <fieldset className="toolbar">
            <legend>Range</legend>
            {RANGES.map(([value, text]) => (
              <label key={value}>
                <input type="radio" name="range" value={value} checked={range === value} onChange={() => setRange(value)} /> {text}
              </label>
            ))}
          </fieldset>
          {c.trend.length ? (
            <TrendChart
              points={c.trend}
              unit={c.unit}
              target={c.target?.value ?? null}
              annotations={c.annotations}
              height={300}
              detailed
              label={`${c.title}, actual against expected`}
            />
          ) : (
            <p className="state">No data in this range.</p>
          )}
          <p className="legend">
            <span className="key value-key">━ actual</span> <span className="key expected-key">┅ expected</span> <span>▲▼ significant change</span> <span>○ partial period</span>{" "}
            <span>✎ shaded: annotated span</span>
            {c.target && <span className="key target-key">╌ target</span>}
          </p>
          <ChangeFeed metric={c} onUnauthorized={onUnauthorized} />
          <Annotations metric={c} onUnauthorized={onUnauthorized} />
        </>
      )}
    </Gate>
  );
}

function ChangeFeed({ metric, onUnauthorized }: { metric: Card; onUnauthorized: () => void }) {
  const [pages, setPages] = useState<string[]>([""]);
  return (
    <section aria-labelledby="changes-h">
      <h2 id="changes-h">Significant changes</h2>
      <ul className="feed">
        {pages.map((cursor, i) => (
          <FeedPage
            key={cursor || "first"}
            path={`/v1/metrics/${metric.name}/changes?limit=10${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`}
            grain={metric.grain}
            last={i === pages.length - 1}
            onMore={(next) => setPages((p) => [...p, next])}
            onUnauthorized={onUnauthorized}
          />
        ))}
      </ul>
    </section>
  );
}

function FeedPage({ path, grain, last, onMore, onUnauthorized }: { path: string; grain: "day" | "week"; last: boolean; onMore: (cursor: string) => void; onUnauthorized: () => void }) {
  const page = useResource<Page<ChangeSummary>>(path);
  return (
    <Gate r={page.state} what="changes" reload={page.reload} onUnauthorized={onUnauthorized}>
      {(p) => (
        <>
          {p.items.length === 0 && <li className="muted">No significant changes yet: nothing has moved beyond its normal range.</li>}
          {p.items.map((c) => (
            <li key={c.id}>
              <a href={`#/change/${c.id}`}>
                {c.relative >= 0 ? "▲" : "▼"} {period(c.period, grain)}
              </a>{" "}
              {c.headline}
            </li>
          ))}
          {last && p.next_cursor && (
            <li>
              <button onClick={() => onMore(p.next_cursor!)}>Show older changes</button>
            </li>
          )}
        </>
      )}
    </Gate>
  );
}

function Annotations({ metric, onUnauthorized, prefill }: { metric: { name: string; can_annotate: boolean; owner: { display_name: string } }; onUnauthorized: () => void; prefill?: string }) {
  const list = useResource<Page<Annotation>>(`/v1/annotations?metric=${metric.name}&limit=50`);
  const [removing, setRemoving] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const remove = async (a: Annotation) => {
    setRemoving(a.id);
    setProblem(null);
    try {
      await deleteAnnotation(a.id);
      invalidate(`/v1/annotations?metric=${metric.name}`, `/v1/metrics`, "/v1/changes/");
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) return onUnauthorized();
      setProblem(err instanceof ApiError ? err.message : "Could not remove it.");
    } finally {
      setRemoving(null);
    }
  };
  return (
    <section aria-labelledby="ann-h">
      <h2 id="ann-h">Annotations</h2>
      {metric.can_annotate ? (
        <AnnotationForm metric={metric.name} prefill={prefill} onUnauthorized={onUnauthorized} />
      ) : (
        <p className="muted">Only {metric.owner.display_name}, who owns this metric, or an admin can annotate it.</p>
      )}
      {problem && (
        <p role="alert" className="error">
          {problem}
        </p>
      )}
      <Gate r={list.state} what="annotations" reload={list.reload} onUnauthorized={onUnauthorized}>
        {(p) =>
          p.items.length === 0 ? (
            <p className="muted">No annotations yet.</p>
          ) : (
            <ul className="annotations">
              {p.items.map((a) => (
                <li key={a.id}>
                  <p>
                    <strong>{a.title}</strong> <span className={`badge kind-${a.kind}`}>{KIND_LABEL[a.kind]}</span>
                  </p>
                  <p className="muted">
                    {day(a.starts_on)}
                    {a.ends_on !== a.starts_on && ` to ${day(a.ends_on)}`} · {a.source === "human" ? `by ${a.author}` : `imported from ${a.source}`}
                  </p>
                  {a.note && <p>{a.note}</p>}
                  {a.can_delete && (
                    <button className="quiet" disabled={removing === a.id} onClick={() => remove(a)} aria-label={`Remove annotation ${a.title}`}>
                      {removing === a.id ? "Removing…" : "Remove"}
                    </button>
                  )}
                </li>
              ))}
            </ul>
          )
        }
      </Gate>
    </section>
  );
}

function AnnotationForm({ metric, prefill, onUnauthorized }: { metric: string; prefill?: string; onUnauthorized: () => void }) {
  const [form, setForm] = useState({ starts_on: prefill ?? "", ends_on: prefill ?? "", title: "", note: "", kind: "event" as Kind });
  const [state, setState] = useState<{ status: "idle" | "saving" | "saved" } | { status: "error"; message: string; fields: Record<string, string> }>({ status: "idle" });
  const key = useRef(crypto.randomUUID()); // one key per submission: a retry after a timeout cannot annotate twice
  const status = useRef<HTMLParagraphElement>(null);
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setState({ status: "saving" });
    try {
      await createAnnotation({ metric, ...form, ends_on: form.ends_on || form.starts_on }, key.current);
      key.current = crypto.randomUUID();
      setForm((f) => ({ ...f, title: "", note: "" }));
      setState({ status: "saved" });
      invalidate(`/v1/annotations?metric=${metric}`, `/v1/metrics`, "/v1/changes/");
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) return onUnauthorized();
      const fields: Record<string, string> = {};
      if (err instanceof ApiError) for (const d of err.details ?? []) fields[d.field.split(".").pop() ?? ""] = d.problem;
      setState({ status: "error", message: err instanceof ApiError ? err.message : "Could not save it.", fields });
    }
    status.current?.focus();
  };
  const fields = state.status === "error" ? state.fields : {};
  const field = (name: keyof typeof form) => ({
    id: `f-${name}`,
    value: form[name],
    "aria-invalid": fields[name] ? true : undefined,
    "aria-describedby": fields[name] ? `e-${name}` : undefined,
    onChange: (e: { target: { value: string } }) => setForm((f) => ({ ...f, [name]: e.target.value })),
  });
  return (
    <form className="annotate" onSubmit={submit}>
      <div className="row">
        <label htmlFor="f-starts_on">From</label>
        <input type="date" required {...field("starts_on")} />
        <label htmlFor="f-ends_on">To (optional)</label>
        <input type="date" min={form.starts_on} {...field("ends_on")} />
      </div>
      <label htmlFor="f-title">What happened</label>
      <input required maxLength={120} {...field("title")} />
      {fields.title && <p id="e-title" className="error">{fields.title}</p>}
      <label htmlFor="f-kind">Is the movement real?</label>
      <select {...field("kind")}>
        <option value="real_change">Yes: a real change in the activity</option>
        <option value="data_issue">No: a data or tracking issue</option>
        <option value="event">An event that explains it</option>
      </select>
      <label htmlFor="f-note">Context for future readers (optional)</label>
      <textarea rows={3} maxLength={4000} {...field("note")} />
      <button type="submit" disabled={state.status === "saving"}>
        {state.status === "saving" ? "Saving…" : "Add annotation"}
      </button>
      <p ref={status} tabIndex={-1} role={state.status === "error" ? "alert" : "status"} className={state.status === "error" ? "error" : "muted"}>
        {state.status === "saved" && "Saved. It now appears on the chart, the cards and the narratives."}
        {state.status === "error" && state.message}
      </p>
    </form>
  );
}

// ---------------------------------------------------------------- the drill-down: what actually moved

function ChangeView({ id, heading, onUnauthorized }: ViewProps & { id: number }) {
  const change = useResource<ChangeDetail>(`/v1/changes/${id}`);
  return (
    <Gate r={change.state} what="the change" reload={change.reload} onUnauthorized={onUnauthorized}>
      {(c) => (
        <>
          <p className="crumbs">
            <a href="#/">Metrics</a> › <a href={`#/metric/${c.metric}`}>{c.metric_title}</a> ›
          </p>
          <h1 ref={heading} tabIndex={-1}>
            {c.metric_title}, {period(c.period, c.grain)}
          </h1>
          <dl className="facts">
            <div>
              <dt>Actual</dt>
              <dd>{amount(c.actual, c.unit)}</dd>
            </div>
            <div>
              <dt>Expected</dt>
              <dd>{amount(c.expected, c.unit)}</dd>
            </div>
            <div>
              <dt>Change</dt>
              <dd>
                {c.relative >= 0 ? "▲" : "▼"} {percent(c.relative)}
              </dd>
            </div>
            <div>
              <dt>Is it real?</dt>
              <dd>{c.significant ? `Significant (z ${c.z >= 0 ? "+" : "−"}${Math.abs(c.z).toFixed(1)}, adjusted p ${c.p_adjusted < 0.001 ? "< 0.001" : c.p_adjusted.toFixed(3)})` : "Within normal range"}</dd>
            </div>
          </dl>
          {c.narrative ? (
            <section aria-labelledby="sum-h">
              <h2 id="sum-h">Summary</h2>
              <p className="narrative">{c.narrative}</p>
            </section>
          ) : (
            <p className="state">This period was tested and is within its normal range, so there is nothing to attribute.</p>
          )}
          {c.attribution.map((b) => (
            <section key={b.dimension} aria-labelledby={`dim-${b.dimension}`}>
              <h2 id={`dim-${b.dimension}`}>
                By {b.dimension.replace("_", " ")} {b.is_driver && <span className="badge ok">★ Best explanation</span>}
              </h2>
              <p className="muted">The largest {b.dimension.replace("_", " ")} carries {percent(b.concentration, false)} of the gross movement.</p>
              <AttributionBars segments={b.segments} unit={c.unit} label={`Change by ${b.dimension}`} />
              <table>
                <caption className="sr-only">Contribution of each {b.dimension} to the change</caption>
                <thead>
                  <tr>
                    <th scope="col">{b.dimension.replace("_", " ")}</th>
                    <th scope="col">Actual</th>
                    <th scope="col">Expected</th>
                    <th scope="col">Change</th>
                    <th scope="col">Share of move</th>
                    <th scope="col">Unusual for it?</th>
                  </tr>
                </thead>
                <tbody>
                  {b.segments.map((s) => (
                    <tr key={s.segment}>
                      <th scope="row">{s.segment}</th>
                      <td>{amount(s.actual, c.unit)}</td>
                      <td>{amount(s.expected, c.unit)}</td>
                      <td>
                        {s.delta >= 0 ? "▲" : "▼"} {amount(s.delta, c.unit, true)}
                        {s.relative !== null && ` (${percent(s.relative)})`}
                      </td>
                      <td>{percent(s.share)}</td>
                      <td>{s.z === null ? "too little history" : Math.abs(s.z) >= 3 ? `yes (z ${s.z.toFixed(1)})` : "no"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </section>
          ))}
          <Annotations metric={{ name: c.metric, can_annotate: c.can_annotate, owner: { display_name: "the metric's owner" } }} prefill={c.period} onUnauthorized={onUnauthorized} />
        </>
      )}
    </Gate>
  );
}

// ---------------------------------------------------------------- briefings

function Briefings({ heading, onUnauthorized }: ViewProps) {
  const list = useResource<Page<Briefing>>("/v1/briefings?limit=10");
  const [open, setOpen] = useState<number | null>(null);
  const [body, setBody] = useState<Record<number, string>>({});
  const toggle = async (b: Briefing) => {
    setOpen(open === b.id ? null : b.id);
    if (!body[b.id]) {
      try {
        const full = await getJson<Briefing>(`/v1/briefings/${b.id}`);
        setBody((x) => ({ ...x, [b.id]: full.body_text ?? "" }));
      } catch (err) {
        if (err instanceof ApiError && err.status === 401) onUnauthorized();
        else setBody((x) => ({ ...x, [b.id]: "Could not load this briefing. Try again." }));
      }
    }
  };
  return (
    <>
      <h1 ref={heading} tabIndex={-1}>
        Briefings
      </h1>
      <p>Composed and sent every morning by the scheduler, without anyone preparing them.</p>
      <Gate r={list.state} what="briefings" reload={list.reload} onUnauthorized={onUnauthorized}>
        {(p) =>
          p.items.length === 0 ? (
            <p className="state">No briefing has been composed yet. The scheduler writes the first one after its configured time.</p>
          ) : (
            <ul className="briefings">
              {p.items.map((b) => (
                <li key={b.id}>
                  <button className="quiet" aria-expanded={open === b.id} onClick={() => toggle(b)}>
                    {day(b.for_date)}: {b.subject}
                  </button>{" "}
                  <span className={`badge ${b.status === "sent" ? "ok" : b.status === "failed" ? "bad" : "warn"}`}>
                    {b.status === "sent" ? `✓ Sent to ${b.recipients}` : b.status === "failed" ? `✗ Failed after ${b.attempts} attempt${b.attempts === 1 ? "" : "s"}` : "◌ Not sent"}
                  </span>
                  {b.last_error && <p className="muted">{b.last_error}</p>}
                  {open === b.id && <pre className="briefing">{body[b.id] ?? "Loading…"}</pre>}
                </li>
              ))}
            </ul>
          )
        }
      </Gate>
    </>
  );
}
