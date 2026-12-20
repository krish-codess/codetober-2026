// Typed client for the API. Shapes mirror docs/openapi.json, which is generated from the server code.

export type Value = { value: unknown; display: string; unit: string | null; scale: number; kind: "number" | "text" | "list" | "empty" };
export type TableRef = {
  id: number;
  title: string;
  filename: string;
  sheet: string;
  cell_range: string;
  role: "used" | "candidate";
  score: number;
  matched: { column: string; value: unknown; match: string }[];
};
export type EvidenceRow = { row: number; source_row: number; cells: Record<string, string> };
export type Evidence = { table_id: number; columns: string[]; highlight_columns: string[]; rows: EvidenceRow[]; total_rows: number; truncated: boolean };
export type Computation = {
  sql: string;
  sql_parameterized: string;
  params: unknown[];
  plan: Record<string, unknown>;
  planner: "claude" | "rules";
  excluded: string[];
  elapsed_ms: number;
};
export type Answer = {
  status: "answered" | "no_answer";
  question: string;
  answer: Value | null;
  computation: Computation | null;
  tables: TableRef[];
  evidence: Evidence[];
  reason: string | null;
  degraded: string[];
  timings_ms: Record<string, number>;
  request_id: string;
};
export type TableSummary = {
  id: number;
  title: string;
  dataset: string;
  filename: string;
  sheet: string;
  cell_range: string;
  layout: string;
  n_rows: number;
  n_cols: number;
  is_current: boolean;
  superseded_by: number | null;
  vintage: number | null;
  restated: boolean;
  received_at: string;
};
export type Column = {
  name: string;
  header_path: string[];
  dtype: string;
  unit: string | null;
  scale: number;
  semantic: string | null;
  null_count: number;
  distinct_count: number;
  null_codes: Record<string, number>;
  sample_values: string[];
};
export type TableDetail = TableSummary & { notes: string[]; warnings: string[]; header_rows: number; columns: Column[] };
export type Page<T> = { items: T[]; next_cursor: string | null };
export type RowsPage = { columns: string[]; rows: Record<string, unknown>[]; next_cursor: string | null };
export type Stage = "retrieving" | "retrieved" | "planning" | "computing" | "computed" | "answer" | "error";
export type StageEvent = { stage: Stage; message?: string; tables?: TableRef[]; answer?: Answer | Value; error?: { code: string; message: string; request_id?: string } };

export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
    public requestId?: string,
  ) {
    super(message);
  }
  /** Worth retrying without the user doing anything differently. */
  get transient(): boolean {
    return this.status === 0 || this.status >= 500;
  }
}

const TOKEN_KEY = "tant-token";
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
    throw new ApiError(response.status, error?.code ?? "http_error", error?.message ?? `The server answered ${response.status}.`, error?.request_id);
  }
  return response;
}

export const getJson = async <T>(path: string): Promise<T> => (await request(path)).json();

/** Ask with streamed progress: `onStage` sees each real stage as the server finishes it. */
export async function ask(question: string, planner: string, onStage: (e: StageEvent) => void, signal?: AbortSignal): Promise<Answer> {
  const response = await request("/v1/ask", {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/x-ndjson" },
    body: JSON.stringify({ question, planner }),
    signal,
  });
  if (!response.body) throw new ApiError(0, "no_body", "The server sent no answer.");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { done, value } = await reader.read();
    buffer += decoder.decode(value ?? new Uint8Array(), { stream: !done });
    let nl: number;
    while ((nl = buffer.indexOf("\n")) >= 0) {
      const line = buffer.slice(0, nl).trim();
      buffer = buffer.slice(nl + 1);
      if (!line) continue;
      const event = JSON.parse(line) as StageEvent;
      if (event.stage === "error" && event.error) throw new ApiError(503, event.error.code, event.error.message, event.error.request_id);
      if (event.stage === "answer") return event.answer as Answer;
      onStage(event);
    }
    if (done) throw new ApiError(0, "truncated", "The answer stream ended early. Try again.");
  }
}
