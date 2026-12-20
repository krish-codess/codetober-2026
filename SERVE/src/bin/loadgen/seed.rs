//! Seed data generator: raw CSVs with the defects real feeds have (see load.rs for the loader).
//!
//! The generator also writes `manifest.json` with the number of defects it injected per
//! reason, so tests can check the loader quarantined exactly those rows and nothing else.

use std::collections::BTreeMap;
use std::fs;
use std::path::Path;

use anyhow::Result;
use rand::rngs::Xoshiro256PlusPlus;
use rand::{RngExt, SeedableRng};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::timefmt;

/// Fixed generation clock so the same seed produces byte-identical files.
pub const GEN_NOW: i64 = 1_790_812_800; // 2026-10-01T00:00:00Z
const FUTURE: i64 = GEN_NOW + 10 * 365 * 86_400;
const REGIONS: [&str; 4] = ["na", "eu", "apac", "latam"];
pub const STATUSES: [&str; 4] = ["pending", "paid", "shipped", "cancelled"];
pub const INITIAL_BALANCE_CENTS: i64 = 100_000;

#[derive(Serialize, Deserialize, Default)]
pub struct Manifest {
    pub seed: u64,
    pub generated_at: String,
    pub files: BTreeMap<String, FileInfo>,
    /// file -> reason -> rows the generator made invalid on purpose
    pub injected: BTreeMap<String, BTreeMap<String, u64>>,
    /// file -> rule -> rows that need normalising but are valid
    pub normalisable: BTreeMap<String, BTreeMap<String, u64>>,
}

#[derive(Serialize, Deserialize, Default)]
pub struct FileInfo {
    pub lines: u64,
    pub sha256: String,
}

fn csv_field(s: &str) -> String {
    if s.contains([',', '"', '\n', '\r']) { format!("\"{}\"", s.replace('"', "\"\"")) } else { s.to_string() }
}

pub fn parse_csv_line(line: &str) -> Result<Vec<String>, &'static str> {
    let mut fields = Vec::new();
    let mut cur = String::new();
    let mut chars = line.chars().peekable();
    let mut quoted = false;
    let mut at_start = true;
    while let Some(c) = chars.next() {
        if quoted {
            if c == '"' {
                if chars.peek() == Some(&'"') {
                    chars.next();
                    cur.push('"');
                } else {
                    quoted = false;
                    if !matches!(chars.peek(), None | Some(',')) {
                        return Err("malformed_csv");
                    }
                }
            } else {
                cur.push(c);
            }
        } else if c == '"' && at_start {
            quoted = true;
            at_start = false;
        } else if c == '"' {
            return Err("malformed_csv");
        } else if c == ',' {
            fields.push(std::mem::take(&mut cur));
            at_start = true;
        } else {
            cur.push(c);
            at_start = false;
        }
    }
    if quoted {
        return Err("malformed_csv");
    }
    fields.push(cur);
    Ok(fields)
}

struct Gen {
    rng: Xoshiro256PlusPlus,
    injected: BTreeMap<String, u64>,
    normal: BTreeMap<String, u64>,
}

impl Gen {
    fn chance(&mut self, p: f64) -> bool {
        self.rng.random_bool(p)
    }
    fn inject(&mut self, reason: &str) {
        *self.injected.entry(reason.into()).or_default() += 1;
    }
    fn normalise(&mut self, rule: &str) {
        *self.normal.entry(rule.into()).or_default() += 1;
    }
    fn uuid(&mut self) -> String {
        let b: [u8; 16] = self.rng.random();
        let h: String = b.iter().map(|x| format!("{x:02x}")).collect();
        format!("{}-{}-4{}-a{}-{}", &h[0..8], &h[8..12], &h[13..16], &h[17..20], &h[20..32])
    }
    fn timestamp(&mut self, secs: i64) -> String {
        match self.rng.random_range(0..100) {
            0..60 => timefmt::rfc3339(secs),
            60..85 => {
                self.normalise("timestamp_pg_text");
                timefmt::pg_text(secs)
            }
            _ => {
                self.normalise("timestamp_epoch");
                secs.to_string()
            }
        }
    }
    fn take(&mut self) -> (BTreeMap<String, u64>, BTreeMap<String, u64>) {
        (std::mem::take(&mut self.injected), std::mem::take(&mut self.normal))
    }
}

fn write_file(dir: &Path, name: &str, lines: &[Vec<u8>], m: &mut Manifest) -> Result<()> {
    let mut body = Vec::new();
    for l in lines {
        body.extend_from_slice(l);
        body.push(b'\n');
    }
    fs::write(dir.join(name), &body)?;
    let sha256 = Sha256::digest(&body).iter().map(|b| format!("{b:02x}")).collect();
    m.files.insert(name.into(), FileInfo { lines: lines.len() as u64 - 1, sha256 });
    Ok(())
}

pub fn generate(out: &str, seed: u64, args: &[String]) -> Result<()> {
    let n_products: i64 = crate::arg(args, "--products", 500)?;
    let n_accounts: i64 = crate::arg(args, "--accounts", 50_000)?;
    let n_orders: i64 = crate::arg(args, "--orders", 300_000)?;
    let dir = Path::new(out);
    fs::create_dir_all(dir)?;
    let mut g =
        Gen { rng: Xoshiro256PlusPlus::seed_from_u64(seed), injected: BTreeMap::new(), normal: BTreeMap::new() };
    let mut m = Manifest { seed, generated_at: timefmt::rfc3339(GEN_NOW), ..Default::default() };
    let words = ["steel", "oak", "blue", "lamp", "desk", "mug", "cable", "chair", "\"pro\"", "mini", "max", "kit"];

    // products: id,sku,name,price_cents
    let mut lines = vec![b"id,sku,name,price_cents".to_vec()];
    let mut good_products = Vec::new();
    for id in 1..=n_products {
        let letters: String = (0..3).map(|_| (b'A' + g.rng.random_range(0..26u8)) as char).collect();
        let mut sku = format!("{letters}-{:05}", id);
        let w1 = words[g.rng.random_range(0..words.len())];
        let w2 = words[g.rng.random_range(0..words.len())];
        let name = if g.chance(0.1) { format!("{w1}, {w2}") } else { format!("{w1} {w2}") };
        let mut price = g.rng.random_range(100..50_000i64).to_string();
        if g.chance(0.01) {
            g.inject("invalid_price");
            price = "0".into();
        } else if g.chance(0.01) {
            g.normalise("sku_uppercased");
            sku = sku.to_lowercase();
            good_products.push((format!("{letters}-{:05}", id), price.parse::<i64>().unwrap()));
        } else {
            good_products.push((sku.clone(), price.parse::<i64>().unwrap()));
        }
        lines.push(format!("{id},{sku},{},{price}", csv_field(&name)).into_bytes());
    }
    write_file(dir, "products.csv", &lines, &mut m)?;
    let (inj, norm) = g.take();
    m.injected.insert("products.csv".into(), inj);
    m.normalisable.insert("products.csv".into(), norm);

    // accounts: id,email,region,created_at
    let mut lines = vec![b"id,email,region,created_at".to_vec()];
    let mut good_accounts = Vec::new();
    let mut last_good: Option<Vec<u8>> = None;
    for id in 1..=n_accounts {
        if g.chance(0.005)
            && let Some(l) = last_good.clone()
        {
            g.inject("duplicate_row");
            lines.push(l);
        }
        let created = GEN_NOW - 400 * 86_400 + id * (390 * 86_400 / n_accounts.max(1));
        let mut email = format!("user{id}@example.{}", ["com", "org", "net"][(id % 3) as usize]);
        let mut region = REGIONS[g.rng.random_range(0..4)].to_string();
        let mut good = true;
        match g.rng.random_range(0..1000) {
            0..20 => {
                g.normalise("email_case_or_space");
                email = format!("  {}", email.to_uppercase());
            }
            20..23 => {
                g.inject("missing_email");
                email.clear();
                good = false;
            }
            23..25 => {
                g.inject("invalid_email");
                email = format!("user{id}");
                good = false;
            }
            25..35 => {
                g.normalise("region_synonym");
                region = match region.as_str() {
                    "na" => "North America",
                    "eu" => "Europe",
                    "apac" => "APAC ",
                    _ => "LatAm",
                }
                .into();
            }
            35..38 => {
                g.inject("missing_region");
                region.clear();
                good = false;
            }
            _ => {}
        }
        let ts = if good && g.chance(0.001) {
            g.inject("invalid_timestamp");
            good = false;
            "last tuesday".to_string()
        } else {
            g.timestamp(created)
        };
        let line = format!("{id},{},{},{ts}", csv_field(&email), csv_field(&region)).into_bytes();
        if good {
            good_accounts.push(id);
            last_good = Some(line.clone());
            if g.chance(0.001) {
                // Same id, different content: which one is right is unknowable, so the second is quarantined.
                g.inject("conflicting_duplicate");
                lines.push(line.clone());
                lines.push(format!("{id},other{id}@example.com,eu,{}", timefmt::rfc3339(created)).into_bytes());
                continue;
            }
        }
        lines.push(line);
    }
    write_file(dir, "accounts.csv", &lines, &mut m)?;
    let (inj, norm) = g.take();
    m.injected.insert("accounts.csv".into(), inj);
    m.normalisable.insert("accounts.csv".into(), norm);

    // orders: idempotency_key,account_id,sku,quantity,amount,status,created_at
    let mut lines = vec![b"idempotency_key,account_id,sku,quantity,amount,status,created_at".to_vec()];
    let mut last_good: Option<Vec<u8>> = None;
    let span = 180 * 86_400;
    for i in 0..n_orders {
        if g.chance(0.01)
            && let Some(l) = last_good.clone()
        {
            // A producer retried and the event arrived twice.
            g.inject("duplicate_row");
            lines.push(l);
        }
        let key = g.uuid();
        let account = good_accounts[g.rng.random_range(0..good_accounts.len())].to_string();
        let (sku, price) = good_products[g.rng.random_range(0..good_products.len())].clone();
        let qty = g.rng.random_range(1..6i64);
        let mut amount = (price * qty).to_string();
        let mut status = STATUSES[g.rng.random_range(0..4)].to_string();
        let mut created = GEN_NOW - span + i * span / n_orders;
        let (mut account, mut sku, mut qty_s) = (account, sku, qty.to_string());
        let (mut good, mut corrupt) = (true, false);
        match g.rng.random_range(0..10_000) {
            0..20 => {
                g.inject("missing_account");
                account.clear();
                good = false;
            }
            20..30 => {
                g.inject("unknown_account");
                account = (10_000_000 + i).to_string();
                good = false;
            }
            30..40 => {
                g.inject("unknown_product");
                sku = "ZZZ-99999".into();
                good = false;
            }
            40..50 => {
                g.inject("invalid_quantity");
                qty_s = if i % 2 == 0 { "0".into() } else { "two".into() };
                good = false;
            }
            50..70 => {
                g.inject("invalid_amount");
                amount = if i % 2 == 0 { "-5".into() } else { "0".into() };
                good = false;
            }
            70..80 => {
                g.inject("unknown_status");
                status = "refunded".into();
                good = false;
            }
            80..85 => {
                g.inject("future_timestamp");
                created = FUTURE;
                good = false;
            }
            85..90 => {
                g.inject("invalid_utf8");
                corrupt = true;
                good = false;
            }
            90..390 => {
                g.normalise("status_case_or_space");
                status = format!(" {} ", status.to_uppercase());
            }
            390..890 => {
                g.normalise("amount_in_dollars");
                let cents: i64 = amount.parse().unwrap();
                amount = format!("{}.{:02}", cents / 100, cents % 100);
            }
            890..1090 => {
                // Arrived days after it happened: valid, but out of order.
                g.normalise("late_arrival");
                created -= g.rng.random_range(1..30) * 86_400;
            }
            _ => {}
        }
        let ts = g.timestamp(created);
        let mut line = format!("{key},{account},{sku},{qty_s},{amount},{status},{ts}").into_bytes();
        if corrupt {
            // A byte that is not valid UTF-8, where the sku starts.
            line[key.len() + account.len() + 2] = 0xFF;
        }
        if good {
            last_good = Some(line.clone());
        }
        lines.push(line);
    }
    write_file(dir, "orders.csv", &lines, &mut m)?;
    let (inj, norm) = g.take();
    m.injected.insert("orders.csv".into(), inj);
    m.normalisable.insert("orders.csv".into(), norm);
    fs::write(dir.join("manifest.json"), serde_json::to_string_pretty(&m)?)?;
    println!("wrote {} ({} products, {} accounts, {} orders)", dir.display(), n_products, n_accounts, n_orders);
    Ok(())
}
