//! loadgen: everything that drives the database behind the proxy.
//!
//!   loadgen migrate up|down|status [--to N]   versioned schema migrations (MIGRATE_DSN)
//!   loadgen generate [--out DIR] [--seed N]   write raw seed CSVs with realistic defects
//!   loadgen profile  [--dir DIR]              profile raw CSVs (nulls, cardinality, defects)
//!   loadgen load     [--dir DIR]              validate, quarantine, load (idempotent; MIGRATE_DSN)
//!   loadgen bench    --dsn DSN [options]      workload with latency percentiles (see bench.rs)
//!   loadgen explain                           capture EXPLAIN ANALYZE for the indexed queries

mod bench;
mod load;
mod migrate;
mod seed;
mod timefmt;

use anyhow::{Context, Result, bail};

pub fn arg<T: std::str::FromStr>(args: &[String], name: &str, default: T) -> Result<T> {
    match args.iter().position(|a| a == name) {
        Some(i) => {
            let v = args.get(i + 1).with_context(|| format!("{name} needs a value"))?;
            v.parse().map_err(|_| anyhow::anyhow!("{name}={v:?} is invalid"))
        }
        None => Ok(default),
    }
}

pub fn env_dsn(name: &str) -> Result<String> {
    std::env::var(name).with_context(|| format!("{name} must be set (postgres://user:password@host:port/db)"))
}

pub async fn connect(dsn: &str) -> Result<tokio_postgres::Client> {
    let (client, conn) = tokio_postgres::connect(dsn, tokio_postgres::NoTls).await.context("connect")?;
    tokio::spawn(async move {
        if let Err(e) = conn.await {
            eprintln!("connection error: {e}");
        }
    });
    Ok(client)
}

#[tokio::main]
async fn main() -> Result<()> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let rest = args.get(1..).unwrap_or_default();
    match args.first().map(String::as_str) {
        Some("migrate") => migrate::run(rest).await,
        Some("generate") => {
            seed::generate(&arg(rest, "--out", "data/raw".to_string())?, arg(rest, "--seed", 42u64)?, rest)
        }
        Some("profile") => load::profile(&arg(rest, "--dir", "data/raw".to_string())?),
        Some("load") => load::load(&arg(rest, "--dir", "data/raw".to_string())?).await,
        Some("bench") => bench::run(rest).await,
        Some("explain") => load::explain().await,
        _ => bail!("usage: loadgen migrate|generate|profile|load|bench|explain (see source header)"),
    }
}
