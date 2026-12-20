// Typed client for the API. Shapes mirror docs/openapi.json, which is generated from the server code.

export type Role = "admin" | "owner" | "viewer";
export type Kind = "data_issue" | "real_change" | "event";
export type Me = { id: number; name: string; display_name: string; role: Role };

export type Point = { period: string; value: number; expected: number | null; partial: boolean; significant: boolean };

export type Marker = {
  id: string;
  starts_on: string;
  ends_on: string;
  title: string;
  kind: Kind;
  source: "human" | "wikimedia" | "synthetic";
};

export type ChangeSummary = {
  id: number;
  period: string;
  actual: number;
  expected: number;
  relative: number;
  z: number;
  p_adjusted: number;
  headline: string;
};

export type Card = {
  name: string;
  title: string;
  description: string;
  unit: string;
  grain: "day" | "week";
  owner: { name: string; display_name: string };
  target: { kind: "at_least" | "at_most"; value: number; met: boolean | null } | null;
  higher_is_better: boolean;
  freshness: { latest_period: string | null; age_hours: number | null; allowed_hours: number; stale: boolean };
  latest: Point | null;
  previous: Point | null;
  trend: Point[];
  annotations: Marker[];
  latest_change: ChangeSummary | null;
  can_annotate: boolean;
};

export type Segment = {
  segment: string;
  actual: number;
  expected: number;
  delta: number;
  share: number;
  relative: number | null;
  z: number | null;
};

export type Breakdown = { dimension: string; concentration: number; is_driver: boolean; segments: Segment[] };

export type ChangeDetail = ChangeSummary & {
  metric: string;
  metric_title: string;
  unit: string;
  grain: "day" | "week";
  significant: boolean;
  p_value: number;
  narrative: string | null;
  attribution: Breakdown[];
  annotations: Marker[];
  can_annotate: boolean;
};

export type Annotation = Marker & { metric: string; note: string; author: string | null; created_at: string; can_delete: boolean };
export type Page<T> = { items: T[]; next_cursor: string | null };

export type Briefing = {
  id: number;
  for_date: string;
  status: "pending" | "sent" | "failed";
  subject: string;
  recipients: number;
  attempts: number;
  sent_at: string | null;
  last_error: string | null;
  body_text?: string;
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

const TOKEN_KEY = "whymoved-token";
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

export type NewAnnotation = { metric: string; starts_on: string; ends_on: string; title: string; note: string; kind: Kind };

/** The same key for retries of one submission, so a timeout followed by a retry cannot create two annotations. */
export async function createAnnotation(body: NewAnnotation, key: string): Promise<Annotation> {
  const response = await request("/v1/annotations", {
    method: "POST",
    headers: { "Content-Type": "application/json", "Idempotency-Key": key },
    body: JSON.stringify(body),
  });
  return response.json();
}

export async function deleteAnnotation(id: string): Promise<void> {
  await request(`/v1/annotations/${id}`, { method: "DELETE" });
}
