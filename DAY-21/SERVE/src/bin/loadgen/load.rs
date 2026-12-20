//! Validation, quarantine and loading of the raw seed files; the profiler; EXPLAIN evidence.
//!
//! Every row is either loaded (after normalisation that has exactly one right answer) or kept
//! verbatim in `app.seed_quarantine` with a reason. A file is loaded once, identified by its
//! SHA-256: re-running is a no-op, and a changed file under a loaded name is refused.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs;
use std::path::Path;

use anyhow::{Context, Result, bail};
use sha2::{Digest, Sha256};

use crate::seed::{INITIAL_BALANCE_CENTS, STATUSES, parse_csv_line};
use crate::timefmt;

pub fn sha256_hex(b: &[u8]) -> String {
    Sha256::digest(b).iter().map(|x| format!("{x:02x}")).collect()
}

/// Rows of a file split into those that passed validation and those that did not.
pub struct Checked<T> {
    pub good: Vec<T>,
    /// (line number, raw line, reason)
    pub quarantined: Vec<(i32, String, String)>,
    pub rows_read: usize,
}

impl<T> Checked<T> {
    fn new() -> Self {
        Checked { good: Vec::new(), quarantined: Vec::new(), rows_read: 0 }
    }
}

type Line = (i32, String, Result<Vec<String>, &'static str>);

/// Data lines (after the header) as (line_no, raw, fields-or-reason).
fn lines(body: &[u8], fields: usize) -> impl Iterator<Item = Line> + '_ {
    body.split(|&b| b == b'\n').enumerate().skip(1).filter(|(_, l)| !l.is_empty()).map(move |(i, raw)| {
        let raw = raw.strip_suffix(b"\r").unwrap_or(raw);
        let line_no = i as i32 + 1;
        match std::str::from_utf8(raw) {
            Err(_) => (line_no, String::from_utf8_lossy(raw).into_owned(), Err("invalid_utf8")),
            Ok(s) => {
                let parsed =
                    parse_csv_line(s).and_then(|f| if f.len() == fields { Ok(f) } else { Err("wrong_field_count") });
                (line_no, s.to_string(), parsed)
            }
        }
    })
}

/// First wins. An identical repeat is a duplicate; a different row under the same key is a
/// conflict, and since which one is right cannot be known, the later one is held back.
fn dedupe(seen: &mut HashMap<String, String>, key: &str, raw: &str) -> Result<(), &'static str> {
    match seen.get(key) {
        Some(prev) if prev == raw => Err("duplicate_row"),
        Some(_) => Err("conflicting_duplicate"),
        None => {
            seen.insert(key.to_string(), raw.to_string());
            Ok(())
        }
    }
}

fn split<T>(out: &mut Checked<T>, line_no: i32, raw: String, row: Result<T, &'static str>) {
    out.rows_read += 1;
    match row {
        Ok(r) => out.good.push(r),
        Err(reason) => out.quarantined.push((line_no, raw, reason.into())),
    }
}

pub struct Product {
    pub id: i64,
    pub sku: String,
    pub name: String,
    pub price: i32,
}

pub fn check_products(body: &[u8]) -> Checked<Product> {
    let mut out = Checked::new();
    let mut seen = HashMap::new();
    for (line_no, raw, fields) in lines(body, 4) {
        let row = fields.and_then(|f| {
            let id: i64 = f[0].trim().parse().map_err(|_| "invalid_id")?;
            dedupe(&mut seen, &id.to_string(), &raw)?;
            let sku = f[1].trim().to_uppercase();
            let b = sku.as_bytes();
            let shape = b.len() == 9
                && b[..3].iter().all(u8::is_ascii_uppercase)
                && b[3] == b'-'
                && b[4..].iter().all(u8::is_ascii_digit);
            if !shape {
                return Err("invalid_sku");
            }
            let name = f[2].trim().to_string();
            if name.is_empty() || name.chars().count() > 200 {
                return Err("invalid_name");
            }
            let price: i32 = f[3].trim().parse().map_err(|_| "invalid_price")?;
            if price <= 0 {
                return Err("invalid_price");
            }
            Ok(Product { id, sku, name, price })
        });
        split(&mut out, line_no, raw, row);
    }
    out
}

pub struct Account {
    pub id: i64,
    pub email: String,
    pub region: String,
    pub created: i64,
}

fn check_time(raw: &str, now: i64) -> Result<i64, &'static str> {
    let t = timefmt::parse(raw).ok_or("invalid_timestamp")?;
    if t > now + 86_400 {
        return Err("future_timestamp");
    }
    Ok(t)
}

pub fn check_accounts(body: &[u8], now: i64) -> Checked<Account> {
    let mut out = Checked::new();
    let mut seen = HashMap::new();
    let mut emails = HashSet::new();
    for (line_no, raw, fields) in lines(body, 4) {
        let row = fields.and_then(|f| {
            let id: i64 = f[0].trim().parse().map_err(|_| "invalid_id")?;
            dedupe(&mut seen, &id.to_string(), &raw)?;
            let email = f[1].trim().to_lowercase();
            if email.is_empty() {
                return Err("missing_email");
            }
            let valid = email.split_once('@').is_some_and(|(user, host)| {
                !user.is_empty() && host.contains('.') && !host.starts_with('.') && !host.ends_with('.')
            });
            if !valid {
                return Err("invalid_email");
            }
            let region = match f[2].trim().to_lowercase().as_str() {
                "" => return Err("missing_region"),
                "na" | "north america" => "na",
                "eu" | "europe" => "eu",
                "apac" => "apac",
                "latam" => "latam",
                _ => return Err("unknown_region"),
            };
            let created = check_time(&f[3], now)?;
            if !emails.insert(email.clone()) {
                return Err("duplicate_email");
            }
            Ok(Account { id, email, region: region.into(), created })
        });
        split(&mut out, line_no, raw, row);
    }
    out
}

pub struct Order {
    pub key: String,
    pub account: i64,
    pub product: i64,
    pub quantity: i32,
    pub amount: i64,
    pub status: String,
    pub created: i64,
}

/// Integer cents, or dollars with exactly two decimals. Anything else is ambiguous.
pub fn parse_amount(raw: &str) -> Result<i64, &'static str> {
    let s = raw.trim();
    let cents = match s.split_once('.') {
        Some((d, c)) if c.len() == 2 && c.bytes().all(|b| b.is_ascii_digit()) => {
            d.parse::<i64>().map_err(|_| "invalid_amount")? * 100 + c.parse::<i64>().unwrap()
        }
        Some(_) => return Err("invalid_amount"),
        None => s.parse().map_err(|_| "invalid_amount")?,
    };
    if cents <= 0 {
        return Err("invalid_amount");
    }
    Ok(cents)
}

fn uuid_shape(k: &[u8]) -> bool {
    k.len() == 36
        && k.iter()
            .enumerate()
            .all(|(i, c)| if [8, 13, 18, 23].contains(&i) { *c == b'-' } else { c.is_ascii_hexdigit() })
}

pub fn check_orders(body: &[u8], now: i64, accounts: &HashSet<i64>, products: &HashMap<String, i64>) -> Checked<Order> {
    let mut out = Checked::new();
    let mut seen = HashMap::new();
    for (line_no, raw, fields) in lines(body, 7) {
        let row = fields.and_then(|f| {
            let key = f[0].trim().to_lowercase();
            if !uuid_shape(key.as_bytes()) {
                return Err("invalid_idempotency_key");
            }
            dedupe(&mut seen, &key, &raw)?;
            let account = f[1].trim();
            if account.is_empty() {
                return Err("missing_account");
            }
            let account: i64 = account.parse().map_err(|_| "unknown_account")?;
            if !accounts.contains(&account) {
                return Err("unknown_account");
            }
            let product = *products.get(&f[2].trim().to_uppercase()).ok_or("unknown_product")?;
            let quantity: i32 = f[3].trim().parse().map_err(|_| "invalid_quantity")?;
            if !(1..=100).contains(&quantity) {
                return Err("invalid_quantity");
            }
            let amount = parse_amount(&f[4])?;
            let status = f[5].trim().to_lowercase();
            if !STATUSES.contains(&status.as_str()) {
                return Err("unknown_status");
            }
            let created = check_time(&f[6], now)?;
            Ok(Order { key, account, product, quantity, amount, status, created })
        });
        split(&mut out, line_no, raw, row);
    }
    out
}

const BATCH: usize = 10_000;

async fn quarantine(tx: &tokio_postgres::Transaction<'_>, file: &str, rows: &[(i32, String, String)]) -> Result<()> {
    for chunk in rows.chunks(BATCH) {
        let lines: Vec<i32> = chunk.iter().map(|r| r.0).collect();
        let raw: Vec<&str> = chunk.iter().map(|r| r.1.as_str()).collect();
        let reasons: Vec<&str> = chunk.iter().map(|r| r.2.as_str()).collect();
        tx.execute(
            "insert into app.seed_quarantine (source_file, line_no, raw_line, reason)
             select $1, l, r, why from unnest($2::int4[], $3::text[], $4::text[]) as t(l, r, why)
             on conflict (source_file, line_no) do nothing",
            &[&file, &lines, &raw, &reasons],
        )
        .await?;
    }
    Ok(())
}

/// Ok(Some(body)) when the file still needs loading; Ok(None) when this exact file is loaded.
async fn pending(c: &tokio_postgres::Client, dir: &Path, name: &str) -> Result<Option<Vec<u8>>> {
    let body = fs::read(dir.join(name)).with_context(|| format!("read {}", dir.join(name).display()))?;
    let sha = sha256_hex(&body);
    if let Some(row) = c.query_opt("select sha256 from app.seed_runs where source_file = $1", &[&name]).await? {
        if row.get::<_, String>(0) == sha {
            println!("{name}: already loaded (sha256 {}), skipping", &sha[..12]);
            return Ok(None);
        }
        bail!("{name} changed since it was loaded (raw inputs are immutable); give a new file a new name");
    }
    Ok(Some(body))
}

async fn finish<T>(tx: tokio_postgres::Transaction<'_>, name: &str, body: &[u8], ch: &Checked<T>) -> Result<()> {
    quarantine(&tx, name, &ch.quarantined).await?;
    let (r, l, q) = (ch.rows_read as i32, ch.good.len() as i32, ch.quarantined.len() as i32);
    tx.execute(
        "insert into app.seed_runs (source_file, sha256, rows_read, rows_loaded, rows_quarantined) values ($1, $2, $3, $4, $5)",
        &[&name, &sha256_hex(body), &r, &l, &q],
    )
    .await?;
    tx.commit().await?;
    println!("{name}: {r} rows read, {l} loaded, {q} quarantined");
    Ok(())
}

fn now_secs() -> i64 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0, |d| d.as_secs() as i64)
}

pub async fn load(dir: &str) -> Result<()> {
    let dir = Path::new(dir);
    let mut c = crate::connect(&crate::env_dsn("MIGRATE_DSN")?).await?;
    let now = now_secs();

    if let Some(body) = pending(&c, dir, "products.csv").await? {
        let ch = check_products(&body);
        let tx = c.transaction().await?;
        for chunk in ch.good.chunks(BATCH) {
            let ids: Vec<i64> = chunk.iter().map(|p| p.id).collect();
            let skus: Vec<&str> = chunk.iter().map(|p| p.sku.as_str()).collect();
            let names: Vec<&str> = chunk.iter().map(|p| p.name.as_str()).collect();
            let prices: Vec<i32> = chunk.iter().map(|p| p.price).collect();
            tx.execute(
                "insert into app.products (id, sku, name, price_cents)
                 select * from unnest($1::int8[], $2::text[], $3::text[], $4::int4[]) on conflict do nothing",
                &[&ids, &skus, &names, &prices],
            )
            .await?;
        }
        finish(tx, "products.csv", &body, &ch).await?;
    }

    if let Some(body) = pending(&c, dir, "accounts.csv").await? {
        let ch = check_accounts(&body, now);
        let tx = c.transaction().await?;
        for chunk in ch.good.chunks(BATCH) {
            let ids: Vec<i64> = chunk.iter().map(|a| a.id).collect();
            let emails: Vec<&str> = chunk.iter().map(|a| a.email.as_str()).collect();
            let regions: Vec<&str> = chunk.iter().map(|a| a.region.as_str()).collect();
            let created: Vec<f64> = chunk.iter().map(|a| a.created as f64).collect();
            tx.execute(
                "insert into app.accounts (id, email, region, balance_cents, created_at)
                 select id, email, region, $5, to_timestamp(ts)
                 from unnest($1::int8[], $2::text[], $3::text[], $4::float8[]) as t(id, email, region, ts)
                 on conflict do nothing",
                &[&ids, &emails, &regions, &created, &INITIAL_BALANCE_CENTS],
            )
            .await?;
        }
        finish(tx, "accounts.csv", &body, &ch).await?;
    }

    if let Some(body) = pending(&c, dir, "orders.csv").await? {
        let accounts: HashSet<i64> =
            c.query("select id from app.accounts", &[]).await?.iter().map(|r| r.get(0)).collect();
        let products: HashMap<String, i64> =
            c.query("select sku, id from app.products", &[]).await?.iter().map(|r| (r.get(0), r.get(1))).collect();
        let ch = check_orders(&body, now, &accounts, &products);
        let tx = c.transaction().await?;
        for chunk in ch.good.chunks(BATCH) {
            let keys: Vec<&str> = chunk.iter().map(|o| o.key.as_str()).collect();
            let acc: Vec<i64> = chunk.iter().map(|o| o.account).collect();
            let prod: Vec<i64> = chunk.iter().map(|o| o.product).collect();
            let qty: Vec<i32> = chunk.iter().map(|o| o.quantity).collect();
            let amt: Vec<i64> = chunk.iter().map(|o| o.amount).collect();
            let st: Vec<&str> = chunk.iter().map(|o| o.status.as_str()).collect();
            let ts: Vec<f64> = chunk.iter().map(|o| o.created as f64).collect();
            tx.execute(
                "insert into app.orders (idempotency_key, account_id, product_id, quantity, amount_cents, status, created_at)
                 select k::uuid, a, p, q, amt, s, to_timestamp(ts)
                 from unnest($1::text[], $2::int8[], $3::int8[], $4::int4[], $5::int8[], $6::text[], $7::float8[])
                      as t(k, a, p, q, amt, s, ts)
                 on conflict (idempotency_key) do nothing",
                &[&keys, &acc, &prod, &qty, &amt, &st, &ts],
            )
            .await?;
        }
        finish(tx, "orders.csv", &body, &ch).await?;
    }
    c.batch_execute("analyze app.accounts; analyze app.products; analyze app.orders").await?;
    Ok(())
}

// ---------------------------------------------------------------- profiling

struct Col {
    filled: u64,
    empty: u64,
    distinct: HashMap<String, u64>,
    min_len: usize,
    max_len: usize,
}

fn ts_format(v: &str) -> &'static str {
    if !v.is_empty() && v.bytes().all(|b| b.is_ascii_digit()) {
        "unix seconds"
    } else if v.ends_with('Z') {
        "RFC 3339 (...Z)"
    } else if v.ends_with("+00") {
        "PostgreSQL text (...+00)"
    } else {
        "unrecognised"
    }
}

pub fn profile(dir: &str) -> Result<()> {
    let dir = Path::new(dir);
    println!("# Raw seed data profile\n");
    println!(
        "Output of `loadgen profile --dir {}`. Counts are over data lines (the header is excluded).\n",
        dir.display()
    );
    let files: [(&str, &[&str]); 3] = [
        ("products.csv", &["id", "sku", "name", "price_cents"]),
        ("accounts.csv", &["id", "email", "region", "created_at"]),
        ("orders.csv", &["idempotency_key", "account_id", "sku", "quantity", "amount", "status", "created_at"]),
    ];
    for (name, cols) in files {
        let body = fs::read(dir.join(name)).with_context(|| format!("read {name}"))?;
        let mut stats: Vec<Col> = cols
            .iter()
            .map(|_| Col { filled: 0, empty: 0, distinct: HashMap::new(), min_len: usize::MAX, max_len: 0 })
            .collect();
        let (mut total, mut bad_utf8, mut bad_csv, mut dup_lines) = (0u64, 0u64, 0u64, 0u64);
        let mut seen_lines = HashSet::new();
        let mut formats: BTreeMap<&str, u64> = BTreeMap::new();
        for (_, raw, fields) in lines(&body, cols.len()) {
            total += 1;
            if !seen_lines.insert(raw) {
                dup_lines += 1;
            }
            let f = match fields {
                Ok(f) => f,
                Err("invalid_utf8") => {
                    bad_utf8 += 1;
                    continue;
                }
                Err(_) => {
                    bad_csv += 1;
                    continue;
                }
            };
            for (i, v) in f.iter().enumerate() {
                let s = &mut stats[i];
                if v.trim().is_empty() {
                    s.empty += 1;
                } else {
                    s.filled += 1;
                }
                s.min_len = s.min_len.min(v.len());
                s.max_len = s.max_len.max(v.len());
                *s.distinct.entry(v.clone()).or_default() += 1;
                if cols[i] == "created_at" {
                    *formats.entry(ts_format(v)).or_default() += 1;
                }
            }
        }
        println!("## {name}\n");
        println!(
            "{total} data lines; {bad_utf8} not valid UTF-8; {bad_csv} malformed or with the wrong number of fields; {dup_lines} exact duplicate lines.\n"
        );
        println!("| column | filled | empty | distinct | length | most common values |");
        println!("|---|---:|---:|---:|---|---|");
        for (i, s) in stats.iter().enumerate() {
            let mut top: Vec<_> = s.distinct.iter().collect();
            top.sort_by(|a, b| b.1.cmp(a.1).then(a.0.cmp(b.0)));
            let shown = if s.distinct.len() <= 30 {
                top.iter()
                    .take(8)
                    .map(|(v, n)| format!("`{}` {n}", v.replace('|', "\\|")))
                    .collect::<Vec<_>>()
                    .join(", ")
            } else {
                "(high cardinality)".into()
            };
            let len = if s.min_len == usize::MAX { "-".into() } else { format!("{}-{}", s.min_len, s.max_len) };
            println!("| {} | {} | {} | {} | {len} | {shown} |", cols[i], s.filled, s.empty, s.distinct.len());
        }
        if !formats.is_empty() {
            let f: Vec<String> = formats.iter().map(|(k, v)| format!("{k}: {v}")).collect();
            println!("\ncreated_at formats: {}.", f.join("; "));
        }
        println!();
    }
    Ok(())
}

// ---------------------------------------------------------------- EXPLAIN evidence

pub const Q1: &str = "select id, amount_cents, status, created_at from app.orders where account_id = 4242 order by created_at desc limit 10";
pub const Q2: &str = "select a.region, date_trunc('day', o.created_at) as day, count(*), sum(o.amount_cents)
from app.orders o join app.accounts a on a.id = o.account_id
where o.created_at >= '2026-08-01' and o.created_at < '2026-08-08'
group by 1, 2 order by 1, 2";

pub async fn explain() -> Result<()> {
    let mut c = crate::connect(&crate::env_dsn("MIGRATE_DSN")?).await?;
    fs::create_dir_all("docs/explain")?;
    let cases = [
        ("q1_recent_orders", Q1, "app.orders_account_recent"),
        ("q2_revenue_by_region_day", Q2, "app.orders_created_brin"),
    ];
    for (file, query, index) in cases {
        let mut out = format!("-- {file}\n{query}\n\n");
        for with_index in [false, true] {
            let tx = c.transaction().await?;
            if !with_index {
                // Dropped inside a transaction that is rolled back: the plan the table gets without it.
                tx.batch_execute(&format!("drop index {index}")).await?;
            }
            let rows = tx.query(&format!("explain (analyze, buffers, costs off) {query}"), &[]).await?;
            tx.rollback().await?;
            out.push_str(&format!("---- {} {index}\n", if with_index { "WITH" } else { "WITHOUT" }));
            for r in rows {
                out.push_str(r.get::<_, &str>(0));
                out.push('\n');
            }
            out.push('\n');
        }
        let size: String =
            c.query_one("select pg_size_pretty(pg_relation_size($1::regclass))", &[&index]).await?.get(0);
        let table: String = c.query_one("select pg_size_pretty(pg_relation_size('app.orders'))", &[]).await?.get(0);
        out.push_str(&format!("index size: {size} (table app.orders: {table})\n"));
        fs::write(format!("docs/explain/{file}.txt"), out)?;
        println!("wrote docs/explain/{file}.txt");
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::seed::{GEN_NOW, Manifest, generate};

    #[test]
    fn csv_parsing() {
        assert_eq!(parse_csv_line("a,\"b,c\",\"d \"\"q\"\"\"").unwrap(), ["a", "b,c", "d \"q\""]);
        assert_eq!(parse_csv_line("a,,c").unwrap(), ["a", "", "c"]);
        assert!(parse_csv_line("a,\"open").is_err());
        assert!(parse_csv_line("a,b\"c").is_err());
        assert!(parse_csv_line("\"x\"y,z").is_err());
    }

    #[test]
    fn amounts() {
        assert_eq!(parse_amount("1234"), Ok(1234));
        assert_eq!(parse_amount("12.34"), Ok(1234));
        assert_eq!(parse_amount(" 0.05 "), Ok(5));
        for bad in ["0", "-5", "1.5", "1.234", "abc", ""] {
            assert!(parse_amount(bad).is_err(), "{bad}");
        }
    }

    /// The loader quarantines exactly the rows the generator broke on purpose, per reason, and
    /// loads everything else; the generator's manifest is the ground truth.
    #[test]
    fn loader_quarantines_exactly_the_injected_defects() {
        let dir = std::env::temp_dir().join(format!("tensock-seed-test-{}", std::process::id()));
        let args: Vec<String> =
            ["--products", "300", "--accounts", "4000", "--orders", "30000"].iter().map(|s| s.to_string()).collect();
        generate(dir.to_str().unwrap(), 7, &args).unwrap();
        let m: Manifest = serde_json::from_slice(&fs::read(dir.join("manifest.json")).unwrap()).unwrap();
        let count = |rows: &[(i32, String, String)]| {
            let mut by: BTreeMap<String, u64> = BTreeMap::new();
            for r in rows {
                *by.entry(r.2.clone()).or_default() += 1;
            }
            by
        };
        let now = GEN_NOW + 86_400;
        let p = check_products(&fs::read(dir.join("products.csv")).unwrap());
        assert_eq!(count(&p.quarantined), m.injected["products.csv"]);
        let a = check_accounts(&fs::read(dir.join("accounts.csv")).unwrap(), now);
        assert_eq!(count(&a.quarantined), m.injected["accounts.csv"]);
        let accounts: HashSet<i64> = a.good.iter().map(|a| a.id).collect();
        let products: HashMap<String, i64> = p.good.iter().map(|p| (p.sku.clone(), p.id)).collect();
        let o = check_orders(&fs::read(dir.join("orders.csv")).unwrap(), now, &accounts, &products);
        assert_eq!(count(&o.quarantined), m.injected["orders.csv"]);
        assert_eq!(o.rows_read as u64, m.files["orders.csv"].lines);
        assert!(o.good.iter().all(|o| o.amount > 0 && STATUSES.contains(&o.status.as_str())));
        // Same seed, same bytes.
        let dir2 = dir.with_extension("again");
        generate(dir2.to_str().unwrap(), 7, &args).unwrap();
        assert_eq!(fs::read(dir.join("orders.csv")).unwrap(), fs::read(dir2.join("orders.csv")).unwrap());
        let _ = fs::remove_dir_all(&dir);
        let _ = fs::remove_dir_all(&dir2);
    }
}
