//! Health checks, role discovery and replication-lag measurement.
//!
//! Every backend gets a probe loop on its own monitor connection: `pg_is_in_recovery()` decides
//! its role (so a promoted replica becomes the primary without config changes) and the visible
//! heartbeat sequence number measures its staleness. One writer loop stamps the heartbeat on
//! whichever backend is currently the primary.

use std::sync::Arc;
use std::sync::atomic::Ordering::Relaxed;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use tokio_postgres::{Client, NoTls};

use crate::config::Config;
use crate::pool::{Backend, Cluster};

const PROBE_TIMEOUT: Duration = Duration::from_secs(1);
const FAILURES_TO_MARK_DOWN: u32 = 2;
const HEARTBEAT_HISTORY: usize = 4096;

async fn monitor_client(cfg: &Config, addr: &str) -> anyhow::Result<Client> {
    let (host, port) = addr.rsplit_once(':').ok_or_else(|| anyhow::anyhow!("bad address {addr}"))?;
    let (client, conn) = tokio_postgres::Config::new()
        .host(host)
        .port(port.parse()?)
        .user(&cfg.monitor_user)
        .password(&cfg.monitor_password)
        .dbname(&cfg.database)
        .application_name("tensock-monitor")
        .connect_timeout(cfg.connect_timeout)
        .connect(NoTls)
        .await?;
    tokio::spawn(async move {
        let _ = conn.await;
    });
    Ok(client)
}

/// One live probe: connects if needed, reads the role, then the visible heartbeat.
pub async fn probe(client: &mut Option<Client>, cfg: &Config, addr: &str) -> anyhow::Result<(bool, u64)> {
    if client.as_ref().is_none_or(|c| c.is_closed()) {
        *client = Some(monitor_client(cfg, addr).await?);
    }
    let c = client.as_ref().unwrap();
    let in_recovery: bool = c.query_one("select pg_is_in_recovery()", &[]).await?.get(0);
    // The heartbeat only measures lag. If its table is unreadable (a rolled-back migration, a
    // missing grant) the backend is still healthy: seq 0 means "staleness unknown", so no reads
    // are routed to it, instead of marking every backend, the primary included, down.
    let seq = match c.query_opt("select seq from tensock.heartbeat where proxy_id = $1", &[&cfg.proxy_id]).await {
        Ok(row) => row.map_or(0, |r| r.get::<_, i64>(0) as u64),
        Err(e) => {
            tracing::debug!(error = %e, "heartbeat unreadable; staleness unknown");
            0
        }
    };
    Ok((in_recovery, seq))
}

pub fn apply_probe(cluster: &Cluster, b: &Backend, result: anyhow::Result<(bool, u64)>) {
    match result {
        Ok((in_recovery, seq)) => {
            b.consecutive_failures.store(0, Relaxed);
            *b.last_error.lock().unwrap() = None;
            let was_up = b.up.swap(true, Relaxed);
            let was_primary = b.is_primary.swap(!in_recovery, Relaxed);
            b.visible_seq.store(seq, Relaxed);
            if !was_up {
                tracing::info!(backend = %b.name, primary = !in_recovery, "backend up");
            }
            if was_up && was_primary != !in_recovery {
                tracing::warn!(backend = %b.name, primary = !in_recovery, "backend changed role");
                b.purge_idle("role_change");
            }
        }
        Err(e) => {
            let n = b.consecutive_failures.fetch_add(1, Relaxed) + 1;
            *b.last_error.lock().unwrap() = Some(format!("{e:#}"));
            if n >= FAILURES_TO_MARK_DOWN && b.up.swap(false, Relaxed) {
                tracing::warn!(backend = %b.name, error = %format!("{e:#}"), "backend marked down");
                b.purge_idle("backend_down");
                if b.is_primary.load(Relaxed) {
                    cluster.heartbeats.lock().unwrap().primary_down_since.get_or_insert(Instant::now());
                }
            }
        }
    }
}

async fn watch(cluster: Arc<Cluster>, b: Arc<Backend>) {
    let mut client = None;
    let mut tick = tokio::time::interval(cluster.cfg.health_interval);
    tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    loop {
        tick.tick().await;
        let result = match tokio::time::timeout(PROBE_TIMEOUT, probe(&mut client, &cluster.cfg, &b.addr)).await {
            Ok(r) => r,
            Err(_) => Err(anyhow::anyhow!("health probe timed out after {PROBE_TIMEOUT:?}")),
        };
        if result.is_err() {
            client = None;
        }
        apply_probe(&cluster, &b, result);
    }
}

fn unix_micros() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map_or(0, |d| d.as_micros() as u64)
}

async fn heartbeat(cluster: Arc<Cluster>) {
    let mut conn: Option<(String, Client)> = None;
    // Wall-clock micros keep the sequence increasing across proxy restarts.
    let mut seq = unix_micros();
    let mut swept = false;
    let mut tick = tokio::time::interval(cluster.cfg.heartbeat_interval);
    tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    loop {
        tick.tick().await;
        let Ok(primary) = cluster.primary() else { continue };
        if conn.as_ref().is_none_or(|(addr, c)| *addr != primary.addr || c.is_closed()) {
            match tokio::time::timeout(PROBE_TIMEOUT, monitor_client(&cluster.cfg, &primary.addr)).await {
                Ok(Ok(c)) => conn = Some((primary.addr.clone(), c)),
                _ => continue,
            }
        }
        let (_, client) = conn.as_ref().unwrap();
        if !swept {
            // Rows of proxies that are long gone (restarts get a new id unless TS_PROXY_ID is set).
            swept = client
                .execute("delete from tensock.heartbeat where written_at < now() - interval '1 day'", &[])
                .await
                .is_ok();
        }
        seq = (seq + 1).max(unix_micros());
        // Record the send time before sending: a replica that shows `seq` has every transaction
        // acknowledged before this instant.
        {
            let mut hb = cluster.heartbeats.lock().unwrap();
            hb.sent.push_back((seq, Instant::now()));
            if hb.sent.len() > HEARTBEAT_HISTORY {
                hb.sent.pop_front();
            }
        }
        let seq_param = seq as i64;
        let params: [&(dyn tokio_postgres::types::ToSql + Sync); 2] = [&cluster.cfg.proxy_id, &seq_param];
        let write = client.execute(
            "insert into tensock.heartbeat (proxy_id, seq) values ($1, $2)
             on conflict (proxy_id) do update set seq = excluded.seq, written_at = clock_timestamp()",
            &params,
        );
        match tokio::time::timeout(PROBE_TIMEOUT, write).await {
            Ok(Ok(_)) => cluster.heartbeats.lock().unwrap().primary_down_since = None,
            // The statement failed but the connection is fine (e.g. the table is missing after a
            // schema rollback): keep it rather than reconnecting every tick.
            Ok(Err(_)) if !client.is_closed() => {}
            _ => conn = None,
        }
    }
}

/// Probe every backend once (so routing is correct from the first client), then start the loops.
pub async fn start(cluster: Arc<Cluster>) {
    for b in &cluster.backends {
        let mut client = None;
        let r = tokio::time::timeout(PROBE_TIMEOUT, probe(&mut client, &cluster.cfg, &b.addr))
            .await
            .unwrap_or_else(|_| Err(anyhow::anyhow!("initial probe timed out")));
        if let Err(e) = &r {
            tracing::warn!(backend = %b.name, error = %format!("{e:#}"), "initial probe failed");
            // Mark down right away instead of waiting for a second failure.
            b.consecutive_failures.store(FAILURES_TO_MARK_DOWN - 1, Relaxed);
        }
        apply_probe(&cluster, b, r);
    }
    for b in &cluster.backends {
        tokio::spawn(watch(cluster.clone(), b.clone()));
    }
    tokio::spawn(heartbeat(cluster));
}
