import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { vi } from "vitest";
import { App, tuning } from "./App";
import type { Client, ClientPage, Overview } from "./api";

const overview: Overview = {
  generated_at_ms: Date.now(),
  clients: { total: 2000, idle: 1990, waiting: 3, active: 7 },
  server_sockets: 10,
  multiplexing_ratio: 200,
  default_max_lag_ms: 1000,
  backends: [
    { name: "primary", address: "primary:5432", role: "primary", up: true, staleness_ms: null, last_error: null, pool_size: 4, in_use: 2, idle: 2, waiters: 0, checkouts: 900, connections_opened: 4, connections_closed: 0, reuse_ratio: 225 },
    { name: "replica2", address: "replica2:5432", role: "replica", up: false, staleness_ms: 3100, last_error: "connection refused", pool_size: 3, in_use: 0, idle: 0, waiters: 0, checkouts: 10, connections_opened: 3, connections_closed: 3, reuse_ratio: 3.3 },
  ],
  routing: {
    replica_reads: 600,
    primary_read_fallbacks: 100,
    primary: 300,
    replica_share: 0.6,
    lag_rejections_too_stale: 100,
    lag_rejections_no_replica: 0,
    retries_read_only_replica: 1,
    retries_backend_lost: 2,
    retries_checkout_failed: 0,
  },
};

const client = (id: number): Client => ({
  id,
  user: "app",
  application_name: "shop-api",
  peer: "10.0.0.5:51234",
  connected_at_ms: Date.now() - 60_000,
  phase: "idle",
  backend: null,
  phase_since_ms: Date.now() - 5_000,
  max_lag_ms: 1000,
  last_statement: "select email from app.accounts where id = ?",
  statements: 12,
  transactions: 4,
  replica_routes: 8,
  primary_routes: 4,
  lag_fallbacks: 0,
  retries: 0,
  errors: 0,
  prepared_statements: 1,
});

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

/** Route fetches by path; each handler sees the URL and the init. */
function serve(routes: Record<string, (url: string, init?: RequestInit) => Response>) {
  return vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const url = String(input);
    const key = Object.keys(routes).find((k) => url.startsWith(k));
    if (!key) throw new Error(`unexpected fetch ${url}`);
    return routes[key](url, init);
  });
}

beforeEach(() => {
  sessionStorage.clear();
  tuning.pollMs = 60_000;
});

test("asks for a token, then shows sockets, the multiplexing ratio, backend health and lag", async () => {
  const fetch = serve({ "/api/v1/overview": () => json(overview), "/api/v1/clients": () => json({ items: [], next_cursor: null }) });
  render(<App />);
  await userEvent.type(screen.getByLabelText("Admin API token"), "viewer-token");
  await userEvent.click(screen.getByRole("button", { name: "Sign in" }));

  expect(await screen.findByText("200")).toBeInTheDocument(); // clients per socket
  expect(screen.getByText("60.0%")).toBeInTheDocument();
  const replica = screen.getByRole("row", { name: /replica2/ });
  expect(within(replica).getByText("down")).toBeInTheDocument();
  expect(within(replica).getByText("connection refused")).toBeInTheDocument();
  expect(within(replica).getByText("over default 1,000 ms")).toBeInTheDocument();
  expect(await screen.findByText("No clients connected right now.")).toBeInTheDocument();
  expect(fetch.mock.calls[0][1]?.headers).toMatchObject({ Authorization: "Bearer viewer-token" });
});

test("a rejected token signs out", async () => {
  sessionStorage.setItem("tensock-token", "old");
  serve({ "/api/v1/": () => json({ error: { code: "unauthorized", message: "send Authorization" } }, 401) });
  render(<App />);
  expect(await screen.findByLabelText("Admin API token")).toBeInTheDocument();
  expect(sessionStorage.getItem("tensock-token")).toBeNull();
});

test("keeps the last overview on screen, marked stale, when a poll fails", async () => {
  sessionStorage.setItem("tensock-token", "t");
  tuning.pollMs = 20;
  let calls = 0;
  serve({
    "/api/v1/overview": () => (++calls === 1 ? json(overview) : json({ error: { code: "internal", message: "boom" } }, 503)),
    "/api/v1/clients": () => json({ items: [], next_cursor: null }),
  });
  render(<App />);
  expect(await screen.findByText("200")).toBeInTheDocument();
  expect(await screen.findByRole("status")).toHaveTextContent(/Showing data from .* ago: boom/);
  expect(screen.getByText("200")).toBeInTheDocument();
});

test("pages clients with the cursor and filters by phase", async () => {
  sessionStorage.setItem("tensock-token", "t");
  const seen: string[] = [];
  serve({
    "/api/v1/overview": () => json(overview),
    "/api/v1/clients": (url) => {
      seen.push(url);
      const page: ClientPage = url.includes("after=2") ? { items: [client(3)], next_cursor: null } : { items: [client(1), client(2)], next_cursor: 2 };
      return json(page);
    },
  });
  render(<App />);
  await screen.findByRole("button", { name: "Inspect client 2" });
  await userEvent.click(screen.getByRole("button", { name: "Load more" }));
  expect(await screen.findByRole("button", { name: "Inspect client 3" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Inspect client 1" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();

  await userEvent.selectOptions(screen.getByLabelText("Phase"), "active");
  await waitFor(() => expect(seen.at(-1)).toBe("/api/v1/clients?limit=50&phase=active"));
});

test("disconnecting with the viewer token explains that the admin token is needed", async () => {
  sessionStorage.setItem("tensock-token", "viewer");
  const posts: string[] = [];
  serve({
    "/api/v1/overview": () => json(overview),
    "/api/v1/clients/7/terminate": (url) => (posts.push(url), json({ error: { code: "forbidden", message: "this action needs the admin token" } }, 403)),
    "/api/v1/clients/7": () => json({ ...client(7), phase: "active", backend: "primary" }),
    "/api/v1/clients": () => json({ items: [client(7)], next_cursor: null }),
  });
  render(<App />);
  await userEvent.click(await screen.findByRole("button", { name: "Inspect client 7" }));
  expect(await screen.findByRole("heading", { name: "Client 7" })).toHaveFocus();
  await userEvent.click(await screen.findByRole("button", { name: "Disconnect client" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Disconnecting needs the admin token");
  expect(posts).toHaveLength(1);
});
