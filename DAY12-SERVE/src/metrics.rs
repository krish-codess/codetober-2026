//! Prometheus metrics on the paths that matter: client admission, pool checkout, routing
//! decisions, retries and backend health. Gauges that mirror pool state are refreshed on scrape.

use std::sync::LazyLock;
use std::sync::atomic::Ordering::Relaxed;

use prometheus::{
    Encoder, HistogramOpts, HistogramVec, IntCounter, IntCounterVec, IntGauge, IntGaugeVec, Opts, Registry,
    TextEncoder, exponential_buckets,
};

use crate::pool::Cluster;

pub struct Metrics {
    pub registry: Registry,
    pub clients: IntGauge,
    pub clients_total: IntCounter,
    pub clients_rejected: IntCounterVec,
    pub routed: IntCounterVec,
    pub lag_rejections: IntCounterVec,
    pub retries: IntCounterVec,
    pub errors: IntCounterVec,
    pub transactions: IntCounterVec,
    pub checkout_wait_seconds: HistogramVec,
    pub server_hold_seconds: HistogramVec,
    pub server_conns_opened: IntCounterVec,
    pub server_conns_closed: IntCounterVec,
    pool_size: IntGaugeVec,
    pool_in_use: IntGaugeVec,
    pool_idle: IntGaugeVec,
    pool_waiters: IntGaugeVec,
    backend_up: IntGaugeVec,
    backend_primary: IntGaugeVec,
    replica_staleness_ms: IntGaugeVec,
}

fn counter(r: &Registry, name: &str, help: &str, labels: &[&str]) -> IntCounterVec {
    let c = IntCounterVec::new(Opts::new(name, help), labels).unwrap();
    r.register(Box::new(c.clone())).unwrap();
    c
}

fn gauge(r: &Registry, name: &str, help: &str, labels: &[&str]) -> IntGaugeVec {
    let g = IntGaugeVec::new(Opts::new(name, help), labels).unwrap();
    r.register(Box::new(g.clone())).unwrap();
    g
}

fn histogram(r: &Registry, name: &str, help: &str) -> HistogramVec {
    // 50 µs .. ~26 s
    let opts = HistogramOpts::new(name, help).buckets(exponential_buckets(0.00005, 2.0, 20).unwrap());
    let h = HistogramVec::new(opts, &["backend"]).unwrap();
    r.register(Box::new(h.clone())).unwrap();
    h
}

pub static METRICS: LazyLock<Metrics> = LazyLock::new(|| {
    let r = Registry::new_custom(Some("tensock".into()), None).unwrap();
    let clients = IntGauge::new("client_connections", "Client connections currently open").unwrap();
    r.register(Box::new(clients.clone())).unwrap();
    let clients_total = IntCounter::new("client_connections_total", "Client connections accepted").unwrap();
    r.register(Box::new(clients_total.clone())).unwrap();
    Metrics {
        clients,
        clients_total,
        clients_rejected: counter(&r, "client_rejected_total", "Client connections refused at startup", &["reason"]),
        routed: counter(&r, "routed_total", "Transactions routed, by backend and kind", &["backend", "kind"]),
        lag_rejections: counter(
            &r,
            "lag_rejections_total",
            "Read-eligible transactions sent to the primary because no replica was within tolerance",
            &["reason"],
        ),
        retries: counter(&r, "retries_total", "Read batches transparently retried on another backend", &["reason"]),
        errors: counter(&r, "proxy_errors_total", "Errors the proxy itself returned to clients", &["sqlstate"]),
        transactions: counter(
            &r,
            "transactions_total",
            "Server connection attachments (one per transaction or autocommit batch)",
            &["backend"],
        ),
        checkout_wait_seconds: histogram(&r, "checkout_wait_seconds", "Time a client waited for a server connection"),
        server_hold_seconds: histogram(
            &r,
            "server_hold_seconds",
            "Time a server connection was held by one transaction",
        ),
        server_conns_opened: counter(&r, "server_connections_opened_total", "Server connections opened", &["backend"]),
        server_conns_closed: counter(
            &r,
            "server_connections_closed_total",
            "Server connections closed",
            &["backend", "reason"],
        ),
        pool_size: gauge(&r, "pool_size", "Configured server sockets per backend", &["backend"]),
        pool_in_use: gauge(&r, "pool_in_use", "Server sockets held by a transaction", &["backend"]),
        pool_idle: gauge(&r, "pool_idle", "Open idle server sockets", &["backend"]),
        pool_waiters: gauge(&r, "pool_waiters", "Clients waiting for a server socket", &["backend"]),
        backend_up: gauge(&r, "backend_up", "1 when the last health check passed", &["backend"]),
        backend_primary: gauge(
            &r,
            "backend_is_primary",
            "1 when the backend reports it is not in recovery",
            &["backend"],
        ),
        replica_staleness_ms: gauge(
            &r,
            "replica_staleness_ms",
            "Upper bound on replica staleness (-1 unknown)",
            &["backend"],
        ),
        registry: r,
    }
});

pub fn render(cluster: &Cluster) -> String {
    let m = &*METRICS;
    for b in &cluster.backends {
        let l = [b.name.as_str()];
        m.pool_size.with_label_values(&l).set(b.size as i64);
        m.pool_in_use.with_label_values(&l).set(b.in_use() as i64);
        m.pool_idle.with_label_values(&l).set(b.idle_count() as i64);
        m.pool_waiters.with_label_values(&l).set(b.waiters.load(Relaxed) as i64);
        m.backend_up.with_label_values(&l).set(b.up.load(Relaxed) as i64);
        m.backend_primary.with_label_values(&l).set(b.is_primary.load(Relaxed) as i64);
        m.replica_staleness_ms.with_label_values(&l).set(cluster.staleness_ms(b).map_or(-1, |v| v as i64));
    }
    let mut out = Vec::new();
    TextEncoder::new().encode(&m.registry.gather(), &mut out).unwrap();
    String::from_utf8(out).unwrap()
}
