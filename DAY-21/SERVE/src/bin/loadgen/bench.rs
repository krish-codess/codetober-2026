//! Workload driver: N clients (each its own connection) mixing short reads, money-transfer
//! transactions and long analytics reads, with think time between operations. Records every
//! operation's latency and reports percentiles, so the same run against the proxy and directly
//! against the primary gives the proxy's overhead.
//!
//!   loadgen bench --dsn DSN [--clients 100] [--duration 30] [--think-ms 0]
//!                 [--mix read=80,txn=15,analytics=5] [--seed 1] [--label name] [--out file.json]

use std::collections::BTreeMap;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering::Relaxed};
use std::time::{Duration, Instant};

use anyhow::{Context, Result, bail};
use rand::rngs::Xoshiro256PlusPlus;
use rand::{RngExt, SeedableRng};
use serde::Serialize;
use tokio_postgres::Client;

const OPS: [&str; 3] = ["read", "txn", "analytics"];

#[derive(Default)]
struct Samples {
    /// Latency in microseconds, per operation.
    us: [Vec<u32>; 3],
    errors: BTreeMap<String, u64>,
}

#[derive(Serialize)]
pub struct OpReport {
    count: usize,
    per_sec: f64,
    p50_ms: f64,
    p95_ms: f64,
    p99_ms: f64,
    p999_ms: f64,
    max_ms: f64,
}

#[derive(Serialize)]
pub struct Report {
    label: String,
    target: String,
    clients_requested: usize,
    clients_connected: usize,
    duration_s: f64,
    think_ms: u64,
    mix: BTreeMap<String, u32>,
    seed: u64,
    connect_p50_ms: f64,
    connect_p99_ms: f64,
    ops: BTreeMap<String, OpReport>,
    errors: BTreeMap<String, u64>,
}

fn pct(sorted: &[u32], p: f64) -> f64 {
    if sorted.is_empty() {
        return 0.0;
    }
    let i = ((sorted.len() as f64 * p).ceil() as usize).clamp(1, sorted.len()) - 1;
    sorted[i] as f64 / 1000.0
}

fn parse_mix(s: &str) -> Result<[u32; 3]> {
    let mut w = [0u32; 3];
    for part in s.split(',') {
        let (k, v) = part.split_once('=').context("--mix entries look like read=80")?;
        let i =
            OPS.iter().position(|o| *o == k).with_context(|| format!("unknown op {k}; use read, txn, analytics"))?;
        w[i] = v.parse().context("mix weight must be an integer")?;
    }
    if w.iter().sum::<u32>() == 0 {
        bail!("mix weights sum to zero");
    }
    Ok(w)
}

async fn connect(dsn: &str) -> Result<Client> {
    let (client, conn) = tokio_postgres::connect(dsn, tokio_postgres::NoTls).await?;
    tokio::spawn(async move {
        let _ = conn.await;
    });
    Ok(client)
}

fn code(e: &tokio_postgres::Error) -> String {
    e.code().map(|c| c.code().to_string()).unwrap_or_else(|| if e.is_closed() { "closed".into() } else { "io".into() })
}

async fn op(
    c: &mut Client,
    which: usize,
    rng: &mut Xoshiro256PlusPlus,
    accounts: &[i64],
) -> Result<(), tokio_postgres::Error> {
    match which {
        0 => {
            let a = accounts[rng.random_range(0..accounts.len())];
            c.query(
                "select id, amount_cents, status, created_at from app.orders where account_id = $1 order by created_at desc limit 10",
                &[&a],
            )
            .await?;
        }
        1 => {
            let (mut x, mut y) =
                (accounts[rng.random_range(0..accounts.len())], accounts[rng.random_range(0..accounts.len())]);
            if x == y {
                y = accounts[(accounts.iter().position(|v| *v == x).unwrap() + 1) % accounts.len()];
            }
            // Lock in id order so concurrent transfers cannot deadlock.
            let forward = x < y;
            if !forward {
                std::mem::swap(&mut x, &mut y);
            }
            let tx = c.transaction().await?;
            let delta: i64 = if forward { -1 } else { 1 };
            tx.execute(
                "update app.accounts set balance_cents = balance_cents + $2 where id = $1 and balance_cents + $2 >= 0",
                &[&x, &delta],
            )
            .await?;
            tx.execute(
                "update app.accounts set balance_cents = balance_cents - $2 where id = $1 and balance_cents - $2 >= 0",
                &[&y, &delta],
            )
            .await?;
            let (from, to) = if forward { (x, y) } else { (y, x) };
            tx.execute(
                "insert into app.transfers (from_account, to_account, amount_cents, idempotency_key) values ($1, $2, 1, $3::text::uuid)",
                &[&from, &to, &uuid(rng)],
            )
            .await?;
            tx.commit().await?;
        }
        _ => {
            let day = rng.random_range(0..170);
            let start = "2026-04-01T00:00:00Z";
            c.query(
                "select a.region, date_trunc('day', o.created_at) as day, count(*), sum(o.amount_cents)::int8
                 from app.orders o join app.accounts a on a.id = o.account_id
                 where o.created_at >= $1::text::timestamptz + make_interval(days => $2)
                   and o.created_at < $1::text::timestamptz + make_interval(days => $2 + 7)
                 group by 1, 2 order by 1, 2",
                &[&start, &day],
            )
            .await?;
        }
    }
    Ok(())
}

fn uuid(rng: &mut Xoshiro256PlusPlus) -> String {
    let b: [u8; 16] = rng.random();
    let h: String = b.iter().map(|x| format!("{x:02x}")).collect();
    format!("{}-{}-4{}-a{}-{}", &h[0..8], &h[8..12], &h[13..16], &h[17..20], &h[20..32])
}

pub async fn run(args: &[String]) -> Result<()> {
    let dsn: String = crate::arg(args, "--dsn", String::new())?;
    if dsn.is_empty() {
        bail!("--dsn is required");
    }
    let clients: usize = crate::arg(args, "--clients", 100)?;
    let duration = Duration::from_secs_f64(crate::arg(args, "--duration", 30.0)?);
    let think_ms: u64 = crate::arg(args, "--think-ms", 0)?;
    let mix = parse_mix(&crate::arg(args, "--mix", "read=80,txn=15,analytics=5".to_string())?)?;
    let seed: u64 = crate::arg(args, "--seed", 1)?;
    let label: String = crate::arg(args, "--label", "bench".to_string())?;
    let out: String = crate::arg(args, "--out", String::new())?;

    let probe = connect(&dsn).await.context("first connection")?;
    let accounts: Arc<Vec<i64>> = Arc::new(
        probe
            .query("select id from app.accounts order by id limit 20000", &[])
            .await?
            .iter()
            .map(|r| r.get(0))
            .collect(),
    );
    drop(probe);

    // Connect everyone first (bounded concurrency), then start the clock.
    let gate = Arc::new(tokio::sync::Semaphore::new(200));
    let mut handles = Vec::with_capacity(clients);
    for _ in 0..clients {
        let (dsn, gate) = (dsn.clone(), gate.clone());
        handles.push(tokio::spawn(async move {
            let _p = gate.acquire_owned().await.unwrap();
            let t = Instant::now();
            connect(&dsn).await.map(|c| (c, t.elapsed()))
        }));
    }
    let mut conns = Vec::new();
    let mut connect_us = Vec::new();
    let mut connect_errors = 0u64;
    for h in handles {
        match h.await? {
            Ok((c, t)) => {
                connect_us.push(t.as_micros() as u32);
                conns.push(c);
            }
            Err(_) => connect_errors += 1,
        }
    }
    connect_us.sort_unstable();
    eprintln!("{label}: {} of {clients} clients connected; running {duration:?}", conns.len());

    let stop = Arc::new(AtomicBool::new(false));
    let total: u32 = mix.iter().sum();
    let mut workers = Vec::new();
    let started = Instant::now();
    for (i, mut c) in conns.into_iter().enumerate() {
        let (stop, accounts) = (stop.clone(), accounts.clone());
        workers.push(tokio::spawn(async move {
            let mut rng = Xoshiro256PlusPlus::seed_from_u64(seed.wrapping_mul(1_000_003).wrapping_add(i as u64));
            let mut s = Samples::default();
            // Stagger starts so thousands of clients do not fire in lockstep.
            if think_ms > 0 {
                tokio::time::sleep(Duration::from_millis(rng.random_range(0..think_ms))).await;
            }
            while !stop.load(Relaxed) {
                let roll = rng.random_range(0..total);
                let which = if roll < mix[0] {
                    0
                } else if roll < mix[0] + mix[1] {
                    1
                } else {
                    2
                };
                let t = Instant::now();
                match op(&mut c, which, &mut rng, &accounts).await {
                    Ok(()) => s.us[which].push(t.elapsed().as_micros().min(u32::MAX as u128) as u32),
                    Err(e) => *s.errors.entry(format!("{}:{}", OPS[which], code(&e))).or_default() += 1,
                }
                if think_ms > 0 {
                    tokio::time::sleep(Duration::from_millis(think_ms)).await;
                }
            }
            s
        }));
    }
    tokio::time::sleep(duration).await;
    stop.store(true, Relaxed);
    let mut all = Samples::default();
    for w in workers {
        let s = w.await?;
        for i in 0..3 {
            all.us[i].extend(&s.us[i]);
        }
        for (k, v) in s.errors {
            *all.errors.entry(k).or_default() += v;
        }
    }
    let elapsed = started.elapsed().as_secs_f64();
    if connect_errors > 0 {
        all.errors.insert("connect".into(), connect_errors);
    }
    let mut ops = BTreeMap::new();
    for (op, v) in OPS.iter().zip(all.us.iter_mut()) {
        v.sort_unstable();
        ops.insert(
            op.to_string(),
            OpReport {
                count: v.len(),
                per_sec: v.len() as f64 / elapsed,
                p50_ms: pct(v, 0.50),
                p95_ms: pct(v, 0.95),
                p99_ms: pct(v, 0.99),
                p999_ms: pct(v, 0.999),
                max_ms: v.last().map_or(0.0, |m| *m as f64 / 1000.0),
            },
        );
    }
    // The target without its password.
    let target = match dsn.split_once('@') {
        Some((_, host)) => host.to_string(),
        None => dsn.clone(),
    };
    let report = Report {
        label,
        target,
        clients_requested: clients,
        clients_connected: connect_us.len(),
        duration_s: elapsed,
        think_ms,
        mix: OPS.iter().zip(mix).map(|(k, v)| (k.to_string(), v)).collect(),
        seed,
        connect_p50_ms: pct(&connect_us, 0.5),
        connect_p99_ms: pct(&connect_us, 0.99),
        ops,
        errors: all.errors,
    };
    let json = serde_json::to_string_pretty(&report)?;
    println!("{json}");
    if !out.is_empty() {
        std::fs::write(&out, &json).with_context(|| format!("write {out}"))?;
    }
    Ok(())
}
