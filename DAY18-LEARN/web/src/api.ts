// Typed client for the API. Shapes mirror docs/openapi.json, which is generated from the server code.

export type Car = {
  make: string;
  model: string;
  year: number;
  odometer?: number | null;
  condition?: string | null;
  fuel?: string | null;
  title_status?: string | null;
  transmission?: string | null;
  drive?: string | null;
  body_type?: string | null;
  state?: string | null;
};

export type Reason = { code: string; message: string; effect: string };
export type Driver = { feature: string; value: string; log_effect: number; percent: number; dollars: number };

export type Valuation = {
  id: string;
  model_id: string;
  created_at: string;
  market_as_of: string;
  request: Car;
  parsed: { model_base: string; trim: string | null; spec_matched: boolean };
  applicability: { verdict: "in_domain" | "widened" | "refused"; interval_widened_by: number; reasons: Reason[] };
  estimate: { value: number; low: number; high: number; level: number } | null;
  base_value: number | null;
  drivers: Driver[];
  baselines: { linear: number; heuristic: number } | null;
  stale: boolean;
};

export type Comparable = {
  listing_id: string;
  posted_at: string;
  price: number;
  year: number;
  odometer: number | null;
  condition: string | null;
  trim: string | null;
  state: string | null;
  region: string | null;
  distance: number;
};

export type Page<T> = { items: T[]; next_cursor: string | null };

export type Catalog = { model_id: string; makes: { make: string; cars: number; models: { model: string; cars: number }[] }[] };

export type Errors = { n: number; mae: number; mape: number; median_ape: number; within_10pct: number; within_20pct: number; bias_log: number };
export type Comparison = { median_ape_improvement: number; ci95: [number, number]; p_better: number };

export type ModelCard = {
  id: string;
  trigger: string;
  trained_at: string;
  code_version: string;
  stale: boolean;
  split: Record<"train" | "val" | "test", { n: number; from: string; to: string }> & { listings_collapsed_into_vehicles: number };
  metrics: {
    test: Record<"heuristic" | "linear" | "xgboost", Errors>;
    xgboost_vs_linear: Comparison;
    xgboost_vs_heuristic: Comparison;
    interval: { level: number; coverage_test: number; coverage_test_after_applicability: number; median_relative_width: number };
    stability: { folds: number; rank_correlation_min: number; rank_correlation_mean: number; features: Record<string, { mean_abs_shap: number; cv: number; best_rank: number; worst_rank: number }> };
    backtest: { fold: number; eval_from: string; eval_to: string; median_ape: number; mae: number; train_rows: number }[];
  };
  applicability: {
    by_verdict: Record<string, { n: number; share: number; median_ape: number; coverage_plain_interval: number; coverage_after_widening: number }>;
    reasons: Record<string, number>;
  };
  gate: { passed: boolean; reasons: string[] };
  audit: { problems: string[]; vehicles_shared_between_splits: Record<string, number>; excluded_on_purpose: Record<string, string> };
  latest_drift_check: Drift | null;
};

export type BandError = {
  learner: string;
  dimension: "overall" | "price_band" | "age_band";
  band: string;
  band_order: number;
  n: number;
  mae: number;
  mae_ci_low: number;
  mae_ci_high: number;
  mape: number;
  median_ape: number;
  interval_coverage: number | null;
};

export type Drift = {
  id: number;
  checked_at: string;
  window_start: string;
  window_end: string;
  n: number;
  median_ape: number | null;
  reference_median_ape: number;
  bias: number | null;
  psi: Record<string, number>;
  degraded: boolean;
  action: string;
};

export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
    public requestId?: string,
    public details?: { field: string; problem: string }[],
  ) {
    super(message);
  }
  /** Worth retrying without the user doing anything differently. */
  get transient(): boolean {
    return this.status === 0 || this.status >= 500;
  }
}

const TOKEN_KEY = "carprice-token";
export const getToken = (): string => sessionStorage.getItem(TOKEN_KEY) ?? "";
export const setToken = (token: string): void => (token ? sessionStorage.setItem(TOKEN_KEY, token) : sessionStorage.removeItem(TOKEN_KEY));

async function request(path: string, init: RequestInit = {}): Promise<Response> {
  let response: Response;
  try {
    response = await fetch(path, { ...init, headers: { ...init.headers, Authorization: `Bearer ${getToken()}` } });
  } catch {
    throw new ApiError(0, "network", "The server cannot be reached. Check your connection.");
  }
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    const error = body?.error;
    throw new ApiError(response.status, error?.code ?? "http_error", error?.message ?? `The server answered ${response.status}.`, error?.request_id, error?.details);
  }
  return response;
}

export const getJson = async <T>(path: string): Promise<T> => (await request(path)).json();

/** Same car, same key: a retry after a dropped connection returns the first answer instead of a second valuation. */
export const valuationKey = (car: Car): string => {
  let h = 2166136261;
  for (const ch of JSON.stringify(car)) h = Math.imul(h ^ ch.charCodeAt(0), 16777619);
  return `ui-${(h >>> 0).toString(16)}-${sessionStorage.getItem("carprice-session") ?? newSession()}`;
};
const newSession = (): string => {
  const id = Math.random().toString(36).slice(2, 12);
  sessionStorage.setItem("carprice-session", id);
  return id;
};

export async function createValuation(car: Car): Promise<Valuation> {
  const response = await request("/v1/valuations", {
    method: "POST",
    headers: { "Content-Type": "application/json", "Idempotency-Key": valuationKey(car) },
    body: JSON.stringify(car),
  });
  return response.json();
}
