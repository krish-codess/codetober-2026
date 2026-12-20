//! All configuration comes from environment variables (see `.env.example`).
//! Parsing is strict: a malformed value stops startup with a message naming the variable.

use std::collections::HashMap;
use std::time::Duration;

use anyhow::{Context, Result, bail};

#[derive(Clone, Debug)]
pub struct BackendCfg {
    pub name: String,
    pub addr: String,
    pub pool_size: usize,
}

#[derive(Clone, Debug)]
pub struct Config {
    /// Names this instance's heartbeat row, so several proxies can measure lag independently.
    pub proxy_id: String,
    pub listen: String,
    pub admin_listen: String,
    /// First entry is the configured primary; the rest are replicas. Roles are re-learned at
    /// runtime from `pg_is_in_recovery()`, so a promoted replica takes over writes.
    pub backends: Vec<BackendCfg>,
    pub database: String,
    pub backend_user: String,
    pub backend_password: String,
    pub monitor_user: String,
    pub monitor_password: String,
    /// Client user name -> SCRAM-SHA-256 verifier in PostgreSQL's `pg_authid` format.
    pub client_users: HashMap<String, String>,
    pub admin_token: String,
    pub viewer_token: String,
    pub max_clients: usize,
    pub default_max_lag_ms: u64,
    pub checkout_timeout: Duration,
    pub connect_timeout: Duration,
    pub health_interval: Duration,
    pub heartbeat_interval: Duration,
    pub max_message_bytes: usize,
    pub max_prepared_per_conn: usize,
}

fn var(name: &str) -> Result<String> {
    std::env::var(name).with_context(|| format!("{name} is required"))
}

fn var_or(name: &str, default: &str) -> String {
    std::env::var(name).unwrap_or_else(|_| default.to_string())
}

fn num<T: std::str::FromStr>(name: &str, default: &str) -> Result<T> {
    let raw = var_or(name, default);
    raw.parse().map_err(|_| anyhow::anyhow!("{name}={raw:?} is not a valid number"))
}

/// `name=host:port` entries separated by commas.
fn parse_backends(raw: &str, pool_size: usize) -> Result<Vec<BackendCfg>> {
    raw.split(',')
        .filter(|s| !s.trim().is_empty())
        .map(|entry| {
            let (name, addr) = entry
                .trim()
                .split_once('=')
                .with_context(|| format!("backend entry {entry:?} must be name=host:port"))?;
            if name.is_empty() || !name.chars().all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_') {
                bail!("backend name {name:?} must be [A-Za-z0-9_-]+");
            }
            if !addr.contains(':') {
                bail!("backend address {addr:?} must be host:port");
            }
            Ok(BackendCfg { name: name.into(), addr: addr.into(), pool_size })
        })
        .collect()
}

fn parse_users(raw: &str) -> Result<HashMap<String, String>> {
    let mut users = HashMap::new();
    for entry in raw.split(',').filter(|s| !s.trim().is_empty()) {
        let (user, verifier) =
            entry.trim().split_once('=').context("TS_CLIENT_USERS entries must be user=SCRAM-SHA-256$...")?;
        crate::auth::Verifier::parse(verifier).with_context(|| format!("verifier for {user:?}"))?;
        users.insert(user.to_string(), verifier.to_string());
    }
    if users.is_empty() {
        bail!("TS_CLIENT_USERS must define at least one user");
    }
    Ok(users)
}

pub fn random_proxy_id() -> String {
    format!("tensock-{:08x}", rand::random::<u32>())
}

impl Config {
    pub fn from_env() -> Result<Config> {
        let primary_size = num("TS_POOL_SIZE_PRIMARY", "4")?;
        let replica_size = num("TS_POOL_SIZE_REPLICA", "3")?;
        let mut backends = parse_backends(&var("TS_PRIMARY")?, primary_size)?;
        if backends.len() != 1 {
            bail!("TS_PRIMARY must name exactly one backend");
        }
        backends.extend(parse_backends(&var_or("TS_REPLICAS", ""), replica_size)?);
        let admin_token = var("TS_ADMIN_TOKEN")?;
        let viewer_token = var("TS_VIEWER_TOKEN")?;
        if admin_token.len() < 16 || viewer_token.len() < 16 || admin_token == viewer_token {
            bail!("TS_ADMIN_TOKEN and TS_VIEWER_TOKEN must be distinct and at least 16 characters");
        }
        let proxy_id = std::env::var("TS_PROXY_ID").unwrap_or_else(|_| random_proxy_id());
        if proxy_id.is_empty()
            || proxy_id.len() > 64
            || !proxy_id.chars().all(|c| c.is_ascii_alphanumeric() || "_.-".contains(c))
        {
            bail!("TS_PROXY_ID must be 1-64 characters of [A-Za-z0-9_.-]");
        }
        Ok(Config {
            proxy_id,
            listen: var_or("TS_LISTEN", "0.0.0.0:6432"),
            admin_listen: var_or("TS_ADMIN_LISTEN", "0.0.0.0:9930"),
            backends,
            database: var("TS_DATABASE")?,
            backend_user: var("TS_BACKEND_USER")?,
            backend_password: var("TS_BACKEND_PASSWORD")?,
            monitor_user: var("TS_MONITOR_USER")?,
            monitor_password: var("TS_MONITOR_PASSWORD")?,
            client_users: parse_users(&var("TS_CLIENT_USERS")?)?,
            admin_token,
            viewer_token,
            max_clients: num("TS_MAX_CLIENTS", "20000")?,
            default_max_lag_ms: num("TS_DEFAULT_MAX_LAG_MS", "1000")?,
            checkout_timeout: Duration::from_millis(num("TS_CHECKOUT_TIMEOUT_MS", "5000")?),
            connect_timeout: Duration::from_millis(num("TS_CONNECT_TIMEOUT_MS", "2000")?),
            health_interval: Duration::from_millis(num("TS_HEALTH_INTERVAL_MS", "500")?),
            heartbeat_interval: Duration::from_millis(num("TS_HEARTBEAT_INTERVAL_MS", "100")?),
            max_message_bytes: num("TS_MAX_MESSAGE_BYTES", "16777216")?,
            max_prepared_per_conn: num("TS_MAX_PREPARED_PER_CONN", "512")?,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn backends_parse_and_reject_garbage() {
        let b = parse_backends("r1=db1:5432, r2=db2:5433", 3).unwrap();
        assert_eq!(b.len(), 2);
        assert_eq!(b[1].name, "r2");
        assert_eq!(b[1].addr, "db2:5433");
        assert!(parse_backends("nohost", 3).is_err());
        assert!(parse_backends("bad name=h:1", 3).is_err());
        assert!(parse_backends("r1=hostonly", 3).is_err());
    }
}
