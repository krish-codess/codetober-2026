//! Admin HTTP API: health, metrics, and the JSON the dashboard and client inspector read.
//! The OpenAPI document is generated from these handlers (`tensock openapi`), so it cannot drift.

// Handlers return a ready `Response` as the error; boxing it would only add noise on a cold path.
#![allow(clippy::result_large_err)]

use std::sync::Arc;
use std::sync::atomic::Ordering::Relaxed;
use std::time::Instant;

use axum::extract::rejection::{PathRejection, QueryRejection};
use axum::extract::{Path, Query, Request, State};
use axum::http::{HeaderValue, StatusCode, header};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use serde::{Deserialize, Serialize};
use utoipa::{IntoParams, OpenApi, ToSchema};

use crate::clients::{ClientInfo, Phase, unix_ms};
use crate::metrics::{self, METRICS};
use crate::monitor;
use crate::session::Ctx;

#[derive(Serialize, ToSchema)]
pub struct ApiError {
    error: ErrorBody,
}

#[derive(Serialize, ToSchema)]
struct ErrorBody {
    /// Stable machine-readable code: unauthorized, forbidden, invalid_request, not_found.
    code: &'static str,
    message: String,
}

fn err(status: StatusCode, code: &'static str, message: impl Into<String>) -> Response {
    (status, Json(ApiError { error: ErrorBody { code, message: message.into() } })).into_response()
}

#[derive(Clone, Copy, PartialEq)]
enum Role {
    Viewer,
    Admin,
}

/// Constant-time token comparison.
fn token_eq(a: &str, b: &str) -> bool {
    a.len() == b.len() && a.bytes().zip(b.bytes()).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}

fn role(ctx: &Ctx, headers: &axum::http::HeaderMap) -> Option<Role> {
    let token = headers.get(header::AUTHORIZATION)?.to_str().ok()?.strip_prefix("Bearer ")?;
    if token_eq(token, &ctx.cfg.admin_token) {
        Some(Role::Admin)
    } else if token_eq(token, &ctx.cfg.viewer_token) {
        Some(Role::Viewer)
    } else {
        None
    }
}

fn require(ctx: &Ctx, headers: &axum::http::HeaderMap, need: Role) -> Result<(), Response> {
    match role(ctx, headers) {
        None => Err(err(StatusCode::UNAUTHORIZED, "unauthorized", "send Authorization: Bearer <token>")),
        Some(Role::Viewer) if need == Role::Admin => {
            Err(err(StatusCode::FORBIDDEN, "forbidden", "this action needs the admin token"))
        }
        Some(_) => Ok(()),
    }
}

#[derive(Serialize, ToSchema)]
pub struct Health {
    status: &'static str,
}

/// Liveness: the process is serving HTTP.
#[utoipa::path(get, path = "/healthz", responses((status = 200, body = Health)))]
async fn healthz() -> Json<Health> {
    Json(Health { status: "ok" })
}

#[derive(Serialize, ToSchema)]
pub struct ProbeResult {
    backend: String,
    ok: bool,
    primary: Option<bool>,
    latency_ms: f64,
    error: Option<String>,
}

#[derive(Serialize, ToSchema)]
pub struct Readiness {
    /// "ready" when a writable primary answered just now; "degraded" when only replicas did.
    status: &'static str,
    probes: Vec<ProbeResult>,
}

/// Readiness: probes every backend now (a real connection and query), not a cached flag.
#[utoipa::path(get, path = "/readyz", responses(
    (status = 200, description = "A primary answered", body = Readiness),
    (status = 503, description = "No writable primary answered", body = Readiness)
))]
async fn readyz(State(ctx): State<Arc<Ctx>>) -> Response {
    let mut probes = Vec::new();
    for b in &ctx.cluster.backends {
        let start = Instant::now();
        let mut client = None;
        let r = tokio::time::timeout(std::time::Duration::from_secs(1), monitor::probe(&mut client, &ctx.cfg, &b.addr))
            .await
            .unwrap_or_else(|_| Err(anyhow::anyhow!("timed out after 1s")));
        let latency_ms = start.elapsed().as_secs_f64() * 1000.0;
        probes.push(match r {
            Ok((in_recovery, _)) => {
                ProbeResult { backend: b.name.clone(), ok: true, primary: Some(!in_recovery), latency_ms, error: None }
            }
            Err(e) => ProbeResult {
                backend: b.name.clone(),
                ok: false,
                primary: None,
                latency_ms,
                error: Some(format!("{e:#}")),
            },
        });
    }
    let writable = probes.iter().filter(|p| p.primary == Some(true)).count();
    let (code, status) = match (writable, probes.iter().any(|p| p.ok)) {
        (1, _) => (StatusCode::OK, "ready"),
        (0, true) => (StatusCode::SERVICE_UNAVAILABLE, "degraded"),
        _ => (StatusCode::SERVICE_UNAVAILABLE, "unavailable"),
    };
    (code, Json(Readiness { status, probes })).into_response()
}

async fn metrics_text(State(ctx): State<Arc<Ctx>>) -> Response {
    ([(header::CONTENT_TYPE, "text/plain; version=0.0.4")], metrics::render(&ctx.cluster)).into_response()
}

#[derive(Serialize, ToSchema)]
pub struct BackendView {
    name: String,
    address: String,
    role: &'static str,
    up: bool,
    /// Upper bound on replica staleness in ms; null when unknown (no reads are routed there).
    staleness_ms: Option<u64>,
    last_error: Option<String>,
    pool_size: usize,
    in_use: usize,
    idle: usize,
    waiters: u64,
    /// Transactions served (server connection checkouts).
    checkouts: u64,
    connections_opened: u64,
    connections_closed: u64,
    /// checkouts / connections_opened: how many transactions each opened connection served.
    reuse_ratio: Option<f64>,
}

#[derive(Serialize, ToSchema)]
pub struct Routing {
    replica_reads: u64,
    primary_read_fallbacks: u64,
    primary: u64,
    /// Share of routed transactions that ran on a replica.
    replica_share: Option<f64>,
    lag_rejections_too_stale: u64,
    lag_rejections_no_replica: u64,
    retries_read_only_replica: u64,
    retries_backend_lost: u64,
    retries_checkout_failed: u64,
}

#[derive(Serialize, ToSchema)]
pub struct ClientCounts {
    total: usize,
    idle: usize,
    waiting: usize,
    active: usize,
}

#[derive(Serialize, ToSchema)]
pub struct Overview {
    generated_at_ms: u64,
    clients: ClientCounts,
    server_sockets: usize,
    /// Client connections per configured server socket.
    multiplexing_ratio: Option<f64>,
    default_max_lag_ms: u64,
    backends: Vec<BackendView>,
    routing: Routing,
}

fn ratio(a: u64, b: u64) -> Option<f64> {
    (b > 0).then(|| a as f64 / b as f64)
}

fn counter(c: &prometheus::IntCounterVec, labels: &[&str]) -> u64 {
    c.with_label_values(labels).get()
}

fn sum_kind(ctx: &Ctx, kind: &str) -> u64 {
    ctx.cluster.backends.iter().map(|b| counter(&METRICS.routed, &[&b.name, kind])).sum()
}

/// Pool utilisation, replica lag, routing split and reuse efficiency in one call.
#[utoipa::path(get, path = "/api/v1/overview", security(("bearer" = [])), responses(
    (status = 200, body = Overview),
    (status = 401, body = ApiError)
))]
async fn overview(State(ctx): State<Arc<Ctx>>, headers: axum::http::HeaderMap) -> Response {
    if let Err(r) = require(&ctx, &headers, Role::Viewer) {
        return r;
    }
    let cluster = &ctx.cluster;
    let backends: Vec<BackendView> = cluster
        .backends
        .iter()
        .map(|b| {
            let (checkouts, opened) = (b.checkouts.load(Relaxed), b.opened.load(Relaxed));
            BackendView {
                name: b.name.clone(),
                address: b.addr.clone(),
                role: if b.is_primary.load(Relaxed) { "primary" } else { "replica" },
                up: b.up.load(Relaxed),
                staleness_ms: cluster.staleness_ms(b),
                last_error: b.last_error.lock().unwrap().clone(),
                pool_size: b.size,
                in_use: b.in_use(),
                idle: b.idle_count(),
                waiters: b.waiters.load(Relaxed),
                checkouts,
                connections_opened: opened,
                connections_closed: b.closed.load(Relaxed),
                reuse_ratio: ratio(checkouts, opened),
            }
        })
        .collect();
    let (replica, fallback, primary) =
        (sum_kind(&ctx, "replica_read"), sum_kind(&ctx, "primary_read_fallback"), sum_kind(&ctx, "primary"));
    let [idle, waiting, active] = ctx.clients.phase_counts();
    let total = idle + waiting + active;
    let sockets: usize = cluster.backends.iter().map(|b| b.size).sum();
    Json(Overview {
        generated_at_ms: unix_ms(),
        clients: ClientCounts { total, idle, waiting, active },
        server_sockets: sockets,
        multiplexing_ratio: ratio(total as u64, sockets as u64),
        default_max_lag_ms: ctx.cfg.default_max_lag_ms,
        backends,
        routing: Routing {
            replica_reads: replica,
            primary_read_fallbacks: fallback,
            primary,
            replica_share: ratio(replica, replica + fallback + primary),
            lag_rejections_too_stale: counter(&METRICS.lag_rejections, &["too_stale"]),
            lag_rejections_no_replica: counter(&METRICS.lag_rejections, &["no_replica_up"]),
            retries_read_only_replica: counter(&METRICS.retries, &["read_only_replica"]),
            retries_backend_lost: counter(&METRICS.retries, &["backend_lost"]),
            retries_checkout_failed: counter(&METRICS.retries, &["checkout_failed"]),
        },
    })
    .into_response()
}

#[derive(Deserialize, IntoParams)]
#[serde(deny_unknown_fields)]
#[into_params(parameter_in = Query)]
pub struct ClientQuery {
    /// Cursor: return clients with id greater than this (from `next_cursor`).
    after: Option<u64>,
    /// Page size, 1..=500 (default 50).
    limit: Option<usize>,
    /// Only clients in this phase.
    phase: Option<PhaseParam>,
}

#[derive(Deserialize, ToSchema, Clone, Copy)]
#[serde(rename_all = "snake_case")]
pub enum PhaseParam {
    Idle,
    Waiting,
    Active,
}

#[derive(Serialize, ToSchema)]
pub struct ClientView {
    id: u64,
    user: String,
    application_name: String,
    peer: String,
    connected_at_ms: u64,
    phase: Phase,
    backend: Option<String>,
    phase_since_ms: u64,
    max_lag_ms: u64,
    /// Last statement with literals replaced by `?`; values never leave the proxy.
    last_statement: Option<String>,
    statements: u64,
    transactions: u64,
    replica_routes: u64,
    primary_routes: u64,
    lag_fallbacks: u64,
    retries: u64,
    errors: u64,
    prepared_statements: u64,
}

impl From<&ClientInfo> for ClientView {
    fn from(c: &ClientInfo) -> Self {
        let live = c.live.lock().unwrap();
        ClientView {
            id: c.id,
            user: c.user.clone(),
            application_name: c.application_name.clone(),
            peer: c.peer.clone(),
            connected_at_ms: c.connected_at_ms,
            phase: live.phase,
            backend: live.backend.clone(),
            phase_since_ms: live.phase_since_ms,
            max_lag_ms: c.max_lag_ms.load(Relaxed),
            last_statement: live.last_statement.clone(),
            statements: c.statements.load(Relaxed),
            transactions: c.transactions.load(Relaxed),
            replica_routes: c.replica_routes.load(Relaxed),
            primary_routes: c.primary_routes.load(Relaxed),
            lag_fallbacks: c.lag_fallbacks.load(Relaxed),
            retries: c.retries.load(Relaxed),
            errors: c.errors.load(Relaxed),
            prepared_statements: c.prepared.load(Relaxed),
        }
    }
}

#[derive(Serialize, ToSchema)]
pub struct ClientPage {
    items: Vec<ClientView>,
    /// Pass as `after` for the next page; null on the last page.
    next_cursor: Option<u64>,
}

/// Connected clients, ordered by id, paginated with a cursor.
#[utoipa::path(get, path = "/api/v1/clients", params(ClientQuery), security(("bearer" = [])), responses(
    (status = 200, body = ClientPage),
    (status = 400, body = ApiError),
    (status = 401, body = ApiError)
))]
async fn list_clients(
    State(ctx): State<Arc<Ctx>>,
    headers: axum::http::HeaderMap,
    q: Result<Query<ClientQuery>, QueryRejection>,
) -> Response {
    if let Err(r) = require(&ctx, &headers, Role::Viewer) {
        return r;
    }
    let Query(q) = match q {
        Ok(q) => q,
        Err(e) => return err(StatusCode::BAD_REQUEST, "invalid_request", e.body_text()),
    };
    let limit = q.limit.unwrap_or(50);
    if !(1..=500).contains(&limit) {
        return err(StatusCode::BAD_REQUEST, "invalid_request", "limit must be between 1 and 500");
    }
    let phase = q.phase.map(|p| match p {
        PhaseParam::Idle => Phase::Idle,
        PhaseParam::Waiting => Phase::Waiting,
        PhaseParam::Active => Phase::Active,
    });
    // Fetch one extra to know whether another page exists.
    let mut page = ctx.clients.page(q.after.unwrap_or(0), limit + 1, phase);
    let more = page.len() > limit;
    page.truncate(limit);
    let next_cursor = if more { page.last().map(|c| c.id) } else { None };
    Json(ClientPage { items: page.iter().map(|c| ClientView::from(&**c)).collect(), next_cursor }).into_response()
}

fn client_id(id: Result<Path<u64>, PathRejection>) -> Result<u64, Response> {
    id.map(|Path(id)| id)
        .map_err(|_| err(StatusCode::BAD_REQUEST, "invalid_request", "client id must be a positive integer"))
}

/// One client in detail.
#[utoipa::path(get, path = "/api/v1/clients/{id}", params(("id" = u64, Path)), security(("bearer" = [])), responses(
    (status = 200, body = ClientView),
    (status = 400, body = ApiError),
    (status = 401, body = ApiError),
    (status = 404, body = ApiError)
))]
async fn get_client(
    State(ctx): State<Arc<Ctx>>,
    headers: axum::http::HeaderMap,
    id: Result<Path<u64>, PathRejection>,
) -> Response {
    if let Err(r) = require(&ctx, &headers, Role::Viewer) {
        return r;
    }
    let id = match client_id(id) {
        Ok(id) => id,
        Err(r) => return r,
    };
    match ctx.clients.get(id) {
        Some(c) => Json(ClientView::from(&*c)).into_response(),
        None => err(StatusCode::NOT_FOUND, "not_found", format!("no connected client {id}")),
    }
}

#[derive(Serialize, ToSchema)]
pub struct TerminateResult {
    id: u64,
    /// "terminating" when the client was connected, "not_connected" otherwise. Both are success,
    /// so retrying the call is safe.
    status: &'static str,
}

/// Disconnect a client. Idempotent: terminating a client that is already gone succeeds.
#[utoipa::path(post, path = "/api/v1/clients/{id}/terminate", params(("id" = u64, Path)), security(("bearer" = [])), responses(
    (status = 200, body = TerminateResult),
    (status = 400, body = ApiError),
    (status = 401, body = ApiError),
    (status = 403, body = ApiError)
))]
async fn terminate_client(
    State(ctx): State<Arc<Ctx>>,
    headers: axum::http::HeaderMap,
    id: Result<Path<u64>, PathRejection>,
) -> Response {
    if let Err(r) = require(&ctx, &headers, Role::Admin) {
        return r;
    }
    let id = match client_id(id) {
        Ok(id) => id,
        Err(r) => return r,
    };
    let status = match ctx.clients.get(id) {
        Some(c) => {
            tracing::info!(client_id = id, "client terminated by admin");
            c.terminate.notify_one();
            "terminating"
        }
        None => "not_connected",
    };
    Json(TerminateResult { id, status }).into_response()
}

#[derive(OpenApi)]
#[openapi(
    info(title = "tensock admin API", description = "Health, metrics and inspection for the tensock PostgreSQL proxy."),
    paths(healthz, readyz, overview, list_clients, get_client, terminate_client),
    modifiers(&BearerAuth)
)]
pub struct ApiDoc;

impl ApiDoc {
    pub fn openapi_json() -> String {
        ApiDoc::openapi().to_pretty_json().expect("OpenAPI document serialises")
    }
}

struct BearerAuth;
impl utoipa::Modify for BearerAuth {
    fn modify(&self, openapi: &mut utoipa::openapi::OpenApi) {
        use utoipa::openapi::security::{HttpAuthScheme, HttpBuilder, SecurityScheme};
        let c = openapi.components.get_or_insert_with(Default::default);
        c.add_security_scheme(
            "bearer",
            SecurityScheme::Http(HttpBuilder::new().scheme(HttpAuthScheme::Bearer).build()),
        );
    }
}

/// Request id on every response and one structured log line per request.
async fn request_log(mut req: Request, next: Next) -> Response {
    let id = req
        .headers()
        .get("x-request-id")
        .and_then(|v| v.to_str().ok())
        .filter(|v| v.len() <= 64 && v.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-'))
        .map(str::to_string)
        .unwrap_or_else(|| format!("{:016x}", rand::random::<u64>()));
    req.headers_mut().insert("x-request-id", HeaderValue::from_str(&id).unwrap());
    let (method, path) = (req.method().clone(), req.uri().path().to_string());
    let start = Instant::now();
    let mut res = next.run(req).await;
    if path != "/metrics" && path != "/healthz" {
        tracing::info!(request_id = %id, %method, %path, status = res.status().as_u16(), ms = start.elapsed().as_secs_f64() * 1000.0, "admin request");
    }
    res.headers_mut().insert("x-request-id", HeaderValue::from_str(&id).unwrap());
    res
}

pub fn router(ctx: Arc<Ctx>) -> Router {
    Router::new()
        .route("/healthz", get(healthz))
        .route("/readyz", get(readyz))
        .route("/metrics", get(metrics_text))
        .route("/api/v1/overview", get(overview))
        .route("/api/v1/clients", get(list_clients))
        .route("/api/v1/clients/{id}", get(get_client))
        .route("/api/v1/clients/{id}/terminate", post(terminate_client))
        .route("/api/v1/openapi.json", get(|| async { Json(ApiDoc::openapi()) }))
        .fallback(|| async { err(StatusCode::NOT_FOUND, "not_found", "no such endpoint") })
        .layer(middleware::from_fn(request_log))
        .with_state(ctx)
}
