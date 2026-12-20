//! Integration tests against a real primary and two streaming replicas (no mocks).
//!
//! Each test runs its own proxy in-process on ephemeral ports. The cluster comes from
//! `ops/dev-cluster.sh` or docker compose; set TS_TEST_CLUSTER=1 to run (CI sets
//! TS_REQUIRE_INTEGRATION=1, which makes a missing cluster a failure instead of a skip).
//! Addresses default to the dev cluster: primary 54340, replica1 54341, replica2 54342 (3 s
//! apply delay). Run with `--test-threads=1`: some tests kill every pooled server connection on
//! a backend (`terminate_pooled`), which breaks whatever another test has in flight there.

use std::collections::HashMap;
use std::net::SocketAddr;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering::Relaxed};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use tensock::config::{BackendCfg, Config};
use tensock::metrics::METRICS;
use tensock::session::Ctx;
use tokio::net::{TcpListener, TcpStream};
use tokio_postgres::{Client, NoTls, SimpleQueryMessage};

const CLIENT_PASSWORD: &str = "app-client-password";
// Verifier for CLIENT_PASSWORD (same as .env.example).
const VERIFIER: &str = "SCRAM-SHA-256$4096:GIoC4BkjkmKMmIcJIWBXTg==$krDTaVUYUB64TyWbTG7Eho26ATy6eZI2GVzzdjHAWcU=:ZlmA8E0BLx122EWHDFMkahWwdT5AGHPxy7KV7rH6rZA=";

fn env(name: &str, default: &str) -> String {
    std::env::var(name).unwrap_or_else(|_| default.into())
}

fn enabled() -> bool {
    let on = std::env::var("TS_TEST_CLUSTER").is_ok();
    if !on && std::env::var("TS_REQUIRE_INTEGRATION").is_ok() {
        panic!("TS_REQUIRE_INTEGRATION is set but TS_TEST_CLUSTER is not");
    }
    on
}

macro_rules! cluster_test {
    () => {
        if !enabled() {
            eprintln!("skipped: set TS_TEST_CLUSTER=1 with a running cluster");
            return;
        }
    };
}

fn primary() -> String {
    env("TS_TEST_PRIMARY", "127.0.0.1:54340")
}
fn replica1() -> String {
    env("TS_TEST_REPLICA1", "127.0.0.1:54341")
}
fn replica2() -> String {
    env("TS_TEST_REPLICA2", "127.0.0.1:54342")
}

fn backend(name: &str, addr: &str, size: usize) -> BackendCfg {
    BackendCfg { name: name.into(), addr: addr.into(), pool_size: size }
}

fn config(backends: Vec<BackendCfg>) -> Config {
    Config {
        proxy_id: tensock::config::random_proxy_id(),
        listen: "127.0.0.1:0".into(),
        admin_listen: "127.0.0.1:0".into(),
        backends,
        database: "shop".into(),
        backend_user: "app".into(),
        backend_password: env("TS_TEST_APP_PASSWORD", "change-me-app"),
        monitor_user: "tensock_monitor".into(),
        monitor_password: env("TS_TEST_MONITOR_PASSWORD", "change-me-monitor"),
        client_users: HashMap::from([("app".to_string(), VERIFIER.to_string())]),
        admin_token: "admin-token-for-tests-0001".into(),
        viewer_token: "viewer-token-for-tests-0001".into(),
        max_clients: 20_000,
        default_max_lag_ms: 1000,
        checkout_timeout: Duration::from_secs(10),
        connect_timeout: Duration::from_secs(2),
        health_interval: Duration::from_millis(200),
        heartbeat_interval: Duration::from_millis(50),
        max_message_bytes: 16 << 20,
        max_prepared_per_conn: 512,
    }
}

fn standard() -> Vec<BackendCfg> {
    vec![backend("primary", &primary(), 4), backend("replica1", &replica1(), 3), backend("replica2", &replica2(), 3)]
}

struct Proxy {
    addr: SocketAddr,
    ctx: Arc<Ctx>,
}

async fn start(backends: Vec<BackendCfg>) -> Proxy {
    let bound = tensock::bind(config(backends)).await.expect("proxy binds");
    let (addr, ctx) = (bound.addr, bound.ctx.clone());
    tokio::spawn(bound.serve(std::future::pending()));
    // Wait until some replica's staleness is known (its first heartbeat replicated), so routing
    // in the test is deterministic. The deliberately delayed replica alone may take ~3 s.
    let deadline = Instant::now() + Duration::from_secs(6);
    let replicas: Vec<_> = ctx.cluster.backends.iter().filter(|b| !b.is_primary.load(Relaxed)).cloned().collect();
    while !replicas.is_empty()
        && !replicas.iter().any(|b| ctx.cluster.staleness_ms(b).is_some())
        && Instant::now() < deadline
    {
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    Proxy { addr, ctx }
}

impl Proxy {
    fn backend(&self, name: &str) -> &tensock::pool::Backend {
        self.ctx.cluster.by_name(name).expect("backend exists")
    }
    fn opened(&self) -> u64 {
        self.ctx.cluster.backends.iter().map(|b| b.opened.load(Relaxed)).sum()
    }
}

async fn connect_opts(addr: SocketAddr, options: Option<&str>) -> Result<Client, tokio_postgres::Error> {
    let mut cfg = tokio_postgres::Config::new();
    cfg.host("127.0.0.1").port(addr.port()).user("app").password(CLIENT_PASSWORD).dbname("shop");
    if let Some(o) = options {
        cfg.options(o);
    }
    let (client, conn) = cfg.connect(NoTls).await?;
    tokio::spawn(async move {
        let _ = conn.await;
    });
    Ok(client)
}

async fn connect(addr: SocketAddr) -> Client {
    connect_opts(addr, None).await.expect("client connects through the proxy")
}

/// A direct connection to a backend as the `app` role (to compare, or to break things).
async fn direct(addr: &str) -> Client {
    let (host, port) = addr.rsplit_once(':').unwrap();
    let (client, conn) = tokio_postgres::Config::new()
        .host(host)
        .port(port.parse().unwrap())
        .user("app")
        .password(env("TS_TEST_APP_PASSWORD", "change-me-app"))
        .dbname("shop")
        .connect(NoTls)
        .await
        .expect("direct connection");
    tokio::spawn(async move {
        let _ = conn.await;
    });
    client
}

fn port_of(addr: &str) -> i32 {
    addr.rsplit_once(':').unwrap().1.parse().unwrap()
}

async fn server_port(c: &Client, sql: &str) -> i32 {
    c.query_one(sql, &[]).await.expect("query").get(0)
}

/// Kill every server connection the proxies hold (application_name = tensock).
async fn terminate_pooled(addr: &str) -> u64 {
    let d = direct(addr).await;
    let rows = d
        .query("select pg_terminate_backend(pid) from pg_stat_activity where application_name = 'tensock' and usename = 'app'", &[])
        .await
        .unwrap();
    rows.len() as u64
}

// ---------------------------------------------------------------- requirement 1 and 2

/// Many clients, each running many transactions concurrently through a 2-socket primary pool:
/// every statement inside a transaction runs on the same server process, and the proxy never
/// opens more server connections than the pool allows.
#[tokio::test]
async fn transactions_never_change_backend() {
    cluster_test!();
    let p = start(vec![backend("primary", &primary(), 2), backend("replica1", &replica1(), 2)]).await;
    let mut tasks = Vec::new();
    let pids_seen = Arc::new(Mutex::new(std::collections::HashSet::new()));
    for i in 0..48i64 {
        let addr = p.addr;
        let pids_seen = pids_seen.clone();
        tasks.push(tokio::spawn(async move {
            let mut c = connect(addr).await;
            let account = 1000 + i;
            for _ in 0..15 {
                let tx = c.transaction().await.unwrap();
                let pid: i32 = tx.query_one("select pg_backend_pid()", &[]).await.unwrap().get(0);
                tx.execute("update app.accounts set balance_cents = balance_cents where id = $1", &[&account])
                    .await
                    .unwrap();
                tokio::task::yield_now().await;
                let again: i32 = tx.query_one("select pg_backend_pid()", &[]).await.unwrap().get(0);
                let port: i32 = tx.query_one("select inet_server_port()", &[]).await.unwrap().get(0);
                tx.commit().await.unwrap();
                assert_eq!(pid, again, "a transaction moved between server connections");
                assert_eq!(port, port_of(&primary()), "a read-write transaction ran off the primary");
                pids_seen.lock().unwrap().insert(pid);
            }
            // A read-only transaction may run on a replica, but also stays on one connection.
            let tx = c.build_transaction().read_only(true).start().await.unwrap();
            let a: i32 = tx.query_one("select pg_backend_pid()", &[]).await.unwrap().get(0);
            let b: i32 = tx.query_one("select pg_backend_pid()", &[]).await.unwrap().get(0);
            tx.commit().await.unwrap();
            assert_eq!(a, b);
        }));
    }
    for t in tasks {
        t.await.unwrap();
    }
    assert!(p.backend("primary").opened.load(Relaxed) <= 2, "primary pool exceeded its size");
    assert!(pids_seen.lock().unwrap().len() <= 2, "48 clients were served by at most 2 primary processes");
}

/// Two thousand concurrently connected clients run statements over ten server sockets.
#[tokio::test]
async fn thousands_of_clients_share_ten_sockets() {
    cluster_test!();
    let p = start(standard()).await;
    let n = env("TS_TEST_CLIENTS", "2000").parse::<usize>().unwrap();
    let gate = Arc::new(tokio::sync::Semaphore::new(100));
    let mut clients = Vec::new();
    for _ in 0..n {
        let permit = gate.clone().acquire_owned().await.unwrap();
        let addr = p.addr;
        clients.push(tokio::spawn(async move {
            let c = connect(addr).await;
            drop(permit);
            c
        }));
    }
    let mut connected = Vec::new();
    for c in clients {
        connected.push(c.await.unwrap());
    }
    assert_eq!(p.ctx.clients.len(), n, "all clients are connected at once");
    let ok = Arc::new(AtomicU64::new(0));
    let mut tasks = Vec::new();
    for (i, c) in connected.into_iter().enumerate() {
        let ok = ok.clone();
        tasks.push(tokio::spawn(async move {
            let id = (i % 40_000) as i64 + 1;
            let r = c.query_opt("select email from app.accounts where id = $1", &[&id]).await;
            if r.is_ok() {
                ok.fetch_add(1, Relaxed);
            }
            c
        }));
    }
    let mut keep = Vec::new();
    for t in tasks {
        keep.push(t.await.unwrap());
    }
    assert_eq!(ok.load(Relaxed), n as u64);
    assert!(p.opened() <= 10, "opened {} server connections for {n} clients", p.opened());
}

// ---------------------------------------------------------------- requirement 3

#[tokio::test]
async fn reads_respect_lag_tolerance() {
    cluster_test!();
    // Only the deliberately lagging replica (3 s apply delay) besides the primary.
    let p = start(vec![backend("primary", &primary(), 2), backend("replica2", &replica2(), 2)]).await;
    tokio::time::sleep(Duration::from_secs(4)).await; // its heartbeat must have been applied once
    let lag = p.ctx.cluster.staleness_ms(p.backend("replica2")).expect("staleness known");
    assert!(lag >= 2500, "replica2 should be about 3 s stale, measured {lag} ms");

    let strict = connect_opts(p.addr, Some("-c tensock.max_lag_ms=1500")).await.unwrap();
    for _ in 0..20 {
        assert_eq!(server_port(&strict, "select inet_server_port()").await, port_of(&primary()));
    }
    let relaxed = connect_opts(p.addr, Some("-c tensock.max_lag_ms=60000")).await.unwrap();
    for _ in 0..20 {
        assert_eq!(server_port(&relaxed, "select inet_server_port()").await, port_of(&replica2()));
    }
    // A per-statement hint overrides the connection's tolerance.
    assert_eq!(
        server_port(&relaxed, "/* tensock:max_lag_ms=100 */ select inet_server_port()").await,
        port_of(&primary())
    );
    assert_eq!(server_port(&relaxed, "/* tensock:primary */ select inet_server_port()").await, port_of(&primary()));
}

#[tokio::test]
async fn read_that_writes_is_retried_on_primary() {
    cluster_test!();
    let p = start(standard()).await;
    let before = METRICS.retries.with_label_values(&["read_only_replica"]).get();
    let c = connect(p.addr).await;
    assert_eq!(server_port(&c, "select inet_server_port()").await, port_of(&replica1()), "plain reads use the replica");
    // Classified as a read; NOTIFY is refused on a standby with SQLSTATE 25006.
    c.simple_query("select pg_notify('tensock_test', 'x')").await.expect("retried on the primary");
    assert!(METRICS.retries.with_label_values(&["read_only_replica"]).get() > before);
}

// ---------------------------------------------------------------- requirement 4

/// A TCP forwarder in front of a backend that the test can cut, to inject failure.
struct Faulty {
    addr: String,
    broken: Arc<AtomicBool>,
    conns: Arc<Mutex<Vec<tokio::task::AbortHandle>>>,
}

impl Faulty {
    async fn new(target: String) -> Faulty {
        let l = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = l.local_addr().unwrap().to_string();
        let broken = Arc::new(AtomicBool::new(false));
        let conns = Arc::new(Mutex::new(Vec::new()));
        let (b, cs) = (broken.clone(), conns.clone());
        tokio::spawn(async move {
            loop {
                let Ok((mut inbound, _)) = l.accept().await else { return };
                if b.load(Relaxed) {
                    continue; // refused: dropped immediately
                }
                let target = target.clone();
                let h = tokio::spawn(async move {
                    if let Ok(mut out) = TcpStream::connect(&target).await {
                        let _ = tokio::io::copy_bidirectional(&mut inbound, &mut out).await;
                    }
                });
                cs.lock().unwrap().push(h.abort_handle());
            }
        });
        Faulty { addr, broken, conns }
    }
    fn cut(&self) {
        self.broken.store(true, Relaxed);
        for h in self.conns.lock().unwrap().drain(..) {
            h.abort();
        }
    }
    fn heal(&self) {
        self.broken.store(false, Relaxed);
    }
}

#[tokio::test]
async fn replica_failure_is_invisible_to_readers() {
    cluster_test!();
    let f = Faulty::new(replica1()).await;
    let p = start(vec![backend("primary", &primary(), 2), backend("replica1", &f.addr, 2)]).await;
    let c = connect(p.addr).await;
    assert_eq!(server_port(&c, "select inet_server_port()").await, port_of(&replica1()));

    // Cut the replica while a read is in flight, before it returns rows: the proxy retries it.
    let slow = tokio::spawn({
        let c = connect(p.addr).await;
        async move { c.query_one("select pg_sleep(0.5)::text, inet_server_port()", &[]).await.map(|r| r.get::<_, i32>(1)) }
    });
    tokio::time::sleep(Duration::from_millis(150)).await;
    f.cut();
    let port = slow.await.unwrap().expect("in-flight read survives the replica dying");
    assert_eq!(port, port_of(&primary()));

    // Later reads keep working on the primary; the session was never dropped.
    for _ in 0..10 {
        assert_eq!(server_port(&c, "select inet_server_port()").await, port_of(&primary()));
    }
    let deadline = Instant::now() + Duration::from_secs(5);
    while p.backend("replica1").up.load(Relaxed) {
        assert!(Instant::now() < deadline, "replica1 never marked down");
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    f.heal();
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        if server_port(&c, "select inet_server_port()").await == port_of(&replica1()) {
            break;
        }
        assert!(Instant::now() < deadline, "reads never returned to the healed replica");
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}

#[tokio::test]
async fn losing_the_server_mid_transaction_keeps_the_session() {
    cluster_test!();
    let p = start(vec![backend("primary", &primary(), 2)]).await;
    let c = connect(p.addr).await;
    let before: i64 = c.query_one("select balance_cents from app.accounts where id = 77", &[]).await.unwrap().get(0);
    c.batch_execute("begin; update app.accounts set balance_cents = balance_cents + 1 where id = 77").await.unwrap();
    let pid: i32 = c.query_one("select pg_backend_pid()", &[]).await.unwrap().get(0);
    direct(&primary()).await.execute("select pg_terminate_backend($1)", &[&pid]).await.unwrap();
    let err =
        c.batch_execute("update app.accounts set balance_cents = balance_cents + 1 where id = 77").await.unwrap_err();
    let code = err.code().map(|c| c.code().to_string()).unwrap_or_default();
    assert!(["08006", "57P01"].contains(&code.as_str()), "got {err:?}");
    // The client's session is still usable, and the half-done transaction was rolled back.
    let after: i64 = c.query_one("select balance_cents from app.accounts where id = 77", &[]).await.unwrap().get(0);
    assert_eq!(before, after);
}

async fn total_balance(d: &Client) -> i64 {
    d.query_one("select sum(balance_cents)::int8 from app.accounts", &[]).await.unwrap().get(0)
}

/// Bank invariant under chaos: transfers in transactions while server connections are killed
/// at random. Money is never created or destroyed, and every client stays connected.
#[tokio::test]
async fn bank_invariant_holds_while_connections_are_killed() {
    cluster_test!();
    let p = start(vec![backend("primary", &primary(), 4), backend("replica1", &replica1(), 2)]).await;
    let d = direct(&primary()).await;
    let before = total_balance(&d).await;
    let stop = Arc::new(AtomicBool::new(false));
    let (committed, failed) = (Arc::new(AtomicU64::new(0)), Arc::new(AtomicU64::new(0)));
    let mut tasks = Vec::new();
    for w in 0..24i64 {
        let (addr, stop, committed, failed) = (p.addr, stop.clone(), committed.clone(), failed.clone());
        tasks.push(tokio::spawn(async move {
            let c = connect(addr).await;
            let mut n = 0i64;
            while !stop.load(Relaxed) {
                n += 1;
                let (from, to) = (1 + (w * 7 + n) % 200, 1 + (w * 13 + n * 3 + 1) % 200);
                if from == to {
                    continue;
                }
                let sql = format!(
                    "begin;
                     update app.accounts set balance_cents = balance_cents - 3 where id = {from};
                     update app.accounts set balance_cents = balance_cents + 3 where id = {to};
                     insert into app.transfers (from_account, to_account, amount_cents, idempotency_key)
                       values ({from}, {to}, 3, md5('{w}-{n}-' || clock_timestamp())::uuid);
                     commit;"
                );
                match c.batch_execute(&sql).await {
                    Ok(_) => committed.fetch_add(1, Relaxed),
                    Err(_) => failed.fetch_add(1, Relaxed),
                };
                if c.is_closed() {
                    panic!("client session was dropped");
                }
            }
        }));
    }
    let mut killed = 0;
    for _ in 0..15 {
        tokio::time::sleep(Duration::from_millis(200)).await;
        killed += terminate_pooled(&primary()).await;
    }
    stop.store(true, Relaxed);
    for t in tasks {
        t.await.unwrap();
    }
    assert!(killed > 0 && failed.load(Relaxed) > 0, "chaos must actually hit transactions");
    assert!(committed.load(Relaxed) > 100, "work still got done under chaos");
    assert_eq!(total_balance(&d).await, before, "money was created or destroyed");
}

// ---------------------------------------------------------------- requirement 5

#[tokio::test]
async fn prepared_statements_survive_transaction_pooling() {
    cluster_test!();
    let p = start(vec![backend("primary", &primary(), 2), backend("replica1", &replica1(), 2)]).await;
    let a = connect(p.addr).await;
    let add = a.prepare("select $1::int4 + 1").await.unwrap();
    let bal = a.prepare("select balance_cents from app.accounts where id = $1").await.unwrap();
    // Other clients churn the same few server connections with their own statements.
    let mut churn = Vec::new();
    for i in 0..6 {
        let addr = p.addr;
        churn.push(tokio::spawn(async move {
            let c = connect(addr).await;
            let s = c.prepare(&format!("select $1::int4 * {}", i + 2)).await.unwrap();
            for j in 0..100 {
                let v: i32 = c.query_one(&s, &[&j]).await.unwrap().get(0);
                assert_eq!(v, j * (i + 2));
            }
        }));
    }
    for j in 0..200i32 {
        let v: i32 = a.query_one(&add, &[&j]).await.unwrap().get(0);
        assert_eq!(v, j + 1);
        a.query_opt(&bal, &[&(j as i64 + 1)]).await.unwrap();
    }
    for t in churn {
        t.await.unwrap();
    }
    // Every server connection dies; the statement is re-prepared on whatever connection is next.
    terminate_pooled(&primary()).await;
    terminate_pooled(&replica1()).await;
    tokio::time::sleep(Duration::from_millis(100)).await;
    let mut ok = 0;
    for j in 0..20i32 {
        if let Ok(r) = a.query_one(&add, &[&j]).await {
            assert_eq!(r.get::<_, i32>(0), j + 1);
            ok += 1;
        }
    }
    assert!(ok >= 19, "statements stopped working after their server connections died ({ok}/20)");
    // Inside a transaction too, and after the client closes and re-creates statements.
    let mut a = a;
    drop(add);
    let tx = a.transaction().await.unwrap();
    let s = tx.prepare("select $1::text || '!'").await.unwrap();
    let v: String = tx.query_one(&s, &[&"hi"]).await.unwrap().get(0);
    tx.commit().await.unwrap();
    assert_eq!(v, "hi!");
}

// ---------------------------------------------------------------- differential and protocol

fn render(msgs: Result<Vec<SimpleQueryMessage>, tokio_postgres::Error>) -> String {
    match msgs {
        Err(e) => format!("ERROR {}", e.code().map(|c| c.code()).unwrap_or("?")),
        Ok(msgs) => msgs
            .iter()
            .map(|m| match m {
                SimpleQueryMessage::Row(r) => {
                    (0..r.len()).map(|i| r.get(i).unwrap_or("NULL").to_string()).collect::<Vec<_>>().join("|")
                }
                SimpleQueryMessage::CommandComplete(n) => format!("OK {n}"),
                _ => String::new(),
            })
            .collect::<Vec<_>>()
            .join("\n"),
    }
}

/// The same statements, directly against the primary and through the proxy, give identical
/// results, including errors and their SQLSTATEs.
#[tokio::test]
async fn differential_against_direct_connection() {
    cluster_test!();
    let p = start(vec![backend("primary", &primary(), 2)]).await;
    let via = connect(p.addr).await;
    let d = direct(&primary()).await;
    let cases = [
        "select id, sku, name, price_cents from app.products order by id limit 5",
        "select 1; select 'two', null; select 3::numeric / 7",
        "select 'naïve café ✓', E'tab\\there', ''",
        "select * from app.orders where false",
        "select 1/0",
        "selec 1",
        "select * from app.no_such_table",
        "begin; select 1; rollback",
        "begin; select 1/0; commit",
        "rollback",
        "insert into app.accounts (id, email, region, created_at) values (1, 'dup@example.com', 'eu', now())",
        "",
        "select count(*), min(created_at)::text, max(amount_cents) from app.orders",
        "with s as (select region, count(*) n from app.accounts group by region) select * from s order by region",
    ];
    for sql in cases {
        assert_eq!(render(via.simple_query(sql).await), render(d.simple_query(sql).await), "differs for {sql:?}");
    }
    for id in [1i64, 42, 49_000, -1] {
        let a = via.query("select id, email, region from app.accounts where id = $1", &[&id]).await.unwrap();
        let b = d.query("select id, email, region from app.accounts where id = $1", &[&id]).await.unwrap();
        let s = |rows: &[tokio_postgres::Row]| {
            rows.iter().map(|r| format!("{:?}{:?}", r.get::<_, i64>(0), r.get::<_, String>(1))).collect::<Vec<_>>()
        };
        assert_eq!(s(&a), s(&b));
    }
}

#[tokio::test]
async fn cancel_requests_reach_the_server() {
    cluster_test!();
    let p = start(vec![backend("primary", &primary(), 2)]).await;
    let c = connect(p.addr).await;
    c.simple_query("/* tensock:primary */ select 1").await.unwrap(); // warm a server connection
    let token = c.cancel_token();
    let started = Instant::now();
    let q = tokio::spawn(async move { c.simple_query("/* tensock:primary */ select pg_sleep(10)").await });
    tokio::time::sleep(Duration::from_millis(300)).await;
    token.cancel_query(NoTls).await.unwrap();
    let err = q.await.unwrap().unwrap_err();
    assert_eq!(err.code().map(|c| c.code()), Some("57014"));
    assert!(started.elapsed() < Duration::from_secs(5));
}

#[tokio::test]
async fn startup_is_validated() {
    cluster_test!();
    let p = start(vec![backend("primary", &primary(), 1)]).await;
    let mut cfg = tokio_postgres::Config::new();
    cfg.host("127.0.0.1").port(p.addr.port()).user("app").password("wrong").dbname("shop");
    let e = cfg.connect(NoTls).await.err().expect("bad password refused");
    assert_eq!(e.code().map(|c| c.code()), Some("28P01"));
    cfg.user("nobody").password(CLIENT_PASSWORD);
    assert_eq!(cfg.connect(NoTls).await.err().unwrap().code().map(|c| c.code()), Some("28P01"));
    cfg.user("app").dbname("postgres");
    assert_eq!(cfg.connect(NoTls).await.err().unwrap().code().map(|c| c.code()), Some("3D000"));
    let e = connect_opts(p.addr, Some("-c search_path=evil")).await.err().unwrap();
    assert_eq!(e.code().map(|c| c.code()), Some("0A000"));
    // Session state is refused with PostgreSQL semantics: the transaction becomes aborted.
    let c = connect(p.addr).await;
    let e = c.batch_execute("begin; set role postgres").await.unwrap_err();
    assert_eq!(e.code().map(|c| c.code()), Some("0A000"));
    let e = c.simple_query("select 1").await.unwrap_err();
    assert_eq!(e.code().map(|c| c.code()), Some("25P02"), "in failed transaction");
    c.batch_execute("rollback").await.unwrap();
    c.simple_query("select 1").await.unwrap();
}
