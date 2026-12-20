//! Versioned migrations embedded at compile time. Each runs in its own transaction with its
//! rollback beside it; an applied migration whose file later changed is refused (checksums).

use anyhow::{Result, bail};
use sha2::{Digest, Sha256};

pub struct Migration {
    pub version: i32,
    pub name: &'static str,
    pub up: &'static str,
    pub down: &'static str,
}

pub const MIGRATIONS: &[Migration] = &[
    Migration {
        version: 1,
        name: "schema",
        up: include_str!("../../../migrations/0001_schema.up.sql"),
        down: include_str!("../../../migrations/0001_schema.down.sql"),
    },
    Migration {
        version: 2,
        name: "indexes",
        up: include_str!("../../../migrations/0002_indexes.up.sql"),
        down: include_str!("../../../migrations/0002_indexes.down.sql"),
    },
    Migration {
        version: 3,
        name: "heartbeat_per_proxy",
        up: include_str!("../../../migrations/0003_heartbeat_per_proxy.up.sql"),
        down: include_str!("../../../migrations/0003_heartbeat_per_proxy.down.sql"),
    },
];

fn checksum(sql: &str) -> String {
    Sha256::digest(sql.as_bytes()).iter().map(|b| format!("{b:02x}")).collect()
}

pub async fn applied(c: &tokio_postgres::Client) -> Result<Vec<(i32, String)>> {
    c.batch_execute(
        "create table if not exists public.schema_migrations (
            version integer primary key, name text not null, checksum text not null,
            applied_at timestamptz not null default now())",
    )
    .await?;
    let rows = c.query("select version, checksum from public.schema_migrations order by version", &[]).await?;
    Ok(rows.iter().map(|r| (r.get(0), r.get(1))).collect())
}

pub async fn up(c: &mut tokio_postgres::Client, to: i32) -> Result<Vec<i32>> {
    let done = applied(c).await?;
    for (v, sum) in &done {
        match MIGRATIONS.iter().find(|m| m.version == *v) {
            Some(m) if checksum(m.up) != *sum => {
                bail!("migration {v} was edited after it was applied; add a new migration instead")
            }
            None => bail!("database has migration {v}, which this build does not know"),
            _ => {}
        }
    }
    let mut ran = Vec::new();
    for m in MIGRATIONS.iter().filter(|m| m.version <= to && !done.iter().any(|(v, _)| *v == m.version)) {
        let tx = c.transaction().await?;
        // Serialise concurrent migrators (two pods starting at once).
        tx.execute("select pg_advisory_xact_lock(7428901)", &[]).await?;
        tx.batch_execute(m.up).await?;
        tx.execute(
            "insert into public.schema_migrations (version, name, checksum) values ($1, $2, $3)",
            &[&m.version, &m.name, &checksum(m.up)],
        )
        .await?;
        tx.commit().await?;
        ran.push(m.version);
    }
    Ok(ran)
}

pub async fn down(c: &mut tokio_postgres::Client, to: i32) -> Result<Vec<i32>> {
    let done = applied(c).await?;
    let mut ran = Vec::new();
    for (v, _) in done.iter().rev().filter(|(v, _)| *v > to) {
        let m = MIGRATIONS.iter().find(|m| m.version == *v).ok_or_else(|| anyhow::anyhow!("no rollback for {v}"))?;
        let tx = c.transaction().await?;
        tx.execute("select pg_advisory_xact_lock(7428901)", &[]).await?;
        tx.batch_execute(m.down).await?;
        tx.execute("delete from public.schema_migrations where version = $1", &[v]).await?;
        tx.commit().await?;
        ran.push(*v);
    }
    Ok(ran)
}

pub async fn run(args: &[String]) -> Result<()> {
    let mut c = crate::connect(&crate::env_dsn("MIGRATE_DSN")?).await?;
    let latest = MIGRATIONS.last().map_or(0, |m| m.version);
    match args.first().map(String::as_str) {
        Some("up") => println!("applied {:?}", up(&mut c, crate::arg(args, "--to", latest)?).await?),
        Some("down") => {
            let current = applied(&c).await?.last().map_or(0, |(v, _)| *v);
            println!("rolled back {:?}", down(&mut c, crate::arg(args, "--to", current - 1)?).await?)
        }
        Some("status") => {
            let done = applied(&c).await?;
            for m in MIGRATIONS {
                let state = if done.iter().any(|(v, _)| *v == m.version) { "applied" } else { "pending" };
                println!("{:04} {:<10} {state}", m.version, m.name);
            }
        }
        _ => bail!("usage: loadgen migrate up|down|status [--to N]"),
    }
    Ok(())
}
