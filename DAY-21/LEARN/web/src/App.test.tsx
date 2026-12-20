import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";
import type { BandError, Comparable, ModelCard, Valuation } from "./api";
import { tuning } from "./useResource";
import { topDrivers } from "./Waterfall";

// ---- a small, fixed world

const valuation = (extra: Partial<Valuation> = {}): Valuation => ({
  id: "val-1",
  model_id: "model-1",
  created_at: "2026-10-21T10:00:00+00:00",
  market_as_of: "2021-05-04",
  request: { make: "toyota", model: "camry xle", year: 2016, odometer: 70000, condition: "good" },
  parsed: { model_base: "camry", trim: "xle", spec_matched: true },
  applicability: { verdict: "in_domain", interval_widened_by: 1, reasons: [] },
  estimate: { value: 16900, low: 13600, high: 22000, level: 0.8 },
  base_value: 16600,
  drivers: [
    { feature: "age_years", value: "5.6 years", log_effect: -0.12, percent: -11.3, dollars: -1876 },
    { feature: "model", value: "toyota camry", log_effect: 0.09, percent: 9.4, dollars: 1384 },
    { feature: "odometer", value: "70,000 miles", log_effect: 0.04, percent: 4.1, dollars: 650 },
    { feature: "condition_rank", value: "good", log_effect: 0.01, percent: 1.0, dollars: 142 },
  ],
  baselines: { linear: 15800, heuristic: 17000 },
  stale: false,
  ...extra,
});
const comparable = (i: number): Comparable => ({
  listing_id: `L${i}`, posted_at: "2021-04-30T10:00:00+00:00", price: 15000 + i * 100, year: 2016, odometer: 70000 + i * 1000,
  condition: "good", trim: "le", state: "tx", region: "houston", distance: i / 100,
}); // prettier-ignore
const card: ModelCard = {
  id: "model-1", trigger: "seed", trained_at: "2026-10-21T09:00:00+00:00", code_version: "abc1234", stale: false,
  split: { train: { n: 6000, from: "2021-04-04", to: "2021-04-25" }, val: { n: 2000, from: "2021-04-25", to: "2021-04-30" }, test: { n: 2000, from: "2021-04-30", to: "2021-05-04" }, listings_collapsed_into_vehicles: 4200 },
  metrics: {
    test: {
      heuristic: { n: 2000, mae: 4600, mape: 0.3, median_ape: 0.175, within_10pct: 0.3, within_20pct: 0.55, bias_log: 0 },
      linear: { n: 2000, mae: 3200, mape: 0.2, median_ape: 0.135, within_10pct: 0.4, within_20pct: 0.7, bias_log: 0 },
      xgboost: { n: 2000, mae: 3100, mape: 0.19, median_ape: 0.127, within_10pct: 0.42, within_20pct: 0.72, bias_log: 0 },
    },
    xgboost_vs_linear: { median_ape_improvement: 0.008, ci95: [0.003, 0.012], p_better: 1 },
    xgboost_vs_heuristic: { median_ape_improvement: 0.05, ci95: [0.04, 0.06], p_better: 1 },
    interval: { level: 0.8, coverage_test: 0.804, coverage_test_after_applicability: 0.81, median_relative_width: 0.5 },
    stability: { folds: 3, rank_correlation_min: 0.98, rank_correlation_mean: 0.99, features: { age_years: { mean_abs_shap: 0.4, cv: 0.05, best_rank: 1, worst_rank: 1 } } },
    backtest: [],
  },
  applicability: {
    by_verdict: {
      in_domain: { n: 1950, share: 0.975, median_ape: 0.126, coverage_plain_interval: 0.8, coverage_after_widening: 0.8 },
      refused: { n: 10, share: 0.005, median_ape: 0.17, coverage_plain_interval: 0.6, coverage_after_widening: 0.6 },
    },
    reasons: {},
  },
  gate: { passed: true, reasons: [] },
  audit: { problems: [], vehicles_shared_between_splits: { "train/test": 0 }, excluded_on_purpose: {} },
  latest_drift_check: null,
}; // prettier-ignore
const bands: BandError[] = ["xgboost", "linear", "heuristic"].flatMap((learner) =>
  ["under $5k", "$5k-10k"].map((band, i) => ({
    learner, dimension: "price_band" as const, band, band_order: i, n: 500, mae: 900 + i * 400, mae_ci_low: 850, mae_ci_high: 1400,
    mape: 0.2, median_ape: 0.18 - i * 0.03, interval_coverage: learner === "xgboost" ? 0.79 : null,
  })),
); // prettier-ignore

type Reply = { status: number; body: unknown } | (() => { status: number; body: unknown } | Promise<never>);
let routes: Record<string, Reply>;
let calls: { url: string; init?: RequestInit }[];

function serve(over: Record<string, Reply> = {}) {
  routes = {
    "GET /v1/catalog": { status: 200, body: { model_id: "model-1", makes: [{ make: "toyota", cars: 900, models: [{ model: "camry", cars: 400 }] }] } },
    "POST /v1/valuations": { status: 201, body: valuation() },
    "GET /v1/comparables": { status: 200, body: { items: [comparable(1), comparable(2)], next_cursor: null } },
    "GET /v1/model": { status: 200, body: card },
    "GET /v1/models/model-1/errors": { status: 200, body: bands },
    ...over,
  };
  calls = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ url, init });
      const path = url.split("?")[0];
      const route = routes[`${init?.method ?? "GET"} ${path}`];
      if (!route) return new Response(JSON.stringify({ error: { code: "not_found", message: "no route" } }), { status: 404 });
      const reply = typeof route === "function" ? await route() : route;
      return new Response(JSON.stringify(reply.body), { status: reply.status, headers: { "content-type": "application/json" } });
    }),
  );
}

const error = (status: number, code: string, message: string, details?: unknown) => ({ status, body: { error: { code, message, request_id: "req-42", details } } });

async function signedIn() {
  sessionStorage.setItem("carprice-token", "t");
  render(<App />);
  await screen.findByRole("heading", { name: "Your car" });
}

async function valueCamry(user = userEvent.setup()) {
  await user.type(screen.getByLabelText("Make"), "toyota");
  await user.type(screen.getByLabelText("Model and trim"), "camry xle");
  await user.clear(screen.getByLabelText("Model year"));
  await user.type(screen.getByLabelText("Model year"), "2016");
  await user.type(screen.getByLabelText("Mileage"), "70000");
  await user.selectOptions(screen.getByLabelText("Condition"), "good");
  await user.click(screen.getByRole("button", { name: "Value this car" }));
  return user;
}

beforeEach(() => {
  tuning.retryDelays = [1, 1];
  serve();
});

describe("sign in", () => {
  it("asks for a token, then shows the form", async () => {
    render(<App />);
    const user = userEvent.setup();
    await user.type(screen.getByLabelText("Access token"), "secret");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("heading", { name: "Your car" })).toBeInTheDocument();
    expect(sessionStorage.getItem("carprice-token")).toBe("secret");
  });

  it("returns to sign-in with a message when the token is rejected", async () => {
    serve({ "GET /v1/catalog": error(401, "unauthorized", "bad token") });
    sessionStorage.setItem("carprice-token", "wrong");
    render(<App />);
    expect(await screen.findByRole("alert")).toHaveTextContent("That token was not accepted");
    expect(screen.getByLabelText("Access token")).toBeInTheDocument();
  });
});

describe("valuation", () => {
  it("shows the estimate, the range, the verdict and every driver, and moves focus to the result", async () => {
    await signedIn();
    await valueCamry();
    const heading = await screen.findByRole("heading", { name: /About \$16,900/ });
    expect(heading).toHaveTextContent("$13,600 to $22,000");
    await waitFor(() => expect(heading).toHaveFocus());
    expect(screen.getByText(/Within what the model knows/)).toBeInTheDocument();
    const drivers = screen.getByRole("table", { name: /Every factor/ });
    const rows = within(drivers).getAllByRole("row").slice(1);
    expect(rows.map((r) => within(r).getByRole("rowheader").textContent)).toEqual(["Age", "Model", "Mileage", "Condition"]);
    expect(rows[0]).toHaveTextContent("▼ -11.3%"); // direction is in the text, not only the colour
    expect(rows[1]).toHaveTextContent("▲ +9.4%");
    expect(document.querySelector("svg.waterfall")).toBeInTheDocument();
    expect(screen.getByText(/linear baseline says \$15,800/)).toBeInTheDocument();
    const post = calls.find((c) => c.init?.method === "POST")!;
    expect((post.init!.headers as Record<string, string>)["Idempotency-Key"]).toMatch(/^ui-/);
    expect(JSON.parse(post.init!.body as string)).toEqual({ make: "toyota", model: "camry xle", year: 2016, odometer: 70000, condition: "good" });
  });

  it("valuing the same car twice in a session sends one request", async () => {
    await signedIn();
    const user = await valueCamry();
    await screen.findByRole("heading", { name: /About/ });
    await user.click(screen.getByRole("button", { name: "Value this car" }));
    await screen.findByRole("heading", { name: /About/ });
    expect(calls.filter((c) => c.init?.method === "POST")).toHaveLength(1);
  });

  it("a refused car gets no number, only the reasons", async () => {
    serve({
      "POST /v1/valuations": {
        status: 201,
        body: valuation({
          estimate: null, base_value: null, drivers: [], baselines: null,
          applicability: { verdict: "refused", interval_widened_by: 1, reasons: [{ code: "unknown_make", message: "Too few cars of this make in training to price it.", effect: "refuse" }] },
        }),
      },
    }); // prettier-ignore
    await signedIn();
    await valueCamry();
    expect(await screen.findByRole("heading", { name: "No estimate for this car" })).toBeInTheDocument();
    expect(screen.getByText(/unlike anything the model learned from/)).toBeInTheDocument();
    expect(screen.getByText(/Too few cars of this make/)).toHaveTextContent("(refuses an estimate)");
    expect(screen.queryByRole("table", { name: /Every factor/ })).not.toBeInTheDocument();
  });

  it("a widened estimate says why and by how much", async () => {
    serve({ "POST /v1/valuations": { status: 201, body: valuation({ applicability: { verdict: "widened", interval_widened_by: 1.5, reasons: [{ code: "rare_model", message: "Only 12 cars of this model in training.", effect: "x1.5" }] } }) } });
    await signedIn();
    await valueCamry();
    expect(await screen.findByText(/range has been widened/)).toBeInTheDocument();
    expect(screen.getByText(/Only 12 cars/)).toHaveTextContent("(range x1.5)");
  });

  it("shows field-level problems when the server rejects the car", async () => {
    serve({ "POST /v1/valuations": error(422, "invalid_request", "The request did not match the schema; see details.", [{ field: "make", problem: "unknown make" }]) });
    await signedIn();
    await valueCamry();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("make: unknown make");
    expect(within(alert).queryByRole("button", { name: "Try again" })).not.toBeInTheDocument(); // retrying will not help
  });

  it("offers a retry when the server is down, and the retry succeeds", async () => {
    let down = true;
    serve({ "POST /v1/valuations": () => (down ? error(503, "database_unavailable", "The database cannot be reached right now.") : { status: 201, body: valuation() }) });
    await signedIn();
    const user = await valueCamry();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Reference: req-42");
    down = false;
    await user.click(within(alert).getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("heading", { name: /About \$16,900/ })).toBeInTheDocument();
  });

  it("warns when the model is older than the data", async () => {
    serve({ "POST /v1/valuations": { status: 201, body: valuation({ stale: true }) } });
    await signedIn();
    await valueCamry();
    expect(await screen.findByText(/New listings arrived after this model was trained/)).toBeInTheDocument();
  });

  it("still works when the catalogue cannot be loaded", async () => {
    serve({ "GET /v1/catalog": error(503, "database_unavailable", "down") });
    await signedIn();
    expect(await screen.findByText(/you can still type them/)).toBeInTheDocument();
    await valueCamry();
    expect(await screen.findByRole("heading", { name: /About/ })).toBeInTheDocument();
  });
});

describe("comparables", () => {
  it("lists real listings and pages with the cursor", async () => {
    serve({
      "GET /v1/comparables": () =>
        calls.filter((c) => c.url.startsWith("/v1/comparables")).length === 1
          ? { status: 200, body: { items: [comparable(1)], next_cursor: "abc" } }
          : { status: 200, body: { items: [comparable(2)], next_cursor: null } },
    });
    await signedIn();
    const user = await valueCamry();
    const table = await screen.findByRole("table", { name: /Real listings/ });
    expect(within(table).getAllByRole("row")).toHaveLength(2);
    await user.click(screen.getByRole("button", { name: "Show more" }));
    await waitFor(() => expect(within(table).getAllByRole("row")).toHaveLength(3));
    expect(calls.at(-1)!.url).toContain("cursor=abc");
    expect(screen.queryByRole("button", { name: "Show more" })).not.toBeInTheDocument();
  });

  it("says so when there are none", async () => {
    serve({ "GET /v1/comparables": { status: 200, body: { items: [], next_cursor: null } } });
    await signedIn();
    await valueCamry();
    expect(await screen.findByText(/No listings of this model within three model years/)).toBeInTheDocument();
  });

  it("a comparables failure leaves the valuation on screen (partial data)", async () => {
    serve({ "GET /v1/comparables": error(503, "database_unavailable", "The database cannot be reached right now.") });
    await signedIn();
    await valueCamry();
    expect(await screen.findByText(/Could not load comparable listings/)).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: /About \$16,900/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });
});

describe("model report", () => {
  it("compares every learner and shows error by band with intervals", async () => {
    await signedIn();
    await userEvent.setup().click(screen.getByRole("button", { name: "How good is the model?" }));
    const table = await screen.findByRole("table", { name: /Test error/ });
    expect(within(table).getAllByRole("row")).toHaveLength(4);
    expect(screen.getByText(/Promotion gate: ✓ passed/)).toBeInTheDocument();
    const byPrice = await screen.findByRole("table", { name: /Typical miss by actual price/ });
    expect(within(byPrice).getByRole("rowheader", { name: "under $5k" })).toBeInTheDocument();
    expect(byPrice).toHaveTextContent("79.0%");
    expect(screen.getByText(/No drift check has run/)).toBeInTheDocument();
  });

  it("marks a stale model and keeps showing it", async () => {
    serve({ "GET /v1/model": { status: 200, body: { ...card, stale: true } } });
    await signedIn();
    await userEvent.setup().click(screen.getByRole("button", { name: "How good is the model?" }));
    expect(await screen.findByText(/changed after this model was trained/)).toBeInTheDocument();
  });

  it("retries a failing load, then hands the error to the user with a retry", async () => {
    serve({ "GET /v1/model": error(503, "no_model", "No model has been trained and promoted yet.") });
    await signedIn();
    await userEvent.setup().click(screen.getByRole("button", { name: "How good is the model?" }));
    expect(await screen.findByText(/No model has been trained/)).toBeInTheDocument();
    expect(calls.filter((c) => c.url === "/v1/model")).toHaveLength(3);
  });
});

describe("waterfall arithmetic", () => {
  it("folds the long tail into one step without losing dollars", () => {
    const many = Array.from({ length: 12 }, (_, i) => ({ feature: `f${i}`, value: "x", log_effect: 0.01, percent: 1, dollars: 100 + i }));
    const shown = topDrivers(many);
    expect(shown).toHaveLength(8);
    expect(shown.reduce((s, d) => s + d.dollars, 0)).toBe(many.reduce((s, d) => s + d.dollars, 0));
  });
});
