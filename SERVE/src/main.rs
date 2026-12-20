//! tensock: a PostgreSQL proxy that multiplexes many clients onto a few server connections,
//! pools at transaction granularity and routes reads to replicas within a lag tolerance.

use std::time::Duration;

use anyhow::Context;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpStream;

const USAGE: &str = "usage: tensock [serve | hash-password <password> | healthcheck [host:port] | openapi]";

fn main() -> anyhow::Result<()> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match args.first().map(String::as_str).unwrap_or("serve") {
        "serve" => tokio::runtime::Builder::new_multi_thread().enable_all().build()?.block_on(serve()),
        "hash-password" => {
            let pw = args.get(1).context(USAGE)?;
            println!("{}", postgres_protocol::password::scram_sha_256(pw.as_bytes()));
            Ok(())
        }
        "healthcheck" => {
            let addr = args.get(1).cloned().unwrap_or_else(|| "127.0.0.1:9930".into());
            tokio::runtime::Builder::new_current_thread().enable_all().build()?.block_on(healthcheck(&addr))
        }
        "openapi" => {
            println!("{}", tensock::admin::ApiDoc::openapi_json());
            Ok(())
        }
        _ => anyhow::bail!(USAGE),
    }
}

/// For container health checks in an image with no shell or curl.
async fn healthcheck(addr: &str) -> anyhow::Result<()> {
    let mut s = tokio::time::timeout(Duration::from_secs(2), TcpStream::connect(addr)).await??;
    s.write_all(b"GET /healthz HTTP/1.0\r\nHost: localhost\r\n\r\n").await?;
    let mut buf = Vec::new();
    tokio::time::timeout(Duration::from_secs(2), s.read_to_end(&mut buf)).await??;
    anyhow::ensure!(buf.starts_with(b"HTTP/1.0 200") || buf.starts_with(b"HTTP/1.1 200"), "unhealthy");
    Ok(())
}

async fn serve() -> anyhow::Result<()> {
    tracing_subscriber::fmt()
        .json()
        .with_current_span(true)
        .with_env_filter(tracing_subscriber::EnvFilter::try_from_default_env().unwrap_or_else(|_| "info".into()))
        .init();
    let bound = tensock::bind(tensock::config::Config::from_env()?).await?;
    bound.serve(shutdown_signal()).await
}

async fn shutdown_signal() {
    #[cfg(unix)]
    {
        let mut term =
            tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()).expect("SIGTERM handler");
        tokio::select! { _ = term.recv() => {}, _ = tokio::signal::ctrl_c() => {} }
    }
    #[cfg(not(unix))]
    let _ = tokio::signal::ctrl_c().await;
}
