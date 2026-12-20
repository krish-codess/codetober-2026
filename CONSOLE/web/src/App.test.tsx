import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { vi } from "vitest";
import type { Card, ChangeDetail } from "./api";
import { App, parseRoute } from "./App";
import { amount, percent } from "./format";
import { tuning } from "./useResource";

const ME = { id: 2, name: "owner", display_name: "Growth analytics", role: "owner" };

function card(over: Partial<Card> = {}): Card {
  return {
    name: "shop_orders",
    title: "Orders",
    description: "Daily orders.",
    unit: "orders",
    grain: "day",
    owner: { name: "owner", display_name: "Growth analytics" },
    target: { kind: "at_least", value: 45000, met: false },
    higher_is_better: true,
    freshness: { latest_period: "2026-10-21", age_hours: 8, allowed_hours: 48, stale: false },
    latest: { period: "2026-10-21", value: 44000, expected: 46000, partial: false, significant: false },
    previous: null,
    trend: [
      { period: "2026-10-20", value: 43000, expected: 46000, partial: false, significant: true },
      { period: "2026-10-21", value: 44000, expected: 46000, partial: false, significant: false },
    ],
    annotations: [],
    latest_change: { id: 7, period: "2026-10-20", actual: 43000, expected: 46000, relative: -0.065, z: -7.8, p_adjusted: 0.0001, headline: "−6.5% vs expected, mostly na-east" },
    can_annotate: true,
    ...over,
  };
}

const DETAIL: ChangeDetail = {
  id: 7,
  period: "2026-10-20",
  actual: 43000,
  expected: 46000,
  relative: -0.065,
  z: -7.8,
  p_adjusted: 0.0001,
  p_value: 0.00001,
  headline: "−6.5% vs expected, mostly na-east",
  metric: "shop_orders",
  metric_title: "Orders",
  unit: "orders",
  grain: "day",
  significant: true,
  narrative: "Orders were 43K orders on Tue 20 Oct 2026, 6.5% below the 46K orders expected.",
  attribution: [
    {
      dimension: "region",
      concentration: 0.9,
      is_driver: true,
      segments: [
        { segment: "na-east", actual: 7000, expected: 9800, delta: -2800, share: 0.93, relative: -0.29, z: -11.9 },
        { segment: "apac", actual: 8200, expected: 8400, delta: -200, share: 0.07, relative: -0.02, z: -0.4 },
      ],
    },
    { dimension: "channel", concentration: 0.45, is_driver: false, segments: [{ segment: "web", actual: 19000, expected: 20350, delta: -1350, share: 0.45, relative: -0.07, z: -2 }] },
  ],
  annotations: [],
  can_annotate: true,
};

type Handler = (url: string, init?: RequestInit) => { status: number; body?: unknown } | Promise<{ status: number; body?: unknown }>;

function serve(handler: Handler) {
  return vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const { status, body } = await handler(String(input), init);
    return new Response(status === 204 ? null : JSON.stringify(body ?? {}), { status, headers: { "content-type": "application/json" } });
  });
}

const routes =
  (extra: Record<string, unknown> = {}): Handler =>
  (url) => {
    if (url === "/v1/me") return { status: 200, body: ME };
    if (url === "/v1/metrics") return { status: 200, body: [card()] };
    if (url.startsWith("/v1/changes/7")) return { status: 200, body: DETAIL };
    if (url.startsWith("/v1/annotations")) return { status: 200, body: { items: [], next_cursor: null } };
    for (const [prefix, body] of Object.entries(extra)) if (url.startsWith(prefix)) return { status: 200, body };
    return { status: 404, body: { error: { code: "not_found", message: "no route in test" } } };
  };

function signedIn() {
  sessionStorage.setItem("whymoved-token", "t");
}

beforeEach(() => {
  window.location.hash = "";
  tuning.retryDelays = [1, 1];
});

test("routes come from the hash and ignore anything malformed", () => {
  expect(parseRoute("#/metric/shop_orders")).toEqual({ view: "metric", name: "shop_orders" });
  expect(parseRoute("#/change/42")).toEqual({ view: "change", id: 42 });
  expect(parseRoute("#/change/abc")).toEqual({ view: "overview" });
  expect(parseRoute("#/metric/DROP TABLE")).toEqual({ view: "overview" });
});

test("formatting matches the server's narratives", () => {
  expect(amount(412_300_000, "views")).toBe("412M views");
  expect(amount(-4090, "orders", true)).toBe("−4.09K orders");
  expect(amount(1_234_000, "USD")).toBe("$1.23M");
  expect(percent(-0.066)).toBe("−6.6%");
  expect(percent(0.29, false)).toBe("29%");
});

test("signing in shows every card with freshness, ownership, target and the latest change", async () => {
  serve(routes());
  render(<App />);
  await userEvent.type(screen.getByLabelText("Access token"), "dev-owner-token");
  await userEvent.click(screen.getByRole("button", { name: "Open console" }));
  const article = await screen.findByRole("article", { name: "Orders" });
  const c = within(article);
  expect(c.getByText(/✓ Fresh/)).toBeInTheDocument();
  expect(c.getByText("Owner: Growth analytics")).toBeInTheDocument();
  expect(c.getByText(/✗ Misses target of at least 45K orders/)).toBeInTheDocument();
  expect(c.getByRole("link", { name: /▼ Tue 20 Oct 2026: −6.5% vs expected, mostly na-east/ })).toHaveAttribute("href", "#/change/7");
  expect(sessionStorage.getItem("whymoved-token")).toBe("dev-owner-token");
});

test("a stale metric and a partial latest period say so in words, not just colour", async () => {
  signedIn();
  serve(routes({ "/v1/metrics": [] }));
  vi.restoreAllMocks();
  serve((url) =>
    url === "/v1/metrics"
      ? {
          status: 200,
          body: [
            card({
              freshness: { latest_period: "2026-08-01", age_hours: 1900, allowed_hours: 48, stale: true },
              latest: { period: "2026-08-01", value: 1, expected: null, partial: true, significant: false },
            }),
          ],
        }
      : routes()(url),
  );
  render(<App />);
  const article = await screen.findByRole("article", { name: "Orders" });
  expect(within(article).getByText("⚠ Stale: 79 days old")).toBeInTheDocument();
  expect(within(article).getByText("◌ Latest day still partial")).toBeInTheDocument();
});

test("a metric with no data yet is an explicit empty state", async () => {
  signedIn();
  serve((url) => (url === "/v1/metrics" ? { status: 200, body: [card({ latest: null, trend: [], latest_change: null, freshness: { latest_period: null, age_hours: null, allowed_hours: 48, stale: true } })] } : routes()(url)));
  render(<App />);
  expect(await screen.findByText("No data has been loaded for this metric yet.")).toBeInTheDocument();
  expect(screen.getByText("✗ No data")).toBeInTheDocument();
});

test("transient failures are retried with visible progress, then offered back with the request id", async () => {
  signedIn();
  let calls = 0;
  serve((url) => {
    if (url !== "/v1/metrics") return routes()(url);
    calls++;
    return { status: 503, body: { error: { code: "database_unavailable", message: "The database cannot be reached right now.", request_id: "req-123" } } };
  });
  render(<App />);
  const alert = await screen.findByRole("alert");
  expect(calls).toBe(3);
  expect(alert).toHaveTextContent("Could not load metrics.");
  expect(alert).toHaveTextContent("Reference: req-123");
  expect(within(alert).getByRole("button", { name: "Try again" })).toBeInTheDocument();
});

test("a token the server rejects signs out and explains why", async () => {
  signedIn();
  serve(() => ({ status: 401, body: { error: { code: "unauthorized", message: "Send a valid token" } } }));
  render(<App />);
  expect(await screen.findByText("That token was not accepted. Check it and try again.")).toBeInTheDocument();
  expect(sessionStorage.getItem("whymoved-token")).toBeNull();
});

test("the drill-down shows the narrative, marks the explaining dimension, and tabulates every segment", async () => {
  signedIn();
  serve(routes());
  window.location.hash = "#/change/7";
  render(<App />);
  expect(await screen.findByRole("heading", { level: 1, name: "Orders, Tue 20 Oct 2026" })).toBeInTheDocument();
  expect(screen.getByText(/6.5% below the 46K orders expected/)).toBeInTheDocument();
  expect(screen.getByRole("heading", { name: /By region ★ Best explanation/ })).toBeInTheDocument();
  const row = screen.getByRole("row", { name: /na-east/ });
  expect(row).toHaveTextContent("▼ −2.8K orders (−29%)");
  expect(row).toHaveTextContent("+93%");
  expect(row).toHaveTextContent("yes (z -11.9)");
  expect(screen.getByLabelText("From")).toHaveValue("2026-10-20"); // the annotation form starts on this period
});

test("navigating moves focus to the new page's heading", async () => {
  signedIn();
  serve(routes());
  render(<App />);
  await screen.findByRole("article", { name: "Orders" });
  await act(async () => {
    window.location.hash = "#/change/7";
    window.dispatchEvent(new HashChangeEvent("hashchange"));
  });
  const h1 = await screen.findByRole("heading", { level: 1, name: "Orders, Tue 20 Oct 2026" });
  await waitFor(() => expect(h1).toHaveFocus());
});

test("annotating sends one idempotency key per submission and refreshes what showed the old annotations", async () => {
  signedIn();
  const posts: { key: string; body: unknown }[] = [];
  let annotationReads = 0;
  let fail = true;
  serve((url, init) => {
    if (url === "/v1/annotations" && init?.method === "POST") {
      posts.push({ key: (init.headers as Record<string, string>)["Idempotency-Key"], body: JSON.parse(String(init.body)) });
      if (fail) {
        fail = false;
        return { status: 503, body: { error: { code: "database_unavailable", message: "The database cannot be reached right now." } } };
      }
      return { status: 201, body: {} };
    }
    if (url.startsWith("/v1/annotations?")) annotationReads++;
    return routes()(url);
  });
  window.location.hash = "#/change/7";
  render(<App />);
  await userEvent.type(await screen.findByLabelText("What happened"), "Storm closed the warehouses");
  await userEvent.selectOptions(screen.getByLabelText("Is the movement real?"), "real_change");
  await userEvent.click(screen.getByRole("button", { name: "Add annotation" }));
  expect(await screen.findByText("The database cannot be reached right now.")).toHaveFocus();
  await userEvent.click(screen.getByRole("button", { name: "Add annotation" }));
  expect(await screen.findByText(/Saved\. It now appears/)).toBeInTheDocument();
  expect(posts).toHaveLength(2);
  expect(posts[0].key).toBe(posts[1].key); // the retry cannot create a second annotation
  expect(posts[1].body).toEqual({ metric: "shop_orders", starts_on: "2026-10-20", ends_on: "2026-10-20", title: "Storm closed the warehouses", note: "", kind: "real_change" });
  await waitFor(() => expect(annotationReads).toBeGreaterThanOrEqual(2));
});

test("validation problems from the server are attached to their field", async () => {
  signedIn();
  serve((url, init) =>
    url === "/v1/annotations" && init?.method === "POST"
      ? { status: 422, body: { error: { code: "invalid_request", message: "The request did not match the schema; see details.", details: [{ field: "body.title", problem: "title must not be blank" }] } } }
      : routes()(url),
  );
  window.location.hash = "#/change/7";
  render(<App />);
  await userEvent.type(await screen.findByLabelText("What happened"), "   x");
  await userEvent.click(screen.getByRole("button", { name: "Add annotation" }));
  expect(await screen.findByText("title must not be blank")).toBeInTheDocument();
  expect(screen.getByLabelText("What happened")).toHaveAttribute("aria-invalid", "true");
});

test("viewers are told who can annotate instead of being shown a form", async () => {
  signedIn();
  serve((url) => (url.startsWith("/v1/changes/7") ? { status: 200, body: { ...DETAIL, can_annotate: false } } : routes()(url)));
  window.location.hash = "#/change/7";
  render(<App />);
  expect(await screen.findByText(/Only the metric's owner, who owns this metric, or an admin can annotate it/)).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Add annotation" })).toBeNull();
});

test("the change feed pages with the server's cursor", async () => {
  signedIn();
  const item = (id: number, p: string) => ({ ...DETAIL, id, period: p, headline: `change ${id}` });
  serve((url) => {
    if (url.startsWith("/v1/metrics/shop_orders/changes?limit=10&cursor=abc")) return { status: 200, body: { items: [item(1, "2025-01-01")], next_cursor: null } };
    if (url.startsWith("/v1/metrics/shop_orders/changes")) return { status: 200, body: { items: [item(7, "2026-10-20")], next_cursor: "abc" } };
    if (url.startsWith("/v1/metrics/shop_orders?")) return { status: 200, body: card() };
    return routes()(url);
  });
  window.location.hash = "#/metric/shop_orders";
  render(<App />);
  expect(await screen.findByText("change 7")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Show older changes" }));
  expect(await screen.findByText("change 1")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Show older changes" })).toBeNull();
});

test("briefings show delivery status in words and open to the text that was sent", async () => {
  signedIn();
  serve((url) => {
    if (url === "/v1/briefings?limit=10")
      return {
        status: 200,
        body: {
          items: [
            { id: 3, for_date: "2026-10-22", status: "failed", subject: "What moved", recipients: 2, attempts: 2, sent_at: null, last_error: "ConnectionRefusedError" },
          ],
          next_cursor: null,
        },
      };
    if (url === "/v1/briefings/3") return { status: 200, body: { id: 3, body_text: "What moved, week to 21 Oct 2026" } };
    return routes()(url);
  });
  window.location.hash = "#/briefings";
  render(<App />);
  expect(await screen.findByText("✗ Failed after 2 attempts")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: /What moved/ }));
  expect(await screen.findByText("What moved, week to 21 Oct 2026")).toBeInTheDocument();
});
