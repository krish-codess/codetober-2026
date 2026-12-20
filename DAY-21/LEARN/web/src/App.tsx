import { useCallback, useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { ApiError, createValuation, getJson, getToken, setToken, type BandError, type Car, type Catalog, type Comparable, type ModelCard, type Page, type Valuation } from "./api";
import { clearCache, useResource, valuations, type Resource } from "./useResource";
import { Waterfall, dollars, label, signed, topDrivers } from "./Waterfall";

const pct = (v: number, digits = 1) => `${(v * 100).toFixed(digits)}%`;
const time = (at: number) => new Date(at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
const CONDITIONS = ["new", "like new", "excellent", "good", "fair", "salvage"];
const VERDICT = {
  in_domain: { icon: "✓", title: "Within what the model knows", tone: "ok" },
  widened: { icon: "⚠", title: "Less certain than usual: the range has been widened", tone: "warn" },
  refused: { icon: "⛔", title: "No estimate: this car is unlike anything the model learned from", tone: "bad" },
} as const;

/** One place decides what loading, empty, error and stale look like, so no view can forget one. */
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
        <strong>Nothing here yet.</strong> {r.message}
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
          ⚠ <strong>Showing saved {what} from {time(r.at)}.</strong> The server could not be reached to refresh it. <button onClick={reload}>Retry now</button>
        </div>
      )}
      {children(r.data)}
    </>
  );
}

export function App() {
  const [token, setTok] = useState(getToken());
  const [rejected, setRejected] = useState(false);
  const [tab, setTab] = useState<"value" | "model">("value");
  const signOut = useCallback((wasRejected: boolean) => {
    setToken("");
    clearCache();
    setTok("");
    setRejected(wasRejected);
  }, []);
  const onUnauthorized = useCallback(() => signOut(true), [signOut]);

  if (!token) return <SignIn rejected={rejected} onToken={(t) => (setToken(t), setTok(t), setRejected(false))} />;
  return (
    <>
      <header className="top">
        <h1>Price my car</h1>
        <nav aria-label="Views" className="tabs">
          <button aria-current={tab === "value" ? "page" : undefined} onClick={() => setTab("value")}>
            Value a car
          </button>
          <button aria-current={tab === "model" ? "page" : undefined} onClick={() => setTab("model")}>
            How good is the model?
          </button>
          <button className="link" onClick={() => signOut(false)}>
            Sign out
          </button>
        </nav>
      </header>
      <main>{tab === "value" ? <ValueCar onUnauthorized={onUnauthorized} /> : <ModelReport onUnauthorized={onUnauthorized} />}</main>
    </>
  );
}

function SignIn({ rejected, onToken }: { rejected: boolean; onToken: (t: string) => void }) {
  const [value, setValue] = useState("");
  return (
    <main className="signin">
      <h1>Price my car</h1>
      <p>A used-car price, the reasons behind it, and a straight answer when the model does not know.</p>
      <form onSubmit={(e) => (e.preventDefault(), value.trim() && onToken(value.trim()))}>
        <label htmlFor="token">Access token</label>
        <input id="token" type="password" autoComplete="current-password" value={value} onChange={(e) => setValue(e.target.value)} autoFocus aria-describedby={rejected ? "token-error" : undefined} />
        {rejected && (
          <p id="token-error" role="alert" className="error-text">
            That token was not accepted. Check it and try again.
          </p>
        )}
        <button type="submit">Sign in</button>
      </form>
    </main>
  );
}

// ---------------------------------------------------------------- valuation

type Phase = { status: "idle" } | { status: "working"; started: number } | { status: "done"; valuation: Valuation } | { status: "error"; error: ApiError };

function ValueCar({ onUnauthorized }: { onUnauthorized: () => void }) {
  const catalog = useResource<Catalog>("/v1/catalog");
  useEffect(() => {
    if (catalog.state.status === "unauthorized") onUnauthorized(); // the catalog is read without a Gate
  }, [catalog.state.status, onUnauthorized]);
  const [car, setCar] = useState<Car>({ make: "", model: "", year: 2015, odometer: null, condition: null });
  const [phase, setPhase] = useState<Phase>({ status: "idle" });
  const heading = useRef<HTMLHeadingElement>(null);
  const set = (patch: Partial<Car>) => setCar((c) => ({ ...c, ...patch }));

  async function submit(e: FormEvent) {
    e.preventDefault();
    const body = Object.fromEntries(Object.entries(car).filter(([, v]) => v !== null && v !== "")) as Car;
    const key = JSON.stringify(body);
    const cached = valuations.get(key) as Valuation | undefined;
    if (cached) return setPhase({ status: "done", valuation: cached });
    setPhase({ status: "working", started: Date.now() });
    try {
      const valuation = await createValuation(body);
      valuations.set(key, valuation);
      setPhase({ status: "done", valuation });
    } catch (err) {
      const error = err instanceof ApiError ? err : new ApiError(0, "unknown", "Something unexpected went wrong.");
      if (error.status === 401) return onUnauthorized();
      setPhase({ status: "error", error });
    }
  }
  useEffect(() => {
    if (phase.status === "done" || phase.status === "error") heading.current?.focus();
  }, [phase.status]);

  const makes = catalog.state.status === "ready" ? catalog.state.data.makes : [];
  const models = makes.find((m) => m.make === car.make)?.models ?? [];
  return (
    <>
      <section aria-labelledby="form-title" className="card">
        <h2 id="form-title">Your car</h2>
        {catalog.state.status === "error" && (
          <p className="hint" role="status">
            The list of known makes and models could not be loaded; you can still type them. <button className="link" onClick={catalog.reload}>Retry</button>
          </p>
        )}
        <form onSubmit={submit} className="car-form">
          <div className="field">
            <label htmlFor="make">Make</label>
            <input id="make" list="makes" required value={car.make} onChange={(e) => set({ make: e.target.value.toLowerCase(), model: "" })} autoComplete="off" />
            <datalist id="makes">{makes.map((m) => <option key={m.make} value={m.make} />)}</datalist>
          </div>
          <div className="field">
            <label htmlFor="model">Model and trim</label>
            <input id="model" list="models" required value={car.model} onChange={(e) => set({ model: e.target.value })} autoComplete="off" placeholder="e.g. camry xle" />
            <datalist id="models">{models.slice(0, 60).map((m) => <option key={m.model} value={m.model} />)}</datalist>
          </div>
          <div className="field">
            <label htmlFor="year">Model year</label>
            <input id="year" type="number" required min={1990} max={2030} value={car.year} onChange={(e) => set({ year: Number(e.target.value) })} />
          </div>
          <div className="field">
            <label htmlFor="odometer">Mileage</label>
            <input id="odometer" type="number" min={0} max={999999} inputMode="numeric" value={car.odometer ?? ""} onChange={(e) => set({ odometer: e.target.value === "" ? null : Number(e.target.value) })} placeholder="not given" />
          </div>
          <div className="field">
            <label htmlFor="condition">Condition</label>
            <select id="condition" value={car.condition ?? ""} onChange={(e) => set({ condition: e.target.value || null })}>
              <option value="">not given</option>
              {CONDITIONS.map((c) => <option key={c}>{c}</option>)}
            </select>
          </div>
          <details className="more">
            <summary>More details (optional)</summary>
            <div className="car-form">
              <Choice id="fuel" text="Fuel" options={["gas", "diesel", "hybrid", "electric", "other"]} value={car.fuel} onChange={(fuel) => set({ fuel })} />
              <Choice id="title_status" text="Title" options={["clean", "rebuilt", "salvage", "lien", "missing", "parts only"]} value={car.title_status} onChange={(title_status) => set({ title_status })} />
              <Choice id="transmission" text="Transmission" options={["automatic", "manual", "other"]} value={car.transmission} onChange={(transmission) => set({ transmission })} />
              <Choice id="drive" text="Drive" options={["fwd", "rwd", "4wd"]} value={car.drive} onChange={(drive) => set({ drive })} />
              <Choice id="body_type" text="Body type" options={["sedan", "suv", "pickup", "truck", "coupe", "hatchback", "wagon", "van", "convertible", "mini-van"]} value={car.body_type} onChange={(body_type) => set({ body_type })} />
              <div className="field">
                <label htmlFor="state">State</label>
                <input id="state" maxLength={2} pattern="[a-zA-Z]{2}" value={car.state ?? ""} onChange={(e) => set({ state: e.target.value.toLowerCase() || null })} placeholder="e.g. tx" />
              </div>
            </div>
          </details>
          <button type="submit" disabled={phase.status === "working"}>
            {phase.status === "working" ? "Valuing…" : "Value this car"}
          </button>
        </form>
      </section>
      {phase.status === "working" && <Working started={phase.started} />}
      {phase.status === "error" && (
        <section className="state error" role="alert">
          <h2 ref={heading} tabIndex={-1}>
            Could not value this car
          </h2>
          <p>{phase.error.message}</p>
          {phase.error.details && (
            <ul>
              {phase.error.details.map((d) => (
                <li key={d.field}>
                  <strong>{d.field}</strong>: {d.problem}
                </li>
              ))}
            </ul>
          )}
          {phase.error.requestId && <small>Reference: {phase.error.requestId}</small>}
          {phase.error.transient && <button onClick={(e) => submit(e as unknown as FormEvent)}>Try again</button>}
        </section>
      )}
      {phase.status === "done" && <Result valuation={phase.valuation} heading={heading} onUnauthorized={onUnauthorized} />}
    </>
  );
}

function Choice({ id, text, options, value, onChange }: { id: string; text: string; options: string[]; value?: string | null; onChange: (v: string | null) => void }) {
  return (
    <div className="field">
      <label htmlFor={id}>{text}</label>
      <select id={id} value={value ?? ""} onChange={(e) => onChange(e.target.value || null)}>
        <option value="">not given</option>
        {options.map((o) => <option key={o}>{o}</option>)}
      </select>
    </div>
  );
}

/** Valuations usually take well under a second. Past that, show how long it has been against what is normal. */
function Working({ started }: { started: number }) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 200);
    return () => clearInterval(t);
  }, []);
  const seconds = (now - started) / 1000;
  if (seconds < 0.4) return null;
  return (
    <p role="status" className="state">
      <progress max={1} value={Math.min(seconds / 2, 0.95)} aria-label="Valuing" /> Valuing and explaining… {seconds.toFixed(1)} s
      {seconds > 3 && " (the server is warming up the model; this happens once)"}
    </p>
  );
}

function Result({ valuation: v, heading, onUnauthorized }: { valuation: Valuation; heading: React.RefObject<HTMLHeadingElement | null>; onUnauthorized: () => void }) {
  const verdict = VERDICT[v.applicability.verdict];
  return (
    <section aria-labelledby="result-title" className="card result">
      <h2 id="result-title" ref={heading} tabIndex={-1}>
        {v.estimate ? (
          <>
            About {dollars(v.estimate.value)} <span className="range">({dollars(v.estimate.low)} to {dollars(v.estimate.high)})</span>
          </>
        ) : (
          "No estimate for this car"
        )}
      </h2>
      <p className="hint">
        {v.request.year} {v.request.make} {v.parsed.model_base}
        {v.parsed.trim ? ` ${v.parsed.trim}` : ""}. Prices as of the market in {new Date(v.market_as_of).toLocaleDateString(undefined, { month: "long", year: "numeric" })}
        {v.estimate && `; ${pct(v.estimate.level, 0)} of cars like this should sell inside the range`}.
      </p>
      {v.stale && (
        <div className="banner" role="status">
          ⚠ New listings arrived after this model was trained. It has not been retrained on them yet.
        </div>
      )}
      <div className={`verdict ${verdict.tone}`} role="status">
        <strong>
          <span aria-hidden="true">{verdict.icon}</span> {verdict.title}
        </strong>
        {v.applicability.reasons.length > 0 && (
          <ul>
            {v.applicability.reasons.map((r) => (
              <li key={r.code}>
                {r.message} <span className="effect">{r.effect === "refuse" ? "(refuses an estimate)" : `(range ${r.effect})`}</span>
              </li>
            ))}
          </ul>
        )}
      </div>
      {v.estimate && v.base_value !== null && (
        <>
          <h3>What moved the number</h3>
          <p className="hint">
            Starting from the model's average car ({dollars(v.base_value)}), each factor below moves the price up or down; the biggest come first and together they make
            the estimate.
          </p>
          <div className="waterfall-wrap">
            <Waterfall base={v.base_value} value={v.estimate.value} drivers={v.drivers} />
          </div>
          <table className="drivers">
            <caption>Every factor, largest effect first</caption>
            <thead>
              <tr>
                <th scope="col">Factor</th>
                <th scope="col">This car</th>
                <th scope="col">Effect</th>
                <th scope="col">In dollars</th>
              </tr>
            </thead>
            <tbody>
              {topDrivers(v.drivers).map((d) => (
                <tr key={d.feature}>
                  <th scope="row">{d.feature === "__rest__" ? "Everything else" : label(d.feature)}</th>
                  <td>{d.value}</td>
                  <td>{d.feature === "__rest__" ? "" : `${d.percent >= 0 ? "▲ +" : "▼ "}${d.percent.toFixed(1)}%`}</td>
                  <td>{signed(d.dollars)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {v.baselines && (
            <p className="hint">
              For comparison, the linear baseline says {dollars(v.baselines.linear)} and the same-model-and-year median says {dollars(v.baselines.heuristic)}.
            </p>
          )}
        </>
      )}
      <Comparables valuation={v} onUnauthorized={onUnauthorized} />
    </section>
  );
}

function Comparables({ valuation: v, onUnauthorized }: { valuation: Valuation; onUnauthorized: () => void }) {
  const params = new URLSearchParams({ make: v.request.make, model_base: v.parsed.model_base, year: String(v.request.year), limit: "8" });
  if (v.request.odometer != null) params.set("odometer", String(v.request.odometer));
  const first = useResource<Page<Comparable>>(`/v1/comparables?${params}`);
  // Pages after the first; null until "Show more", so the first page's cursor is read directly, with no lag.
  const [paged, setPaged] = useState<{ items: Comparable[]; cursor: string | null } | null>(null);
  const [loadingMore, setLoadingMore] = useState<"idle" | "loading" | "failed">("idle");
  useEffect(() => setPaged(null), [first.state]);
  const more = paged?.items ?? [];
  const cursor = paged ? paged.cursor : first.state.status === "ready" ? first.state.data.next_cursor : null;

  async function loadMore() {
    if (!cursor) return;
    setLoadingMore("loading");
    try {
      const page = await getJson<Page<Comparable>>(`/v1/comparables?${params}&cursor=${encodeURIComponent(cursor)}`);
      setPaged({ items: [...more, ...page.items], cursor: page.next_cursor });
      setLoadingMore("idle");
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) return onUnauthorized();
      setLoadingMore("failed");
    }
  }
  return (
    <>
      <h3>Comparable listings</h3>
      <Gate r={first.state} what="comparable listings" reload={first.reload} onUnauthorized={onUnauthorized}>
        {(page) =>
          page.items.length === 0 ? (
            <p className="state" role="status">
              No listings of this model within three model years. That is part of why the estimate is less certain.
            </p>
          ) : (
            <>
              <table className="comparables">
                <caption>Real listings of the same model, closest in year and mileage first; asking prices, not sale prices</caption>
                <thead>
                  <tr>
                    <th scope="col">Year</th>
                    <th scope="col">Trim</th>
                    <th scope="col">Mileage</th>
                    <th scope="col">Condition</th>
                    <th scope="col">Where</th>
                    <th scope="col">Asking</th>
                  </tr>
                </thead>
                <tbody>
                  {[...page.items, ...more].map((c) => (
                    <tr key={c.listing_id}>
                      <td>{c.year}</td>
                      <td>{c.trim ?? "—"}</td>
                      <td>{c.odometer == null ? "not given" : `${c.odometer.toLocaleString("en-US")} mi`}</td>
                      <td>{c.condition ?? "not given"}</td>
                      <td>{c.state?.toUpperCase() ?? "—"}</td>
                      <td>{dollars(c.price)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {cursor && (
                <button onClick={loadMore} disabled={loadingMore === "loading"}>
                  {loadingMore === "loading" ? "Loading…" : "Show more"}
                </button>
              )}
              {loadingMore === "failed" && (
                <p role="alert" className="error-text">
                  Could not load more listings. The ones above are still valid. <button className="link" onClick={loadMore}>Try again</button>
                </p>
              )}
            </>
          )
        }
      </Gate>
    </>
  );
}

// ---------------------------------------------------------------- report card

const LEARNERS = [
  ["xgboost", "Gradient boosted trees (served)"],
  ["linear", "Linear baseline, tuned"],
  ["heuristic", "Same model and year median"],
] as const;

function ModelReport({ onUnauthorized }: { onUnauthorized: () => void }) {
  const card = useResource<ModelCard>("/v1/model");
  return (
    <Gate r={card.state} what="the model report" reload={card.reload} onUnauthorized={onUnauthorized}>
      {(m) => (
        <>
          {m.stale && (
            <div className="banner" role="status">
              ⚠ Listings or reference data changed after this model was trained; the numbers below describe the model, not the newest data.
            </div>
          )}
          <section className="card" aria-labelledby="cmp-title">
            <h2 id="cmp-title">Does it beat the baselines?</h2>
            <p className="hint">
              Trained on {m.split.train.n.toLocaleString()} cars first listed {m.split.train.from.slice(0, 10)} to {m.split.train.to.slice(0, 10)}, tested on the{" "}
              {m.split.test.n.toLocaleString()} cars listed after {m.split.test.from.slice(0, 10)}. {m.split.listings_collapsed_into_vehicles.toLocaleString()} reposts of
              the same car were counted once.
            </p>
            <table>
              <caption>Test error: cars listed after everything the models were trained on</caption>
              <thead>
                <tr>
                  <th scope="col">Learner</th>
                  <th scope="col">Typical miss (median)</th>
                  <th scope="col">Average miss ($)</th>
                  <th scope="col">Within 10%</th>
                </tr>
              </thead>
              <tbody>
                {LEARNERS.map(([key, name]) => (
                  <tr key={key}>
                    <th scope="row">{name}</th>
                    <td>{pct(m.metrics.test[key].median_ape)}</td>
                    <td>{dollars(m.metrics.test[key].mae)}</td>
                    <td>{pct(m.metrics.test[key].within_10pct, 0)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            <p>
              Boosted trees vs the linear baseline: typical miss {m.metrics.xgboost_vs_linear.median_ape_improvement >= 0 ? "smaller" : "larger"} by{" "}
              {pct(Math.abs(m.metrics.xgboost_vs_linear.median_ape_improvement))} points (95% interval {pct(m.metrics.xgboost_vs_linear.ci95[0])} to{" "}
              {pct(m.metrics.xgboost_vs_linear.ci95[1])}). Promotion gate: {m.gate.passed ? "✓ passed" : `✗ failed: ${m.gate.reasons.join("; ")}`}.
            </p>
            <p>
              The {pct(m.metrics.interval.level, 0)} range contained the real price for {pct(m.metrics.interval.coverage_test)} of test cars (
              {pct(m.metrics.interval.coverage_test_after_applicability)} after widening for unusual cars).
            </p>
          </section>
          <BandErrors modelId={m.id} onUnauthorized={onUnauthorized} />
          <section className="card" aria-labelledby="ad-title">
            <h2 id="ad-title">Does it know when it does not know?</h2>
            <table>
              <caption>Test cars by applicability verdict</caption>
              <thead>
                <tr>
                  <th scope="col">Verdict</th>
                  <th scope="col">Share of cars</th>
                  <th scope="col">Typical miss</th>
                  <th scope="col">Range coverage</th>
                </tr>
              </thead>
              <tbody>
                {(["in_domain", "widened", "refused"] as const).map((k) => {
                  const r = m.applicability.by_verdict[k];
                  return r ? (
                    <tr key={k}>
                      <th scope="row">
                        <span aria-hidden="true">{VERDICT[k].icon}</span> {k.replace("_", " ")}
                      </th>
                      <td>{pct(r.share)}</td>
                      <td>{pct(r.median_ape)}</td>
                      <td>{k === "refused" ? "no range given" : pct(r.coverage_after_widening)}</td>
                    </tr>
                  ) : null;
                })}
              </tbody>
            </table>
          </section>
          <section className="card" aria-labelledby="st-title">
            <h2 id="st-title">Is the explanation stable over time?</h2>
            <p className="hint">
              Feature importance (mean |SHAP|) recomputed in {m.metrics.stability.folds} rolling time folds. Rank agreement between folds: lowest{" "}
              {m.metrics.stability.rank_correlation_min.toFixed(2)}, average {m.metrics.stability.rank_correlation_mean.toFixed(2)} (1 = identical ranking).
            </p>
            <table>
              <thead>
                <tr>
                  <th scope="col">Feature</th>
                  <th scope="col">Mean |SHAP|</th>
                  <th scope="col">Rank range across folds</th>
                  <th scope="col">Variation</th>
                </tr>
              </thead>
              <tbody>
                {Object.entries(m.metrics.stability.features)
                  .slice(0, 12)
                  .map(([f, s]) => (
                    <tr key={f}>
                      <th scope="row">{label(f)}</th>
                      <td>{s.mean_abs_shap.toFixed(3)}</td>
                      <td>
                        {s.best_rank}–{s.worst_rank}
                      </td>
                      <td>{pct(s.cv, 0)}</td>
                    </tr>
                  ))}
              </tbody>
            </table>
          </section>
          <section className="card" aria-labelledby="dr-title">
            <h2 id="dr-title">Has the market moved?</h2>
            {m.latest_drift_check ? (
              <p className={m.latest_drift_check.degraded ? "verdict bad" : "verdict ok"}>
                <span aria-hidden="true">{m.latest_drift_check.degraded ? "⚠" : "✓"}</span> Checked {new Date(m.latest_drift_check.checked_at).toLocaleString()} on{" "}
                {m.latest_drift_check.n.toLocaleString()} cars listed after the model's data:{" "}
                {m.latest_drift_check.median_ape === null
                  ? "too few to judge."
                  : `typical miss ${pct(m.latest_drift_check.median_ape)} vs ${pct(m.latest_drift_check.reference_median_ape)} at test, asking prices ${pct(Math.abs(m.latest_drift_check.bias ?? 0))} ${(m.latest_drift_check.bias ?? 0) <= 0 ? "above" : "below"} the model. ${m.latest_drift_check.degraded ? "Retraining was triggered." : "No action needed."}`}
              </p>
            ) : (
              <p className="state">No drift check has run against this model yet.</p>
            )}
          </section>
        </>
      )}
    </Gate>
  );
}

function BandErrors({ modelId, onUnauthorized }: { modelId: string; onUnauthorized: () => void }) {
  const errors = useResource<BandError[]>(`/v1/models/${modelId}/errors`);
  return (
    <section className="card" aria-labelledby="band-title">
      <h2 id="band-title">Where does it miss?</h2>
      <Gate r={errors.state} what="error by band" reload={errors.reload} onUnauthorized={onUnauthorized}>
        {(rows) => (
          <>
            {(["price_band", "age_band"] as const).map((dim) => {
              const bands = [...new Map(rows.filter((r) => r.dimension === dim).map((r) => [r.band, r.band_order])).entries()].sort((a, b) => a[1] - b[1]);
              const cell = (learner: string, band: string) => rows.find((r) => r.dimension === dim && r.learner === learner && r.band === band);
              return (
                <table key={dim}>
                  <caption>Typical miss by {dim === "price_band" ? "actual price" : "age"}, with average miss in dollars (95% interval)</caption>
                  <thead>
                    <tr>
                      <th scope="col">{dim === "price_band" ? "Price" : "Age"}</th>
                      <th scope="col">Cars</th>
                      {LEARNERS.map(([k, n]) => (
                        <th scope="col" key={k}>
                          {n}
                        </th>
                      ))}
                      <th scope="col">Range coverage</th>
                    </tr>
                  </thead>
                  <tbody>
                    {bands.map(([band]) => (
                      <tr key={band}>
                        <th scope="row">{band}</th>
                        <td>{cell("xgboost", band)?.n.toLocaleString()}</td>
                        {LEARNERS.map(([k]) => {
                          const c = cell(k, band);
                          return (
                            <td key={k}>
                              {c ? (
                                <>
                                  {pct(c.median_ape)}
                                  <small>
                                    {" "}
                                    {dollars(c.mae)} ({dollars(c.mae_ci_low)}–{dollars(c.mae_ci_high)})
                                  </small>
                                </>
                              ) : (
                                "—"
                              )}
                            </td>
                          );
                        })}
                        <td>{cell("xgboost", band)?.interval_coverage != null ? pct(cell("xgboost", band)!.interval_coverage!) : "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              );
            })}
          </>
        )}
      </Gate>
    </section>
  );
}
