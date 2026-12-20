//! tensock: a PostgreSQL proxy that multiplexes many clients onto a few server connections,
//! pools at transaction granularity and routes reads to replicas within a lag tolerance.

pub mod admin;
pub mod auth;
pub mod classify;
pub mod clients;
pub mod config;
pub mod metrics;
pub mod monitor;
pub mod pool;
pub mod protocol;
pub mod session;

use std::future::Future;
use std::net::SocketAddr;
use std::sync::Arc;
use std::time::Duration;

use anyhow::Context;
use tokio::net::{TcpListener, TcpSocket};

use crate::clients::Phase;
use crate::pool::{Cluster, ServerConn};
use crate::session::Ctx;

/// A proxy with its sockets bound and its monitors running, ready to serve.
pub struct Bound {
    pub ctx: Arc<Ctx>,
    pub addr: SocketAddr,
    pub admin_addr: SocketAddr,
    listener: TcpListener,
    admin: TcpListener,
}

pub async fn bind(cfg: config::Config) -> anyhow::Result<Bound> {
    let cfg = Arc::new(cfg);
    let cluster = Arc::new(Cluster::new(cfg.clone()));
    // Learn the server's ParameterStatus values (server_version etc.) to hand to clients.
    for b in &cluster.backends {
        if let Ok(c) = ServerConn::connect(&b.addr, &cfg).await {
            *cluster.server_params.lock().unwrap() = Some(c.params);
            break;
        }
    }
    monitor::start(cluster.clone()).await;
    let ctx = Arc::new(Ctx { cfg: cfg.clone(), cluster, clients: Default::default() });
    let admin = TcpListener::bind(&cfg.admin_listen).await.with_context(|| format!("bind {}", cfg.admin_listen))?;
    let addr: SocketAddr = cfg.listen.parse().with_context(|| format!("TS_LISTEN={} is not host:port", cfg.listen))?;
    let socket = if addr.is_ipv4() { TcpSocket::new_v4()? } else { TcpSocket::new_v6()? };
    socket.set_reuseaddr(true)?;
    socket.bind(addr)?;
    // A deep backlog absorbs connection storms (thousands of clients reconnecting at once).
    let listener = socket.listen(4096)?;
    Ok(Bound { addr: listener.local_addr()?, admin_addr: admin.local_addr()?, ctx, listener, admin })
}

impl Bound {
    /// Serve until `shutdown` resolves, then drain: stop accepting and let in-flight
    /// transactions finish (bounded) before returning.
    pub async fn serve(self, shutdown: impl Future<Output = ()>) -> anyhow::Result<()> {
        let Bound { ctx, listener, admin, addr, admin_addr } = self;
        let admin_ctx = ctx.clone();
        tokio::spawn(async move {
            if let Err(e) = axum::serve(admin, admin::router(admin_ctx)).await {
                tracing::error!(error = %e, "admin server stopped");
            }
        });
        tracing::info!(listen = %addr, admin = %admin_addr, backends = ctx.cluster.backends.len(), "tensock ready");
        tokio::pin!(shutdown);
        loop {
            tokio::select! {
                accepted = listener.accept() => match accepted {
                    Ok((stream, peer)) => { tokio::spawn(session::serve(stream, peer, ctx.clone())); }
                    Err(e) => {
                        // Out of file descriptors and the like: back off instead of spinning.
                        tracing::error!(error = %e, "accept failed");
                        tokio::time::sleep(Duration::from_millis(50)).await;
                    }
                },
                _ = &mut shutdown => break,
            }
        }
        drop(listener);
        tracing::info!("shutting down: waiting for active transactions");
        let deadline = tokio::time::Instant::now() + Duration::from_secs(25);
        while ctx.clients.phase_counts()[Phase::Active as usize] > 0 && tokio::time::Instant::now() < deadline {
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        Ok(())
    }
}
