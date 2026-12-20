//! One client connection: startup and authentication, then the transaction-pooling loop.
//!
//! The invariant that matters: a server connection is attached when a batch needs one and is
//! released only when the server itself says it is idle — ReadyForQuery with status 'I' and no
//! response still owed to the client. Every statement of a transaction therefore runs on the
//! server connection that ran its first statement, whatever the classifier thought of the SQL.
//!
//! Prepared statements survive transaction pooling by renaming: a client's statement name maps
//! to a content-addressed server name (`ts_` + hash of query and parameter types). Each server
//! connection remembers which names it has; when a Bind or Describe lands on one that lacks the
//! statement, the proxy injects the Parse first and swallows its ParseComplete. When a client
//! re-parses a statement the server already has, the proxy skips the Parse and answers
//! ParseComplete itself, in order. A FIFO of expected responses keeps all of this in sequence.

use std::collections::{HashMap, VecDeque};
use std::io;
use std::net::SocketAddr;
use std::sync::Arc;
use std::sync::atomic::Ordering::Relaxed;
use std::time::Duration;

use bytes::BytesMut;
use sha2::{Digest, Sha256};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpStream;
use tokio::net::tcp::{OwnedReadHalf, OwnedWriteHalf};
use tracing::Instrument;

use crate::auth::{ScramServer, Verifier};
use crate::classify::{self, Analysis};
use crate::clients::{ClientInfo, Phase, Registry};
use crate::config::Config;
use crate::metrics::METRICS;
use crate::pool::{Backend, Cluster, Lease, PoolError, ReplicaPick, RouteError};
use crate::protocol::{self as p, FrameReader, Msg, Startup, invalid};

const STARTUP_TIMEOUT: Duration = Duration::from_secs(10);
/// Responses withheld from the client while a read batch can still be retried elsewhere.
const RETRY_HOLD_BYTES: usize = 64 * 1024;
const MAX_RETRIES: u32 = 2;

pub struct Ctx {
    pub cfg: Arc<Config>,
    pub cluster: Arc<Cluster>,
    pub clients: Registry,
}

struct Stmt {
    query: String,
    param_types: Vec<u8>,
    server_name: String,
    analysis: Analysis,
    fingerprint: String,
}

#[derive(Clone, Copy, PartialEq, Debug)]
enum Kind {
    Parse,
    Bind,
    Describe,
    Execute,
    Close,
    Sync,
    /// Simple Query or FunctionCall: everything up to ReadyForQuery belongs to it.
    Simple,
}

/// One response the server (or the proxy) owes the client, in order.
struct Expect {
    kind: Kind,
    /// Response to a message the proxy injected: not shown to the client.
    suppress: bool,
    /// The proxy answers this itself (ParseComplete / CloseComplete) when it reaches the head.
    synth: bool,
    /// Server statement name this Parse registers; forgotten if the Parse never ran.
    prepared: Option<String>,
}

impl Expect {
    fn pass(kind: Kind) -> Expect {
        Expect { kind, suppress: false, synth: false, prepared: None }
    }
}

fn terminal(kind: Kind, tag: u8) -> bool {
    match kind {
        Kind::Parse => tag == b'1',
        Kind::Bind => tag == b'2',
        Kind::Close => tag == b'3',
        Kind::Describe => matches!(tag, b'T' | b'n'),
        Kind::Execute => matches!(tag, b'C' | b'I' | b's'),
        Kind::Sync | Kind::Simple => tag == b'Z',
    }
}

/// While a read batch is retryable: what was sent, and what is withheld from the client.
struct Window {
    msgs: Vec<Msg>,
    held: Vec<Msg>,
    held_bytes: usize,
    attempt: u32,
}

struct Attached {
    lease: Lease,
    queue: VecDeque<Expect>,
    /// The server is discarding messages until Sync after an error.
    skipping: bool,
    /// The client's unnamed statement exists on this server connection.
    unnamed_ok: bool,
    status: u8,
    sout: BytesMut,
    window: Option<Window>,
    read_route: bool,
}

#[derive(Default)]
struct Retry {
    force_primary: bool,
    exclude: Option<String>,
    attempt: u32,
}

pub struct Session {
    ctx: Arc<Ctx>,
    info: Arc<ClientInfo>,
    cr: FrameReader<OwnedReadHalf>,
    cw: OwnedWriteHalf,
    out: BytesMut,
    stmts: HashMap<String, Arc<Stmt>>,
    unnamed: Option<Arc<Stmt>>,
    last_bound: Option<Arc<Stmt>>,
    pending: Vec<Msg>,
    pending_bytes: usize,
    /// After the proxy failed an extended-protocol batch that had no Sync yet, drop messages
    /// until the client's Sync, mirroring the server's own error recovery.
    skip_until_sync: bool,
    /// The server connection died while the client sat inside a transaction with nothing in
    /// flight; its next request is answered with this error.
    lost: Option<String>,
    att: Option<Attached>,
}

pub async fn serve(stream: TcpStream, peer: SocketAddr, ctx: Arc<Ctx>) {
    let _ = stream.set_nodelay(true);
    let (r, w) = stream.into_split();
    match startup(r, w, peer, &ctx).await {
        Ok(Some(mut s)) => {
            let span = tracing::info_span!("client", client_id = s.info.id);
            async {
                tracing::debug!(peer = %peer, user = %s.info.user, "client authenticated");
                if let Err(e) = s.run().await {
                    tracing::debug!(error = %e, "client session ended with error");
                }
                s.finish().await;
            }
            .instrument(span)
            .await;
        }
        Ok(None) => {}
        Err(e) => tracing::debug!(peer = %peer, error = %e, "startup failed"),
    }
}

fn parse_options(opts: &str) -> Result<Option<u64>, String> {
    let mut lag = None;
    let mut toks = opts.split_whitespace();
    while let Some(t) = toks.next() {
        let kv = if t == "-c" {
            toks.next().ok_or("-c without a setting")?
        } else if let Some(r) = t.strip_prefix("-c").or_else(|| t.strip_prefix("--")) {
            r
        } else {
            return Err(format!("unsupported startup option {t:?}"));
        };
        let (k, v) = kv.split_once('=').ok_or_else(|| format!("startup option {kv:?} must be name=value"))?;
        match k {
            "tensock.max_lag_ms" => {
                lag = Some(v.parse().map_err(|_| format!("tensock.max_lag_ms={v:?} is not a number"))?)
            }
            _ => {
                return Err(format!(
                    "startup option {k} is not supported: server connections are shared, so per-session settings cannot be applied"
                ));
            }
        }
    }
    Ok(lag)
}

async fn reject(w: &mut OwnedWriteHalf, reason: &str, code: &str, msg: &str) -> io::Result<Option<Session>> {
    METRICS.clients_rejected.with_label_values(&[reason]).inc();
    w.write_all(&p::fatal_response(code, msg).frame).await?;
    Ok(None)
}

async fn read_auth(reader: &mut FrameReader<OwnedReadHalf>) -> io::Result<Msg> {
    let m = reader.next().await?.ok_or_else(|| invalid("client left during authentication"))?;
    if m.tag() != b'p' {
        return Err(invalid("expected a SASL response"));
    }
    Ok(m)
}

async fn startup(
    mut r: OwnedReadHalf,
    mut w: OwnedWriteHalf,
    peer: SocketAddr,
    ctx: &Arc<Ctx>,
) -> io::Result<Option<Session>> {
    let cfg = &ctx.cfg;
    let negotiated = tokio::time::timeout(STARTUP_TIMEOUT, async {
        for _ in 0..3 {
            match p::read_startup(&mut r).await? {
                // No TLS at the proxy (see docs/decisions.md): say so and let the client decide.
                Startup::Ssl | Startup::Gss => w.write_all(b"N").await?,
                Startup::Cancel { pid, secret } => {
                    forward_cancel(&ctx.clients, pid, secret).await;
                    return Ok(None);
                }
                Startup::Params(params) => return Ok(Some(params)),
            }
        }
        Err(invalid("too many negotiation requests"))
    })
    .await
    .map_err(|_| invalid("startup timed out"))??;
    let Some(params) = negotiated else { return Ok(None) };

    let user = params["user"].clone();
    let database = params.get("database").cloned().unwrap_or_else(|| user.clone());
    if database != cfg.database {
        return reject(&mut w, "database", "3D000", &format!("database \"{database}\" is not served by this proxy"))
            .await;
    }
    if let Some(enc) = params.get("client_encoding")
        && !matches!(enc.to_ascii_uppercase().replace('-', "").as_str(), "UTF8" | "UNICODE")
    {
        return reject(
                &mut w,
                "encoding",
                "22023",
                &format!("client_encoding {enc} is not supported; server connections are shared and use UTF8 (set PGCLIENTENCODING=UTF8)"),
            )
            .await;
    }
    let max_lag = match parse_options(params.get("options").map_or("", |s| s.as_str())) {
        Ok(lag) => lag.unwrap_or(cfg.default_max_lag_ms),
        Err(msg) => return reject(&mut w, "options", "0A000", &msg).await,
    };
    if ctx.clients.len() >= cfg.max_clients {
        return reject(&mut w, "max_clients", "53300", &format!("too many clients (limit {})", cfg.max_clients)).await;
    }

    // SCRAM-SHA-256. Unknown users run the same exchange against a decoy and fail at the end.
    let verifier = match cfg.client_users.get(&user) {
        Some(v) => Verifier::parse(v).map_err(|e| invalid(e.to_string()))?,
        None => Verifier::decoy(),
    };
    let mut reader = FrameReader::new(r, 16 * 1024);
    let authed = tokio::time::timeout(STARTUP_TIMEOUT, async {
        w.write_all(&p::auth(10, b"SCRAM-SHA-256\0\0").frame).await?;
        let m = read_auth(&mut reader).await?;
        let (mech, rest) = p::cstr(m.body())?;
        if mech != "SCRAM-SHA-256" || rest.len() < 4 {
            return Ok(None);
        }
        let first = std::str::from_utf8(&rest[4..]).map_err(|_| invalid("SASL data is not UTF-8"))?;
        let Ok(server) = ScramServer::first(verifier, first) else { return Ok(None) };
        w.write_all(&p::auth(11, server.server_first().as_bytes()).frame).await?;
        let m = read_auth(&mut reader).await?;
        let fin = std::str::from_utf8(m.body()).map_err(|_| invalid("SASL data is not UTF-8"))?;
        Ok::<_, io::Error>(server.finish(fin).ok())
    })
    .await
    .map_err(|_| invalid("authentication timed out"))??;
    let Some(server_final) = authed.filter(|_| cfg.client_users.contains_key(&user)) else {
        return reject(&mut w, "auth", "28P01", &format!("password authentication failed for user \"{user}\"")).await;
    };

    let app_name = params.get("application_name").cloned().unwrap_or_default();
    let info = ctx.clients.register(&user, &app_name, &peer.to_string(), max_lag);
    METRICS.clients.inc();
    METRICS.clients_total.inc();
    let mut out = BytesMut::new();
    out.extend_from_slice(&p::auth(12, server_final.as_bytes()).frame);
    out.extend_from_slice(&p::auth(0, &[]).frame);
    for (k, v) in ctx.cluster.params() {
        let v = match k.as_str() {
            "application_name" => app_name.clone(),
            "session_authorization" => user.clone(),
            _ => v,
        };
        out.extend_from_slice(&p::parameter_status(&k, &v).frame);
    }
    out.extend_from_slice(&p::backend_key_data(info.id as i32, info.secret).frame);
    out.extend_from_slice(&p::ready_for_query(b'I').frame);
    w.write_all(&out).await?;
    out.clear();
    reader.set_max(cfg.max_message_bytes);
    Ok(Some(Session {
        ctx: ctx.clone(),
        info,
        cr: reader,
        cw: w,
        out,
        stmts: HashMap::new(),
        unnamed: None,
        last_bound: None,
        pending: Vec::new(),
        pending_bytes: 0,
        skip_until_sync: false,
        lost: None,
        att: None,
    }))
}

/// A CancelRequest names the proxy's key for the client; forward it with the server's key for
/// the connection the client holds right now. Nothing is sent if the client holds none.
async fn forward_cancel(clients: &Registry, pid: i32, secret: i32) {
    let Some(c) = clients.get(pid as u64) else { return };
    if c.secret != secret {
        return;
    }
    let target = c.live.lock().unwrap().cancel_target.clone();
    let Some((addr, spid, ssecret)) = target else { return };
    if let Ok(Ok(mut s)) = tokio::time::timeout(Duration::from_secs(2), TcpStream::connect(&addr)).await {
        let _ = s.write_all(&p::cancel_message(spid, ssecret)).await;
        let _ = s.read(&mut [0u8; 1]).await;
        tracing::info!(client_id = c.id, backend = %addr, "forwarded cancel request");
    }
}

fn server_name(query: &str, param_types: &[u8]) -> String {
    let mut h = Sha256::new();
    h.update(query.as_bytes());
    h.update([0]);
    h.update(param_types);
    let d = h.finalize();
    let hex: String = d[..16].iter().map(|b| format!("{b:02x}")).collect();
    format!("ts_{hex}")
}

const FORBIDDEN_SQL: &str = "DO $tensock$BEGIN RAISE EXCEPTION USING ERRCODE = '0A000', MESSAGE = 'tensock: ";

/// A forbidden statement is replaced by one that fails on the server with our message, so the
/// failure has exactly PostgreSQL's semantics (a transaction in progress becomes aborted).
fn refusal_sql(why: &str) -> String {
    format!("{FORBIDDEN_SQL}{}'; END$tensock$", why.replace('\'', ""))
}

enum Ev {
    Terminate,
    Client(io::Result<Option<Msg>>),
    Server(io::Result<Option<Msg>>),
}

async fn next_server(att: &mut Option<Attached>) -> io::Result<Option<Msg>> {
    match att {
        Some(a) => a.lease.conn().reader.next().await,
        None => std::future::pending().await,
    }
}

impl Session {
    async fn run(&mut self) -> io::Result<()> {
        loop {
            self.flush().await?;
            let ev = tokio::select! {
                biased;
                _ = self.info.terminate.notified() => Ev::Terminate,
                m = next_server(&mut self.att) => Ev::Server(m),
                m = self.cr.next() => Ev::Client(m),
            };
            match ev {
                Ev::Terminate => {
                    self.out.extend_from_slice(
                        &p::fatal_response("57P01", "terminating connection due to administrator command").frame,
                    );
                    self.cw.write_all(&self.out).await?;
                    return Ok(());
                }
                Ev::Client(Ok(Some(m))) if m.tag() == b'X' => return Ok(()),
                Ev::Client(Ok(Some(m))) => self.on_client(m).await?,
                Ev::Client(Ok(None)) => return Ok(()),
                Ev::Client(Err(e)) => {
                    if e.kind() == io::ErrorKind::InvalidData {
                        METRICS.errors.with_label_values(&["08P01"]).inc();
                        let fatal = p::fatal_response("08P01", &format!("protocol violation: {e}"));
                        let _ = self.cw.write_all(&fatal.frame).await;
                    }
                    return Err(e);
                }
                Ev::Server(Ok(Some(m))) => self.on_server(m).await?,
                Ev::Server(Ok(None)) => self.on_server_lost("server closed the connection".into()).await?,
                Ev::Server(Err(e)) => self.on_server_lost(e.to_string()).await?,
            }
        }
    }

    /// Write buffered output, batching: to the client once no further complete server message
    /// is buffered, to the server once no further complete client message is buffered.
    async fn flush(&mut self) -> io::Result<()> {
        let server_busy = self.att.as_ref().is_some_and(|a| a.lease.conn_ref().reader.has_frame());
        if !self.out.is_empty() && !server_busy {
            self.cw.write_all(&self.out).await?;
            self.out.clear();
        }
        let client_busy = self.cr.has_frame();
        if let Some(a) = &mut self.att
            && !a.sout.is_empty()
            && !client_busy
        {
            if let Err(e) = a.lease.conn().writer.write_all(&a.sout).await {
                return self.on_server_lost(e.to_string()).await;
            }
            a.sout.clear();
        }
        Ok(())
    }

    async fn on_client(&mut self, m: Msg) -> io::Result<()> {
        if let Some(a) = &mut self.att {
            // The client is sending more before the batch finished: no longer retryable.
            if let Some(w) = a.window.take() {
                release_held(&mut self.out, w);
            }
            return self.forward(m);
        }
        if let Some(msg) = self.lost.take() {
            return self.fail_batch(std::slice::from_ref(&m), "08006", &msg);
        }
        if self.skip_until_sync {
            if m.tag() == b'S' {
                self.skip_until_sync = false;
                self.out.extend_from_slice(&p::ready_for_query(b'I').frame);
            }
            return Ok(());
        }
        match m.tag() {
            b'Q' | b'F' => self.dispatch(vec![m], Retry::default()).await,
            b'P' | b'B' | b'D' | b'E' | b'C' => {
                self.pending_bytes += m.frame.len();
                if self.pending_bytes > self.ctx.cfg.max_message_bytes {
                    return Err(invalid("extended-protocol batch exceeds TS_MAX_MESSAGE_BYTES without Sync or Flush"));
                }
                self.pending.push(m);
                Ok(())
            }
            b'S' | b'H' => {
                self.pending.push(m);
                self.pending_bytes = 0;
                let batch = std::mem::take(&mut self.pending);
                if self.answer_locally(&batch)? {
                    return Ok(());
                }
                self.dispatch(batch, Retry::default()).await
            }
            // CopyData/CopyDone/CopyFail outside COPY are ignored, as the server does.
            b'd' | b'c' | b'f' => Ok(()),
            other => Err(invalid(format!("unexpected message type {:?}", other as char))),
        }
    }

    /// A batch of only Close(statement) and Sync/Flush needs no server: statements are shared
    /// per server connection and live as long as it does, so closing one is bookkeeping.
    fn answer_locally(&mut self, batch: &[Msg]) -> io::Result<bool> {
        for m in batch {
            match m.tag() {
                b'S' | b'H' => {}
                b'C' => {
                    let (kind, name) = p::parse_target(m.body())?;
                    if kind != b'S' || name.is_empty() {
                        return Ok(false);
                    }
                }
                _ => return Ok(false),
            }
        }
        for m in batch {
            match m.tag() {
                b'C' => {
                    let (_, name) = p::parse_target(m.body())?;
                    self.stmts.remove(name);
                    self.out.extend_from_slice(&p::close_complete().frame);
                }
                b'S' => self.out.extend_from_slice(&p::ready_for_query(b'I').frame),
                _ => {}
            }
        }
        self.info.prepared.store(self.stmts.len() as u64, Relaxed);
        Ok(true)
    }

    /// Whether the batch may run on a replica, and any per-statement lag hint.
    fn route_info(&self, batch: &[Msg]) -> io::Result<(bool, Option<u64>)> {
        let (mut eligible, mut lag, mut any) = (true, None, false);
        let mut parsed: HashMap<String, Analysis> = HashMap::new();
        let mut consider = |a: &Analysis, eligible: &mut bool| {
            *eligible &= a.replica_eligible();
            lag = lag.or(a.max_lag_ms);
        };
        for m in batch {
            match m.tag() {
                b'Q' => {
                    consider(&classify::analyze(p::parse_query(m.body())?), &mut eligible);
                    any = true;
                }
                b'F' => eligible = false,
                b'P' => {
                    let parse = p::parse_parse(m.body())?;
                    let a = classify::analyze(parse.query);
                    consider(&a, &mut eligible);
                    parsed.insert(parse.name.to_string(), a);
                    any = true;
                }
                b'B' => {
                    let (_, stmt, _) = p::parse_bind(m.body())?;
                    if !parsed.contains_key(stmt) {
                        let known = if stmt.is_empty() { self.unnamed.as_ref() } else { self.stmts.get(stmt) };
                        match known {
                            Some(s) => consider(&s.analysis, &mut eligible),
                            None => eligible = false,
                        }
                    }
                    any = true;
                }
                _ => {}
            }
        }
        Ok((eligible && any, lag))
    }

    fn choose(
        &self,
        eligible: bool,
        max_lag: u64,
        exclude: Option<&str>,
    ) -> Result<(Arc<Backend>, &'static str), (&'static str, String)> {
        let cluster = &self.ctx.cluster;
        if eligible {
            match cluster.pick_replica(max_lag, exclude) {
                ReplicaPick::Replica(b) => return Ok((b, "replica_read")),
                ReplicaPick::TooStale => {
                    METRICS.lag_rejections.with_label_values(&["too_stale"]).inc();
                    self.info.lag_fallbacks.fetch_add(1, Relaxed);
                }
                ReplicaPick::NoneUp => METRICS.lag_rejections.with_label_values(&["no_replica_up"]).inc(),
            }
        }
        match cluster.primary() {
            Ok(b) if exclude == Some(b.name.as_str()) => {
                Err(("08006", format!("backend {} failed and no other backend can serve this read", b.name)))
            }
            Ok(b) => Ok((b, if eligible { "primary_read_fallback" } else { "primary" })),
            Err(RouteError::NoPrimary) if eligible => {
                Err(("57P03", format!("no replica is within max_lag_ms={max_lag} and the primary is unavailable")))
            }
            Err(RouteError::NoPrimary) => Err((
                "57P03",
                "the primary is unavailable; writes are refused until a backend reports it is not in recovery".into(),
            )),
            Err(RouteError::SplitBrain(names)) => Err((
                "57P03",
                format!(
                    "more than one backend reports it is writable ({}); refusing to route until only one does",
                    names.join(", ")
                ),
            )),
        }
    }

    /// Pick a backend for a batch, attach a server connection and forward the batch.
    async fn dispatch(&mut self, batch: Vec<Msg>, mut retry: Retry) -> io::Result<()> {
        let (eligible, hint) = self.route_info(&batch)?;
        let eligible = eligible && !retry.force_primary;
        let max_lag = hint.unwrap_or_else(|| self.info.max_lag_ms.load(Relaxed));
        loop {
            let (backend, kind) = match self.choose(eligible, max_lag, retry.exclude.as_deref()) {
                Ok(b) => b,
                Err((code, msg)) => return self.fail_batch(&batch, code, &msg),
            };
            if !self.out.is_empty() {
                self.cw.write_all(&self.out).await?;
                self.out.clear();
            }
            self.info.set_phase(Phase::Waiting, Some(&backend.name));
            let lease = match backend.checkout(&self.ctx.cfg).await {
                Ok(l) => l,
                Err(e) => {
                    let (code, msg) = match &e {
                        PoolError::Timeout { waited, size } => (
                            "53300",
                            format!(
                                "timed out after {waited:?} waiting for one of {size} server connections to {}",
                                backend.name
                            ),
                        ),
                        PoolError::Down(why) => ("57P03", format!("backend {} is down: {why}", backend.name)),
                        PoolError::Connect(why) => {
                            ("08006", format!("could not connect to backend {}: {why}", backend.name))
                        }
                    };
                    let retryable = eligible && !matches!(e, PoolError::Timeout { .. });
                    if retryable && retry.attempt < MAX_RETRIES {
                        METRICS.retries.with_label_values(&["checkout_failed"]).inc();
                        retry.attempt += 1;
                        retry.exclude = Some(backend.name.clone());
                        continue;
                    }
                    return self.fail_batch(&batch, code, &msg);
                }
            };
            METRICS.routed.with_label_values(&[&backend.name, kind]).inc();
            METRICS.transactions.with_label_values(&[&backend.name]).inc();
            self.info.transactions.fetch_add(1, Relaxed);
            if kind == "replica_read" {
                self.info.replica_routes.fetch_add(1, Relaxed)
            } else {
                self.info.primary_routes.fetch_add(1, Relaxed)
            };
            self.info.set_phase(Phase::Active, Some(&backend.name));
            {
                let c = lease.conn_ref();
                self.info.live.lock().unwrap().cancel_target = Some((backend.addr.clone(), c.pid, c.secret));
            }
            self.att = Some(Attached {
                lease,
                queue: VecDeque::new(),
                skipping: false,
                unnamed_ok: false,
                status: b'I',
                sout: BytesMut::new(),
                window: eligible.then(|| Window {
                    msgs: batch.clone(),
                    held: Vec::new(),
                    held_bytes: 0,
                    attempt: retry.attempt,
                }),
                read_route: eligible,
            });
            for m in batch {
                self.forward(m)?;
            }
            return Ok(());
        }
    }

    /// Answer a batch the proxy could not route with an error, keeping the session usable.
    fn fail_batch(&mut self, batch: &[Msg], code: &str, msg: &str) -> io::Result<()> {
        METRICS.errors.with_label_values(&[code]).inc();
        self.info.errors.fetch_add(1, Relaxed);
        tracing::warn!(sqlstate = code, error = msg, "batch failed in proxy");
        self.out.extend_from_slice(&p::error_response(code, msg, None).frame);
        let answered = batch.iter().any(|m| matches!(m.tag(), b'S' | b'Q' | b'F'));
        if answered {
            self.out.extend_from_slice(&p::ready_for_query(b'I').frame);
        } else {
            self.skip_until_sync = true;
        }
        self.info.set_phase(Phase::Idle, None);
        Ok(())
    }

    /// Forward one client message to the attached server, rewriting statement names and
    /// queuing what the client should get back.
    fn forward(&mut self, m: Msg) -> io::Result<()> {
        let Session { att, stmts, unnamed, last_bound, info, ctx, .. } = self;
        let a = att.as_mut().expect("forward needs an attached server");
        let tag = m.tag();
        if a.skipping && tag != b'S' {
            return Ok(());
        }
        match tag {
            b'Q' => {
                let q = p::parse_query(m.body())?;
                info.statements.fetch_add(1, Relaxed);
                info.live.lock().unwrap().last_statement = Some(classify::fingerprint(q));
                match classify::rewrite_forbidden(q, refusal_sql) {
                    Some(q) => a.sout.extend_from_slice(&p::build_query(&q).frame),
                    None => a.sout.extend_from_slice(&m.frame),
                }
                a.queue.push_back(Expect::pass(Kind::Simple));
            }
            b'F' => {
                a.sout.extend_from_slice(&m.frame);
                a.queue.push_back(Expect::pass(Kind::Simple));
            }
            b'P' => {
                let parse = p::parse_parse(m.body())?;
                let analysis = classify::analyze(parse.query);
                let query =
                    classify::rewrite_forbidden(parse.query, refusal_sql).unwrap_or_else(|| parse.query.to_string());
                let named = !parse.name.is_empty();
                let stmt = Arc::new(Stmt {
                    server_name: if named { server_name(&query, parse.param_types) } else { String::new() },
                    fingerprint: classify::fingerprint(parse.query),
                    query,
                    param_types: parse.param_types.to_vec(),
                    analysis,
                });
                if !named {
                    a.sout.extend_from_slice(&p::build_parse("", &stmt.query, &stmt.param_types).frame);
                    a.queue.push_back(Expect::pass(Kind::Parse));
                    a.unnamed_ok = true;
                    *unnamed = Some(stmt);
                } else {
                    let conn = a.lease.conn();
                    if conn.prepared.contains(&stmt.server_name) {
                        a.queue.push_back(Expect { kind: Kind::Parse, suppress: false, synth: true, prepared: None });
                    } else {
                        conn.prepared.insert(stmt.server_name.clone());
                        a.sout.extend_from_slice(
                            &p::build_parse(&stmt.server_name, &stmt.query, &stmt.param_types).frame,
                        );
                        a.queue.push_back(Expect {
                            kind: Kind::Parse,
                            suppress: false,
                            synth: false,
                            prepared: Some(stmt.server_name.clone()),
                        });
                    }
                    stmts.insert(parse.name.to_string(), stmt);
                    info.prepared.store(stmts.len() as u64, Relaxed);
                }
            }
            b'B' => {
                let (portal, name, rest) = p::parse_bind(m.body())?;
                let target = ensure_prepared(a, stmts, unnamed, name);
                *last_bound = if name.is_empty() { unnamed.clone() } else { stmts.get(name).cloned() };
                a.sout.extend_from_slice(&p::build_bind(portal, &target, rest).frame);
                a.queue.push_back(Expect::pass(Kind::Bind));
            }
            b'D' => {
                let (kind, name) = p::parse_target(m.body())?;
                if kind == b'S' {
                    let target = ensure_prepared(a, stmts, unnamed, name);
                    a.sout.extend_from_slice(&p::build_target(b'D', b'S', &target).frame);
                } else {
                    a.sout.extend_from_slice(&m.frame);
                }
                a.queue.push_back(Expect::pass(Kind::Describe));
            }
            b'C' => {
                let (kind, name) = p::parse_target(m.body())?;
                if kind == b'S' && !name.is_empty() {
                    // Server statements are shared and content-addressed: forget the client's name only.
                    stmts.remove(name);
                    info.prepared.store(stmts.len() as u64, Relaxed);
                    a.queue.push_back(Expect { kind: Kind::Close, suppress: false, synth: true, prepared: None });
                } else {
                    a.sout.extend_from_slice(&m.frame);
                    a.queue.push_back(Expect::pass(Kind::Close));
                }
            }
            b'E' => {
                info.statements.fetch_add(1, Relaxed);
                if let Some(s) = last_bound.as_ref() {
                    info.live.lock().unwrap().last_statement = Some(s.fingerprint.clone());
                }
                a.sout.extend_from_slice(&m.frame);
                a.queue.push_back(Expect::pass(Kind::Execute));
            }
            b'S' => {
                a.sout.extend_from_slice(&m.frame);
                a.queue.push_back(Expect::pass(Kind::Sync));
                a.skipping = false;
            }
            b'H' | b'd' | b'c' | b'f' => a.sout.extend_from_slice(&m.frame),
            other => return Err(invalid(format!("unexpected message type {:?}", other as char))),
        }
        let _ = ctx;
        drain_synth(a, &mut self.out);
        Ok(())
    }

    async fn on_server(&mut self, m: Msg) -> io::Result<()> {
        let a = self.att.as_mut().expect("server message without attachment");
        let tag = m.tag();
        if matches!(tag, b'N' | b'S' | b'A') {
            emit(a, &mut self.out, m);
            return Ok(());
        }
        let Some((hkind, hsuppress)) = a.queue.front().map(|h| (h.kind, h.suppress)) else {
            // Unsolicited: typically FATAL from pg_terminate_backend or a server shutdown.
            let why = if tag == b'E' {
                p::error_field(m.body(), b'M').unwrap_or("server error").to_string()
            } else {
                format!("unexpected message {:?}", tag as char)
            };
            return self.on_server_lost(why).await;
        };
        match tag {
            b'E' if matches!(p::error_field(m.body(), b'V'), Some("FATAL" | "PANIC")) => {
                // The server is closing this connection (terminated, shutting down). That is the
                // proxy's problem, not the client's session: handle it as a lost connection, which
                // retries a read or reports exactly one error for the request in flight.
                let why = p::error_field(m.body(), b'M').unwrap_or("server closed the connection").to_string();
                return self.on_server_lost(why).await;
            }
            b'E' => {
                let code = p::error_code(m.body()).unwrap_or("");
                if a.window.is_some() && a.read_route && code == "25006" {
                    // A "read" wrote (a volatile function, say) and the replica refused before the
                    // client saw anything: run it on the primary instead.
                    let w = a.window.take().unwrap();
                    self.att = None;
                    METRICS.retries.with_label_values(&["read_only_replica"]).inc();
                    self.info.retries.fetch_add(1, Relaxed);
                    return self
                        .dispatch(w.msgs, Retry { force_primary: true, exclude: None, attempt: w.attempt + 1 })
                        .await;
                }
                if hkind == Kind::Simple {
                    emit(a, &mut self.out, m);
                    return Ok(());
                }
                let head = a.queue.pop_front().unwrap();
                forget(a, head.prepared);
                emit(a, &mut self.out, m);
                while a.queue.front().is_some_and(|e| e.kind != Kind::Sync) {
                    let e = a.queue.pop_front().unwrap();
                    forget(a, e.prepared);
                }
                a.skipping = a.queue.is_empty();
                a.unnamed_ok = false;
            }
            b'Z' => {
                let status = *m.body().first().ok_or_else(|| invalid("empty ReadyForQuery"))?;
                if !matches!(hkind, Kind::Sync | Kind::Simple) {
                    return self
                        .on_server_lost(format!("protocol desynchronized: ReadyForQuery while expecting {:?}", hkind))
                        .await;
                }
                a.queue.pop_front();
                a.status = status;
                emit(a, &mut self.out, m);
                drain_synth(a, &mut self.out);
                if a.queue.is_empty() && status == b'I' {
                    return self.detach().await;
                }
            }
            _ => {
                if hkind == Kind::Simple {
                    emit(a, &mut self.out, m);
                    return Ok(());
                }
                if hkind == Kind::Sync {
                    return self
                        .on_server_lost(format!(
                            "protocol desynchronized: {:?} while expecting ReadyForQuery",
                            tag as char
                        ))
                        .await;
                }
                let (suppress, done) = (hsuppress, terminal(hkind, tag));
                if !suppress {
                    emit(a, &mut self.out, m);
                }
                if done {
                    a.queue.pop_front();
                    drain_synth(a, &mut self.out);
                }
            }
        }
        if a.queue.is_empty()
            && let Some(w) = a.window.take()
        {
            release_held(&mut self.out, w);
        }
        Ok(())
    }

    /// The server is idle and owes nothing: give the connection back to the pool.
    async fn detach(&mut self) -> io::Result<()> {
        let mut a = self.att.take().unwrap();
        if let Some(w) = a.window.take() {
            release_held(&mut self.out, w);
        }
        if !a.sout.is_empty() && a.lease.conn().writer.write_all(&a.sout).await.is_err() {
            drop(a.lease);
        } else {
            let backend = a.lease.backend.clone();
            backend.release(a.lease, self.ctx.cfg.max_prepared_per_conn);
        }
        self.info.set_phase(Phase::Idle, None);
        Ok(())
    }

    async fn on_server_lost(&mut self, reason: String) -> io::Result<()> {
        let Some(a) = self.att.take() else { return Ok(()) };
        let name = a.lease.backend.name.clone();
        METRICS.server_conns_closed.with_label_values(&[&name, "lost"]).inc();
        tracing::warn!(backend = %name, reason = %reason, "server connection lost");
        let owes_ready = a.queue.iter().any(|e| matches!(e.kind, Kind::Sync | Kind::Simple));
        let idle_in_transaction = a.queue.is_empty();
        drop(a.lease);
        if let Some(w) = a.window
            && w.attempt < MAX_RETRIES
        {
            METRICS.retries.with_label_values(&["backend_lost"]).inc();
            self.info.retries.fetch_add(1, Relaxed);
            return self
                .dispatch(w.msgs, Retry { force_primary: false, exclude: Some(name), attempt: w.attempt + 1 })
                .await;
        }
        let msg = format!(
            "lost the server connection to backend {name} ({reason}); work not yet committed was rolled back by the server, \
             and a COMMIT that was in flight may or may not have applied"
        );
        self.info.set_phase(Phase::Idle, None);
        if idle_in_transaction {
            // Nothing is owed right now; the client learns on its next request.
            self.lost = Some(msg);
            return Ok(());
        }
        METRICS.errors.with_label_values(&["08006"]).inc();
        self.info.errors.fetch_add(1, Relaxed);
        self.out.extend_from_slice(&p::error_response("08006", &msg, Some("retry the transaction")).frame);
        if owes_ready {
            self.out.extend_from_slice(&p::ready_for_query(b'I').frame);
        } else {
            self.skip_until_sync = true;
        }
        self.info.set_phase(Phase::Idle, None);
        Ok(())
    }

    async fn finish(&mut self) {
        if let Some(a) = self.att.take() {
            // Reuse only a connection that is idle with nothing in flight; otherwise closing it
            // makes the server roll back whatever the client left open.
            if a.status == b'I' && a.queue.is_empty() && a.sout.is_empty() {
                let backend = a.lease.backend.clone();
                backend.release(a.lease, self.ctx.cfg.max_prepared_per_conn);
            }
        }
        if !self.out.is_empty() {
            let _ = self.cw.write_all(&self.out).await;
        }
        self.ctx.clients.remove(self.info.id);
        METRICS.clients.dec();
    }
}

/// Make sure the server connection has the statement a Bind/Describe refers to, injecting a
/// Parse (whose ParseComplete is swallowed) if not. Returns the server-side name.
fn ensure_prepared(
    a: &mut Attached,
    stmts: &HashMap<String, Arc<Stmt>>,
    unnamed: &Option<Arc<Stmt>>,
    name: &str,
) -> String {
    if name.is_empty() {
        if !a.unnamed_ok
            && let Some(s) = unnamed
        {
            a.sout.extend_from_slice(&p::build_parse("", &s.query, &s.param_types).frame);
            a.queue.push_back(Expect { kind: Kind::Parse, suppress: true, synth: false, prepared: None });
            a.unnamed_ok = true;
        }
        return String::new();
    }
    let Some(s) = stmts.get(name) else {
        // Unknown to us: pass the client's name through and let the server report it missing.
        return name.to_string();
    };
    let conn = a.lease.conn();
    if !conn.prepared.contains(&s.server_name) {
        conn.prepared.insert(s.server_name.clone());
        a.sout.extend_from_slice(&p::build_parse(&s.server_name, &s.query, &s.param_types).frame);
        a.queue.push_back(Expect {
            kind: Kind::Parse,
            suppress: true,
            synth: false,
            prepared: Some(s.server_name.clone()),
        });
    }
    s.server_name.clone()
}

fn forget(a: &mut Attached, prepared: Option<String>) {
    if let Some(name) = prepared {
        a.lease.conn().prepared.remove(&name);
    }
}

/// Answer, in order, the responses the proxy synthesises itself once they reach the head.
fn drain_synth(a: &mut Attached, out: &mut BytesMut) {
    while a.queue.front().is_some_and(|e| e.synth) {
        let e = a.queue.pop_front().unwrap();
        let m = if e.kind == Kind::Parse { p::parse_complete() } else { p::close_complete() };
        emit(a, out, m);
    }
}

fn emit(a: &mut Attached, out: &mut BytesMut, m: Msg) {
    if let Some(w) = &mut a.window {
        // Rows or COPY data mean the client must see results now; past that, no retry.
        let streaming = matches!(m.tag(), b'D' | b'G' | b'H' | b'W' | b'd');
        if !streaming && w.held_bytes + m.frame.len() <= RETRY_HOLD_BYTES {
            w.held_bytes += m.frame.len();
            w.held.push(m);
            return;
        }
        let w = a.window.take().unwrap();
        release_held(out, w);
    }
    out.extend_from_slice(&m.frame);
}

fn release_held(out: &mut BytesMut, w: Window) {
    for m in w.held {
        out.extend_from_slice(&m.frame);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn options_accept_lag_and_refuse_session_settings() {
        assert_eq!(parse_options(""), Ok(None));
        assert_eq!(parse_options("-c tensock.max_lag_ms=250"), Ok(Some(250)));
        assert_eq!(parse_options("-ctensock.max_lag_ms=5"), Ok(Some(5)));
        assert_eq!(parse_options("--tensock.max_lag_ms=7"), Ok(Some(7)));
        assert!(parse_options("-c search_path=x").is_err());
        assert!(parse_options("-c tensock.max_lag_ms=abc").is_err());
        assert!(parse_options("-c").is_err());
        assert!(parse_options("garbage").is_err());
    }

    #[test]
    fn server_names_are_content_addressed() {
        let a = server_name("select $1", &[0, 1, 0, 0, 0, 23]);
        assert_eq!(a, server_name("select $1", &[0, 1, 0, 0, 0, 23]));
        assert_ne!(a, server_name("select $1", &[0, 1, 0, 0, 0, 20]));
        assert_ne!(a, server_name("select $2", &[0, 1, 0, 0, 0, 23]));
        assert!(a.len() < 63, "fits NAMEDATALEN");
    }

    #[test]
    fn refusal_cannot_be_escaped() {
        let sql = refusal_sql("it's'; drop table x; --");
        assert!(sql.starts_with(FORBIDDEN_SQL));
        assert!(!sql[FORBIDDEN_SQL.len()..].contains("'; drop"));
        assert_eq!(classify::analyze(&sql).stmts, vec![classify::Class::Write]);
    }
}
