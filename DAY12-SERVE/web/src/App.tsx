import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, type Client, type Overview, type Phase, getClient, getOverview, getToken, listClients, setToken, terminateClient } from "./api";

export const tuning = { pollMs: 2000 };

const fmt = (n: number | null, digits = 0) => (n === null ? "–" : n.toLocaleString(undefined, { maximumFractionDigits: digits }));
const pct = (n: number | null) => (n === null ? "–" : `${(n * 100).toFixed(1)}%`);
const ago = (ms: number) => {
  const s = Math.max(0, Math.round((Date.now() - ms) / 1000));
  return s < 60 ? `${s}s` : s < 3600 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
};

export function App() {
  const [token, setTokenState] = useState(getToken());
  const signOut = useCallback(() => {
    setToken("");
    setTokenState("");
  }, []);
  if (!token) return <SignIn onSignIn={(t) => (setToken(t), setTokenState(t))} />;
  return (
    <main className="app">
      <header className="top">
        <div>
          <h1>tensock</h1>
          <p className="tagline">Many clients, ten server sockets: pools, replica lag and routing, live.</p>
        </div>
        <button onClick={signOut}>Sign out</button>
      </header>
      <OverviewPanel onUnauthorized={signOut} />
      <ClientsPanel onUnauthorized={signOut} />
    </main>
  );
}

function SignIn({ onSignIn }: { onSignIn: (token: string) => void }) {
  const [value, setValue] = useState("");
  return (
    <main className="app">
      <h1>tensock</h1>
      <form
        className="panel signin"
        onSubmit={(e) => {
          e.preventDefault();
          if (value.trim()) onSignIn(value.trim());
        }}
      >
        <label htmlFor="token">Admin API token</label>
        <p className="muted small">The viewer token can watch; only the admin token can disconnect clients. It is kept for this tab only.</p>
        <div className="row">
          <input id="token" type="password" autoComplete="off" value={value} onChange={(e) => setValue(e.target.value)} />
          <button type="submit">Sign in</button>
        </div>
      </form>
    </main>
  );
}

function OverviewPanel({ onUnauthorized }: { onUnauthorized: () => void }) {
  const [data, setData] = useState<Overview | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let cancelled = false;
    const tick = async () => {
      try {
        const o = await getOverview();
        if (!cancelled) (setData(o), setError(null));
      } catch (e) {
        if (cancelled) return;
        if (e instanceof ApiError && e.status === 401) return onUnauthorized();
        setError(e instanceof Error ? e.message : "Something went wrong.");
      }
    };
    tick();
    const timer = setInterval(tick, tuning.pollMs);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [onUnauthorized]);

  if (!data) return <section className={`panel ${error ? "error" : ""}`} aria-live="polite">{error ?? "Loading the overview…"}</section>;
  const r = data.routing;
  return (
    <section aria-labelledby="overview-h">
      <h2 id="overview-h">Overview</h2>
      {error && (
        <p className="warning" role="status">
          Showing data from {ago(data.generated_at_ms)} ago: {error}
        </p>
      )}
      <div className="tiles">
        <Tile label="Clients connected" value={fmt(data.clients.total)} sub={`${fmt(data.clients.active)} active · ${fmt(data.clients.waiting)} waiting · ${fmt(data.clients.idle)} idle`} />
        <Tile label="Server sockets" value={fmt(data.server_sockets)} sub="configured across all backends" />
        <Tile label="Clients per socket" value={fmt(data.multiplexing_ratio, 1)} sub="multiplexing ratio" />
        <Tile label="Reads on replicas" value={pct(r.replica_share)} sub={`of ${fmt(r.replica_reads + r.primary_read_fallbacks + r.primary)} routed transactions`} />
      </div>
      <h3>Backends</h3>
      <div className="scroll">
        <table>
          <thead>
            <tr>
              <th scope="col">Backend</th>
              <th scope="col">Role</th>
              <th scope="col">State</th>
              <th scope="col">Staleness</th>
              <th scope="col">In use / pool</th>
              <th scope="col">Waiting</th>
              <th scope="col">Transactions</th>
              <th scope="col">Per connection</th>
            </tr>
          </thead>
          <tbody>
            {data.backends.map((b) => (
              <tr key={b.name}>
                <th scope="row">
                  {b.name}
                  <div className="muted small">{b.address}</div>
                </th>
                <td>{b.role}</td>
                <td>
                  <span className={`badge ${b.up ? "up" : "down"}`}>{b.up ? "up" : "down"}</span>
                  {b.last_error && !b.up && <div className="small err">{b.last_error}</div>}
                </td>
                <td>
                  {b.role === "primary" ? "–" : b.staleness_ms === null ? "unknown" : `${fmt(b.staleness_ms)} ms`}
                  {b.role === "replica" && b.staleness_ms !== null && b.staleness_ms > data.default_max_lag_ms && <div className="small muted">over default {fmt(data.default_max_lag_ms)} ms</div>}
                </td>
                <td>
                  <meter min={0} max={b.pool_size} value={b.in_use} aria-label={`${b.name} sockets in use`} /> {b.in_use} / {b.pool_size}
                </td>
                <td>{fmt(b.waiters)}</td>
                <td>{fmt(b.checkouts)}</td>
                <td title="transactions served per server connection opened">{fmt(b.reuse_ratio, 1)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <details className="panel">
        <summary>Routing and retries</summary>
        <dl className="counters">
          <dt>Reads served by a replica</dt>
          <dd>{fmt(r.replica_reads)}</dd>
          <dt>Reads sent to the primary instead</dt>
          <dd>{fmt(r.primary_read_fallbacks)}</dd>
          <dt>Writes and transactions on the primary</dt>
          <dd>{fmt(r.primary)}</dd>
          <dt>Replica too stale for the client</dt>
          <dd>{fmt(r.lag_rejections_too_stale)}</dd>
          <dt>No replica up</dt>
          <dd>{fmt(r.lag_rejections_no_replica)}</dd>
          <dt>Retried: read wrote on a replica</dt>
          <dd>{fmt(r.retries_read_only_replica)}</dd>
          <dt>Retried: server connection lost</dt>
          <dd>{fmt(r.retries_backend_lost)}</dd>
          <dt>Retried: checkout failed</dt>
          <dd>{fmt(r.retries_checkout_failed)}</dd>
        </dl>
      </details>
    </section>
  );
}

function Tile({ label, value, sub }: { label: string; value: string; sub: string }) {
  return (
    <div className="tile">
      <div className="muted small">{label}</div>
      <div className="tile-value">{value}</div>
      <div className="muted small">{sub}</div>
    </div>
  );
}

function ClientsPanel({ onUnauthorized }: { onUnauthorized: () => void }) {
  const [phase, setPhase] = useState<Phase | "">("");
  const [items, setItems] = useState<Client[]>([]);
  const [cursor, setCursor] = useState<number | null>(null);
  const [state, setState] = useState<"loading" | "ready" | "error">("loading");
  const [error, setError] = useState("");
  const [selected, setSelected] = useState<number | null>(null);
  const generation = useRef(0);

  const load = useCallback(
    async (after: number) => {
      const mine = ++generation.current; // a newer filter or refresh wins over a slower older one
      setState("loading");
      try {
        const page = await listClients(after, phase);
        if (mine !== generation.current) return;
        setItems((prev) => (after ? [...prev, ...page.items] : page.items));
        setCursor(page.next_cursor);
        setState("ready");
      } catch (e) {
        if (mine !== generation.current) return;
        if (e instanceof ApiError && e.status === 401) return onUnauthorized();
        setError(e instanceof Error ? e.message : "Something went wrong.");
        setState("error");
      }
    },
    [phase, onUnauthorized],
  );
  useEffect(() => {
    load(0);
  }, [load]);

  return (
    <section aria-labelledby="clients-h">
      <h2 id="clients-h">Clients</h2>
      <div className="row">
        <label htmlFor="phase">Phase</label>
        <select id="phase" value={phase} onChange={(e) => setPhase(e.target.value as Phase | "")}>
          <option value="">All</option>
          <option value="active">Active (in a transaction)</option>
          <option value="waiting">Waiting for a socket</option>
          <option value="idle">Idle</option>
        </select>
        <button onClick={() => load(0)}>Refresh</button>
      </div>
      {state === "error" && (
        <p className="panel error" role="alert">
          {error} <button onClick={() => load(0)}>Try again</button>
        </p>
      )}
      {state === "ready" && items.length === 0 && <p className="panel muted">No clients {phase ? `in phase “${phase}”` : "connected"} right now.</p>}
      {items.length > 0 && (
        <div className="scroll">
          <table>
            <thead>
              <tr>
                <th scope="col">Id</th>
                <th scope="col">User / application</th>
                <th scope="col">Phase</th>
                <th scope="col">Backend</th>
                <th scope="col">Statements</th>
                <th scope="col">Last statement</th>
              </tr>
            </thead>
            <tbody>
              {items.map((c) => (
                <tr key={c.id} className={selected === c.id ? "target" : undefined}>
                  <td>
                    <button className="link" onClick={() => setSelected(c.id)} aria-label={`Inspect client ${c.id}`}>
                      {c.id}
                    </button>
                  </td>
                  <td>
                    {c.user}
                    <div className="muted small">{c.application_name || "–"}</div>
                  </td>
                  <td>
                    <span className={`badge ${c.phase}`}>{c.phase}</span> <span className="muted small">{ago(c.phase_since_ms)}</span>
                  </td>
                  <td>{c.backend ?? "–"}</td>
                  <td>{fmt(c.statements)}</td>
                  <td>
                    <code className="stmt">{c.last_statement ?? "–"}</code>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {state === "loading" && <p className="muted" aria-live="polite">Loading clients…</p>}
      {cursor !== null && state === "ready" && <button onClick={() => load(cursor)}>Load more</button>}
      {selected !== null && <ClientDetail key={selected} id={selected} onClose={() => setSelected(null)} onGone={() => load(0)} onUnauthorized={onUnauthorized} />}
    </section>
  );
}

function ClientDetail({ id, onClose, onGone, onUnauthorized }: { id: number; onClose: () => void; onGone: () => void; onUnauthorized: () => void }) {
  const [client, setClient] = useState<Client | null>(null);
  const [message, setMessage] = useState<{ kind: "error" | "ok"; text: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const heading = useRef<HTMLHeadingElement>(null);

  useEffect(() => {
    getClient(id)
      .then(setClient)
      .catch((e) => {
        if (e instanceof ApiError && e.status === 401) return onUnauthorized();
        setMessage({ kind: "error", text: e.message });
      });
  }, [id, onUnauthorized]);
  useEffect(() => heading.current?.focus(), []);

  const terminate = async () => {
    setBusy(true);
    try {
      const r = await terminateClient(id);
      setMessage({ kind: "ok", text: r.status === "terminating" ? `Client ${id} is being disconnected.` : `Client ${id} had already disconnected.` });
      onGone();
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) return onUnauthorized();
      setMessage({ kind: "error", text: e instanceof ApiError && e.status === 403 ? "Disconnecting needs the admin token; you are signed in with the viewer token." : (e as Error).message });
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="panel detail" aria-labelledby="detail-h">
      <div className="row between">
        <h3 id="detail-h" tabIndex={-1} ref={heading}>
          Client {id}
        </h3>
        <button onClick={onClose}>Close</button>
      </div>
      {message && (
        <p className={message.kind === "error" ? "panel error" : "ok"} role={message.kind === "error" ? "alert" : "status"}>
          {message.text}
        </p>
      )}
      {client && (
        <>
          <dl className="counters">
            <dt>Peer</dt>
            <dd>{client.peer}</dd>
            <dt>Connected</dt>
            <dd>{ago(client.connected_at_ms)} ago</dd>
            <dt>Accepted staleness</dt>
            <dd>{fmt(client.max_lag_ms)} ms</dd>
            <dt>Transactions</dt>
            <dd>{fmt(client.transactions)}</dd>
            <dt>Routed to replica / primary</dt>
            <dd>
              {fmt(client.replica_routes)} / {fmt(client.primary_routes)}
            </dd>
            <dt>Lag fallbacks</dt>
            <dd>{fmt(client.lag_fallbacks)}</dd>
            <dt>Retries / errors</dt>
            <dd>
              {fmt(client.retries)} / {fmt(client.errors)}
            </dd>
            <dt>Prepared statements</dt>
            <dd>{fmt(client.prepared_statements)}</dd>
          </dl>
          <p className="muted small">Literals in statements are replaced by “?” before they leave the proxy.</p>
          <button className="danger" onClick={terminate} disabled={busy}>
            {busy ? "Disconnecting…" : "Disconnect client"}
          </button>
        </>
      )}
    </section>
  );
}
