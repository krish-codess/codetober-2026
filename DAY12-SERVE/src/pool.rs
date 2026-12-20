//! Server connection pools, one per backend, plus the cluster view the router reads.
//!
//! A backend's pool is a semaphore (its size is the number of server sockets) and a stack of
//! idle connections. A `Lease` owns a permit and a connection for the length of one transaction.
//! Dropping a lease without `release` closes the connection, so every error path is safe by default.

use std::collections::{HashSet, VecDeque};
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, Ordering::Relaxed};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use bytes::BufMut;
use postgres_protocol::authentication::sasl::{ChannelBinding, ScramSha256};
use tokio::io::AsyncWriteExt;
use tokio::net::TcpStream;
use tokio::net::tcp::{OwnedReadHalf, OwnedWriteHalf};
use tokio::sync::{OwnedSemaphorePermit, Semaphore};

use crate::config::{BackendCfg, Config};
use crate::metrics::METRICS;
use crate::protocol::{self, FrameReader, Msg};

static NEXT_CONN_ID: AtomicU64 = AtomicU64::new(1);

pub struct ServerConn {
    pub id: u64,
    pub reader: FrameReader<OwnedReadHalf>,
    pub writer: OwnedWriteHalf,
    /// The server's BackendKeyData, used to forward cancel requests.
    pub pid: i32,
    pub secret: i32,
    pub params: Vec<(String, String)>,
    /// Server-side names of the prepared statements that exist on this connection.
    pub prepared: HashSet<String>,
    pub created: Instant,
}

#[derive(Debug)]
pub enum ConnectError {
    Io(String),
    Auth(String),
    Server(String),
}

impl std::fmt::Display for ConnectError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            ConnectError::Io(e) => write!(f, "network: {e}"),
            ConnectError::Auth(e) => write!(f, "authentication: {e}"),
            ConnectError::Server(e) => write!(f, "server: {e}"),
        }
    }
}

fn io_err(e: impl std::fmt::Display) -> ConnectError {
    ConnectError::Io(e.to_string())
}

impl ServerConn {
    pub async fn connect(addr: &str, cfg: &Config) -> Result<ServerConn, ConnectError> {
        tokio::time::timeout(cfg.connect_timeout, Self::connect_inner(addr, cfg))
            .await
            .map_err(|_| ConnectError::Io(format!("connect to {addr} timed out after {:?}", cfg.connect_timeout)))?
    }

    async fn connect_inner(addr: &str, cfg: &Config) -> Result<ServerConn, ConnectError> {
        let stream = TcpStream::connect(addr).await.map_err(io_err)?;
        stream.set_nodelay(true).map_err(io_err)?;
        let (r, mut w) = stream.into_split();
        let mut reader = FrameReader::new(r, cfg.max_message_bytes);
        let startup = protocol::startup_message(&[
            ("user", &cfg.backend_user),
            ("database", &cfg.database),
            ("application_name", "tensock"),
            ("client_encoding", "UTF8"),
        ]);
        w.write_all(&startup).await.map_err(io_err)?;
        let mut scram: Option<ScramSha256> = None;
        let (mut pid, mut secret, mut params) = (0, 0, Vec::new());
        loop {
            let m = reader.next().await.map_err(io_err)?.ok_or_else(|| io_err("server closed during startup"))?;
            let body = m.body();
            match m.tag() {
                b'R' => {
                    let code =
                        i32::from_be_bytes(body.get(..4).ok_or_else(|| io_err("short auth"))?.try_into().unwrap());
                    let data = &body[4..];
                    match code {
                        0 => {}
                        3 => {
                            let mut pw = cfg.backend_password.as_bytes().to_vec();
                            pw.push(0);
                            w.write_all(&Msg::build(b'p', &pw).frame).await.map_err(io_err)?;
                        }
                        10 => {
                            if !data.split(|&c| c == 0).any(|mech| mech == b"SCRAM-SHA-256") {
                                return Err(ConnectError::Auth("server offers no SCRAM-SHA-256".into()));
                            }
                            let s = ScramSha256::new(cfg.backend_password.as_bytes(), ChannelBinding::unsupported());
                            let mut body = Vec::new();
                            body.extend_from_slice(b"SCRAM-SHA-256\0");
                            body.put_i32(s.message().len() as i32);
                            body.extend_from_slice(s.message());
                            w.write_all(&Msg::build(b'p', &body).frame).await.map_err(io_err)?;
                            scram = Some(s);
                        }
                        11 => {
                            let s =
                                scram.as_mut().ok_or_else(|| ConnectError::Auth("unexpected SASL continue".into()))?;
                            s.update(data).map_err(|e| ConnectError::Auth(e.to_string()))?;
                            w.write_all(&Msg::build(b'p', s.message()).frame).await.map_err(io_err)?;
                        }
                        12 => {
                            let mut s =
                                scram.take().ok_or_else(|| ConnectError::Auth("unexpected SASL final".into()))?;
                            s.finish(data).map_err(|e| ConnectError::Auth(e.to_string()))?;
                        }
                        other => return Err(ConnectError::Auth(format!("unsupported auth method {other}"))),
                    }
                }
                b'S' => {
                    let (k, rest) = protocol::cstr(body).map_err(io_err)?;
                    let (v, _) = protocol::cstr(rest).map_err(io_err)?;
                    params.push((k.to_string(), v.to_string()));
                }
                b'K' if body.len() >= 8 => {
                    pid = i32::from_be_bytes(body[..4].try_into().unwrap());
                    secret = i32::from_be_bytes(body[4..8].try_into().unwrap());
                }
                b'E' => {
                    let msg = protocol::error_field(body, b'M').unwrap_or("unknown error").to_string();
                    return Err(match protocol::error_code(body) {
                        Some("28P01" | "28000") => ConnectError::Auth(msg),
                        _ => ConnectError::Server(msg),
                    });
                }
                b'Z' => break,
                _ => {}
            }
        }
        Ok(ServerConn {
            id: NEXT_CONN_ID.fetch_add(1, Relaxed),
            reader,
            writer: w,
            pid,
            secret,
            params,
            prepared: HashSet::new(),
            created: Instant::now(),
        })
    }

    /// An idle connection should have nothing to read. If the server sent something (typically
    /// a FATAL from pg_terminate_backend or a shutdown) or closed the socket, it is dead.
    pub fn looks_dead(&self) -> bool {
        if self.reader.has_buffered() {
            return true;
        }
        let mut probe = [0u8; 1];
        !matches!(self.reader.inner.try_read(&mut probe), Err(e) if e.kind() == std::io::ErrorKind::WouldBlock)
    }
}

#[derive(Debug)]
pub enum PoolError {
    Down(String),
    Timeout { waited: Duration, size: usize },
    Connect(String),
}

pub struct Backend {
    pub name: String,
    pub addr: String,
    pub size: usize,
    idle: Mutex<Vec<ServerConn>>,
    sem: Arc<Semaphore>,
    pub up: AtomicBool,
    pub is_primary: AtomicBool,
    pub consecutive_failures: AtomicU32,
    pub last_error: Mutex<Option<String>>,
    /// Last heartbeat sequence number this backend showed us (replicas only).
    pub visible_seq: AtomicU64,
    pub waiters: AtomicU64,
    pub checkouts: AtomicU64,
    pub opened: AtomicU64,
    pub closed: AtomicU64,
}

pub struct Lease {
    conn: Option<ServerConn>,
    _permit: OwnedSemaphorePermit,
    pub backend: Arc<Backend>,
    pub since: Instant,
}

impl Lease {
    pub fn conn(&mut self) -> &mut ServerConn {
        self.conn.as_mut().expect("lease holds a connection until released")
    }
    pub fn conn_ref(&self) -> &ServerConn {
        self.conn.as_ref().expect("lease holds a connection until released")
    }
}

impl Drop for Lease {
    fn drop(&mut self) {
        let held = self.since.elapsed().as_secs_f64();
        METRICS.server_hold_seconds.with_label_values(&[&self.backend.name]).observe(held);
        if self.conn.take().is_some() {
            self.backend.closed.fetch_add(1, Relaxed);
        }
    }
}

impl Backend {
    pub fn new(cfg: &BackendCfg, primary: bool) -> Backend {
        Backend {
            name: cfg.name.clone(),
            addr: cfg.addr.clone(),
            size: cfg.pool_size,
            idle: Mutex::new(Vec::new()),
            sem: Arc::new(Semaphore::new(cfg.pool_size)),
            up: AtomicBool::new(false),
            is_primary: AtomicBool::new(primary),
            consecutive_failures: AtomicU32::new(0),
            last_error: Mutex::new(None),
            visible_seq: AtomicU64::new(0),
            waiters: AtomicU64::new(0),
            checkouts: AtomicU64::new(0),
            opened: AtomicU64::new(0),
            closed: AtomicU64::new(0),
        }
    }

    pub fn in_use(&self) -> usize {
        self.size - self.sem.available_permits()
    }

    pub fn idle_count(&self) -> usize {
        self.idle.lock().unwrap().len()
    }

    /// Wait (bounded) for a permit, then reuse a live idle connection or open a new one.
    pub async fn checkout(self: &Arc<Self>, cfg: &Config) -> Result<Lease, PoolError> {
        if !self.up.load(Relaxed) {
            return Err(PoolError::Down(
                self.last_error.lock().unwrap().clone().unwrap_or_else(|| "marked down".into()),
            ));
        }
        let start = Instant::now();
        self.waiters.fetch_add(1, Relaxed);
        let permit = tokio::time::timeout(cfg.checkout_timeout, self.sem.clone().acquire_owned()).await;
        self.waiters.fetch_sub(1, Relaxed);
        METRICS.checkout_wait_seconds.with_label_values(&[&self.name]).observe(start.elapsed().as_secs_f64());
        let permit = match permit {
            Ok(p) => p.expect("semaphore is never closed"),
            Err(_) => return Err(PoolError::Timeout { waited: start.elapsed(), size: self.size }),
        };
        self.checkouts.fetch_add(1, Relaxed);
        loop {
            let candidate = self.idle.lock().unwrap().pop();
            match candidate {
                Some(c) if c.looks_dead() => {
                    self.closed.fetch_add(1, Relaxed);
                    METRICS.server_conns_closed.with_label_values(&[&self.name, "dead_on_checkout"]).inc();
                }
                Some(c) => {
                    return Ok(Lease { conn: Some(c), _permit: permit, backend: self.clone(), since: Instant::now() });
                }
                None => break,
            }
        }
        // Open a new connection: bounded retries with exponential backoff, inside the checkout budget.
        let mut delay = Duration::from_millis(50);
        let mut attempt = 0;
        loop {
            attempt += 1;
            match ServerConn::connect(&self.addr, cfg).await {
                Ok(c) => {
                    self.opened.fetch_add(1, Relaxed);
                    METRICS.server_conns_opened.with_label_values(&[&self.name]).inc();
                    return Ok(Lease { conn: Some(c), _permit: permit, backend: self.clone(), since: Instant::now() });
                }
                Err(e) => {
                    let auth = matches!(e, ConnectError::Auth(_));
                    let msg = e.to_string();
                    tracing::warn!(backend = %self.name, attempt, error = %msg, "server connect failed");
                    if auth || attempt >= 3 || start.elapsed() + delay > cfg.checkout_timeout {
                        return Err(PoolError::Connect(msg));
                    }
                    tokio::time::sleep(delay).await;
                    delay = (delay * 2).min(Duration::from_millis(500));
                }
            }
        }
    }

    /// Return the connection for reuse. Only call when the server reported idle (ReadyForQuery
    /// 'I') with nothing in flight; otherwise drop the lease and the connection is closed.
    pub fn release(&self, mut lease: Lease, max_prepared: usize) {
        let conn = lease.conn.take().expect("released once");
        if self.up.load(Relaxed) && conn.prepared.len() <= max_prepared {
            self.idle.lock().unwrap().push(conn);
        } else {
            self.closed.fetch_add(1, Relaxed);
            METRICS.server_conns_closed.with_label_values(&[&self.name, "recycled"]).inc();
        }
    }

    /// Close every idle connection (after the backend is marked down or changes role).
    pub fn purge_idle(&self, reason: &str) {
        let n = std::mem::take(&mut *self.idle.lock().unwrap()).len();
        if n > 0 {
            self.closed.fetch_add(n as u64, Relaxed);
            METRICS.server_conns_closed.with_label_values(&[&self.name, reason]).inc_by(n as u64);
        }
    }
}

/// Heartbeat bookkeeping: when each sequence number was sent to the primary.
#[derive(Default)]
pub struct Heartbeats {
    pub sent: VecDeque<(u64, Instant)>,
    /// Set when a heartbeat write fails; cleared on the next success.
    pub primary_down_since: Option<Instant>,
}

pub struct Cluster {
    pub cfg: Arc<Config>,
    pub backends: Vec<Arc<Backend>>,
    pub heartbeats: Mutex<Heartbeats>,
    pub server_params: Mutex<Option<Vec<(String, String)>>>,
}

#[derive(Debug)]
pub enum RouteError {
    NoPrimary,
    SplitBrain(Vec<String>),
}

pub enum ReplicaPick {
    Replica(Arc<Backend>),
    /// Replicas are up, but none is within the caller's tolerance.
    TooStale,
    NoneUp,
}

impl Cluster {
    pub fn new(cfg: Arc<Config>) -> Cluster {
        let backends = cfg.backends.iter().enumerate().map(|(i, b)| Arc::new(Backend::new(b, i == 0))).collect();
        Cluster { cfg, backends, heartbeats: Mutex::new(Heartbeats::default()), server_params: Mutex::new(None) }
    }

    pub fn by_name(&self, name: &str) -> Option<&Arc<Backend>> {
        self.backends.iter().find(|b| b.name == name)
    }

    /// The single writable backend. Two writable backends (an old primary returning after a
    /// promotion) is split brain: writes are refused rather than guessed.
    pub fn primary(&self) -> Result<Arc<Backend>, RouteError> {
        let writable: Vec<_> =
            self.backends.iter().filter(|b| b.up.load(Relaxed) && b.is_primary.load(Relaxed)).collect();
        match writable.as_slice() {
            [one] => Ok((*one).clone()),
            [] => Err(RouteError::NoPrimary),
            many => Err(RouteError::SplitBrain(many.iter().map(|b| b.name.clone()).collect())),
        }
    }

    /// Upper bound, in ms, on how stale reads from `b` can be; `None` when unknown.
    /// The replica shows heartbeat `seq`; every transaction acknowledged before `seq` was sent is
    /// in WAL ahead of it, so the replica has all of them. Nothing newer can be missing than what
    /// was acknowledged since `seq` was sent, i.e. `now - sent(seq)`. If the primary is down,
    /// nothing has been acknowledged since it died, so the window stops there.
    pub fn staleness_ms(&self, b: &Backend) -> Option<u64> {
        if b.is_primary.load(Relaxed) {
            return Some(0);
        }
        let seq = b.visible_seq.load(Relaxed);
        let hb = self.heartbeats.lock().unwrap();
        let sent = hb.sent.iter().find(|(s, _)| *s == seq).map(|(_, t)| *t)?;
        let end = hb.primary_down_since.unwrap_or_else(Instant::now);
        Some(end.saturating_duration_since(sent).as_millis() as u64)
    }

    pub fn pick_replica(&self, max_lag_ms: u64, exclude: Option<&str>) -> ReplicaPick {
        let mut best: Option<(&Arc<Backend>, usize, u64)> = None;
        let mut any_up = false;
        for b in &self.backends {
            if !b.up.load(Relaxed) || b.is_primary.load(Relaxed) || Some(b.name.as_str()) == exclude {
                continue;
            }
            any_up = true;
            let Some(lag) = self.staleness_ms(b) else { continue };
            if lag > max_lag_ms {
                continue;
            }
            let free = b.size.saturating_sub(b.in_use());
            // Most free sockets first, then the freshest.
            if best.is_none_or(|(_, f, l)| free > f || (free == f && lag < l)) {
                best = Some((b, free, lag));
            }
        }
        match best {
            Some((b, _, _)) => ReplicaPick::Replica(b.clone()),
            None if any_up => ReplicaPick::TooStale,
            None => ReplicaPick::NoneUp,
        }
    }

    pub fn params(&self) -> Vec<(String, String)> {
        self.server_params.lock().unwrap().clone().unwrap_or_else(|| {
            [
                ("server_version", "16.0"),
                ("server_encoding", "UTF8"),
                ("client_encoding", "UTF8"),
                ("DateStyle", "ISO, MDY"),
                ("integer_datetimes", "on"),
                ("standard_conforming_strings", "on"),
                ("TimeZone", "UTC"),
            ]
            .iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect()
        })
    }
}
