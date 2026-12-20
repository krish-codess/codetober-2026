// Typed client for the admin API. Shapes mirror docs/openapi.json, which `tensock openapi` generates from the handlers.

export type Phase = "idle" | "waiting" | "active";
export type Backend = {
  name: string;
  address: string;
  role: "primary" | "replica";
  up: boolean;
  staleness_ms: number | null;
  last_error: string | null;
  pool_size: number;
  in_use: number;
  idle: number;
  waiters: number;
  checkouts: number;
  connections_opened: number;
  connections_closed: number;
  reuse_ratio: number | null;
};
export type Overview = {
  generated_at_ms: number;
  clients: { total: number; idle: number; waiting: number; active: number };
  server_sockets: number;
  multiplexing_ratio: number | null;
  default_max_lag_ms: number;
  backends: Backend[];
  routing: {
    replica_reads: number;
    primary_read_fallbacks: number;
    primary: number;
    replica_share: number | null;
    lag_rejections_too_stale: number;
    lag_rejections_no_replica: number;
    retries_read_only_replica: number;
    retries_backend_lost: number;
    retries_checkout_failed: number;
  };
};
export type Client = {
  id: number;
  user: string;
  application_name: string;
  peer: string;
  connected_at_ms: number;
  phase: Phase;
  backend: string | null;
  phase_since_ms: number;
  max_lag_ms: number;
  last_statement: string | null;
  statements: number;
  transactions: number;
  replica_routes: number;
  primary_routes: number;
  lag_fallbacks: number;
  retries: number;
  errors: number;
  prepared_statements: number;
};
export type ClientPage = { items: Client[]; next_cursor: number | null };

export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
    public requestId?: string,
  ) {
    super(message);
  }
}

const TOKEN_KEY = "tensock-token";
export const getToken = (): string => sessionStorage.getItem(TOKEN_KEY) ?? "";
export const setToken = (token: string): void => (token ? sessionStorage.setItem(TOKEN_KEY, token) : sessionStorage.removeItem(TOKEN_KEY));

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, { ...init, headers: { ...init.headers, Authorization: `Bearer ${getToken()}` } });
  } catch {
    throw new ApiError(0, "network", "The proxy's admin API cannot be reached.");
  }
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new ApiError(
      response.status,
      body?.error?.code ?? "http_error",
      body?.error?.message ?? `The admin API answered ${response.status}.`,
      response.headers.get("x-request-id") ?? undefined,
    );
  }
  return response.json();
}

export const getOverview = () => request<Overview>("/api/v1/overview");
export const listClients = (after: number, phase: Phase | "") =>
  request<ClientPage>(`/api/v1/clients?limit=50${after ? `&after=${after}` : ""}${phase ? `&phase=${phase}` : ""}`);
export const getClient = (id: number) => request<Client>(`/api/v1/clients/${id}`);
export const terminateClient = (id: number) =>
  request<{ id: number; status: "terminating" | "not_connected" }>(`/api/v1/clients/${id}/terminate`, { method: "POST" });
