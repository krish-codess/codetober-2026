// Synthetic raw sources for when the real ones are unavailable (offline, CI, IMDb's licence forbids
// redistributing a snapshot). Output is written in the real sources' own formats, with their column
// names, value distributions and defects as profiled in docs/data-profile.md, so the staging code
// cannot tell the difference. Seeded: the same seed writes the same bytes.
import { copyFileSync, mkdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { gzipSync } from 'node:zlib';
import { open, sqlPath } from './duck.ts';
import { rawDir, ROOT } from './fetch.ts';

export const SEED = Number(process.env.DUNGEON_SEED ?? 20240101);

/** mulberry32: small, fast, and identical on every platform. */
export function prng(seed: number) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

// --------------------------------------------------------------------------------------------- taxi

/**
 * One month of LPEP trips. Shape from the January 2024 profile: ~56k trips, evening peak, log-normal
 * distance (median ~1.8 mi), 6% of rows with the street-hail null block (payment, rate code,
 * passenger count, flags all NULL together), 0.3% refunds with every amount negated, ~5% zero-distance,
 * a handful of trips from the neighbouring months, a few absurd distances and backwards clocks.
 */
async function taxiMonth(file: string, month: number, seed: number) {
  const db = await open();
  const c = db.connect();
  const start = `TIMESTAMP '2024-${String(month).padStart(2, '0')}-01'`;
  const days = month === 2 ? 29 : 31;
  // Pickup zones follow the real skew: two East Harlem zones dominate.
  const hot = [74, 75, 95, 43, 166, 82, 41, 97, 7, 129, 42, 244, 152, 260, 65, 25];
  c.query(`SELECT setseed(${(seed % 1000) / 1000})`);
  c.query(`CREATE TABLE z AS SELECT range AS i FROM range(${days * 1820})`);
  c.query(`CREATE TABLE g AS SELECT i,
      random() r1, random() r2, random() r3, random() r4, random() r5, random() r6, random() r7, random() r8 FROM z`);
  c.query(`COPY (
    WITH base AS (
      SELECT i,
        -- hour of day: mix of a daytime bump and a 17:00 peak
        ${start} + INTERVAL (floor(r1 * ${days})) DAY
          + INTERVAL (floor(CASE WHEN r2 < 0.75 THEN 7 + r3 * 13 ELSE r3 * 24 END * 3600)) SECOND AS pickup,
        greatest(0, exp(0.58 + 0.9 * sqrt(-2 * ln(greatest(r4, 1e-9))) * cos(2 * pi() * r5)) - 0.15) AS dist,
        r6 < 0.06 AS hail_null, r7 < 0.003 AS refund, r8 AS r8, r1 AS r1, r2 AS r2, r3 AS r3
      FROM g
    ), t AS (
      SELECT *, CASE WHEN r8 < 0.05 THEN 0 ELSE round(dist, 2) END AS d,
        round(4 + 2.6 * dist + 6 * r3, 2) AS fare,
        CASE WHEN r2 < 0.6 THEN round((4 + 2.6 * dist) * (0.12 + r1 * 0.12), 2) ELSE 0 END AS tip
      FROM base
    )
    SELECT
      CASE WHEN r1 < 0.13 THEN 1 ELSE 2 END::INTEGER AS VendorID,
      pickup AS lpep_pickup_datetime,
      pickup + INTERVAL (CAST(120 + d * 240 + r2 * 300 AS INTEGER)) SECOND AS lpep_dropoff_datetime,
      CASE WHEN hail_null THEN NULL WHEN r3 < 0.002 THEN 'Y' ELSE 'N' END AS store_and_fwd_flag,
      CASE WHEN hail_null THEN NULL WHEN r8 < 0.033 THEN 5 WHEN r8 > 0.9999 THEN 99 ELSE 1 END::BIGINT AS RatecodeID,
      CASE WHEN r1 < 0.55 THEN ${JSON.stringify(hot)}[1 + CAST(floor(r3 * ${hot.length}) AS INTEGER)] ELSE 1 + CAST(floor(r2 * 263) AS INTEGER) END::INTEGER AS PULocationID,
      CASE WHEN r2 < 0.3 THEN ${JSON.stringify(hot)}[1 + CAST(floor(r1 * ${hot.length}) AS INTEGER)] ELSE 1 + CAST(floor(r3 * 265) AS INTEGER) END::INTEGER AS DOLocationID,
      CASE WHEN hail_null THEN NULL WHEN r3 < 0.009 THEN 0 WHEN r3 < 0.8 THEN 1 WHEN r3 < 0.88 THEN 2 WHEN r3 < 0.89 THEN 3 WHEN r3 < 0.9 THEN 4 WHEN r3 < 0.97 THEN 5 ELSE 6 END::BIGINT AS passenger_count,
      d AS trip_distance,
      CASE WHEN refund THEN -fare ELSE fare END AS fare_amount,
      CASE WHEN refund THEN 0 WHEN r2 < 0.45 THEN 0 WHEN r2 < 0.65 THEN 2.5 ELSE 1 END::DOUBLE AS extra,
      CASE WHEN refund THEN -0.5 WHEN r1 < 0.1 THEN 0 ELSE 0.5 END::DOUBLE AS mta_tax,
      CASE WHEN refund THEN 0 ELSE tip END AS tip_amount,
      CASE WHEN r8 BETWEEN 0.5 AND 0.52 THEN 6.94 ELSE 0 END::DOUBLE AS tolls_amount,
      NULL::DOUBLE AS ehail_fee,
      CASE WHEN refund THEN -1 ELSE 1 END::DOUBLE AS improvement_surcharge,
      round((CASE WHEN refund THEN -1 ELSE 1 END) * (fare + 1.5) + CASE WHEN refund THEN 0 ELSE tip END, 2) AS total_amount,
      CASE WHEN hail_null THEN NULL WHEN refund THEN 3 + CAST(r2 < 0.3 AS INTEGER) WHEN r2 < 0.66 THEN 1 ELSE 2 END::BIGINT AS payment_type,
      CASE WHEN hail_null THEN NULL WHEN r1 > 0.97 THEN 2 ELSE 1 END::BIGINT AS trip_type,
      CASE WHEN hail_null THEN NULL WHEN r3 < 0.28 THEN 2.75 ELSE 0 END::DOUBLE AS congestion_surcharge
    FROM t ORDER BY i
  ) TO ${sqlPath(file + '.tmp')} (FORMAT parquet)`);
  // Defects that the real files carry in small numbers, injected at fixed rows so they are reproducible.
  const prev = month === 1 ? `TIMESTAMP '2023-12-31 23:10:00'` : `TIMESTAMP '2024-01-31 22:40:00'`;
  c.query(`COPY (
      SELECT * REPLACE (CASE WHEN rn % 9001 = 0 THEN ${prev} + INTERVAL (rn % 40) MINUTE ELSE lpep_pickup_datetime END AS lpep_pickup_datetime,
                        CASE WHEN rn % 17011 = 0 THEN lpep_pickup_datetime - INTERVAL 5 MINUTE
                             WHEN rn % 9001 = 0 THEN ${prev} + INTERVAL (rn % 40 + 15) MINUTE ELSE lpep_dropoff_datetime END AS lpep_dropoff_datetime,
                        CASE WHEN rn % 1301 = 0 THEN 1200 + rn % 200000 ELSE trip_distance END AS trip_distance)
      EXCLUDE (rn)
      FROM (SELECT *, row_number() OVER () AS rn FROM read_parquet(${sqlPath(file + '.tmp')}))
    ) TO ${sqlPath(file)} (FORMAT parquet)`);
  c.close();
  db.reset();
}

// --------------------------------------------------------------------------------------------- imdb

const GENRES = ['Drama', 'Comedy', 'Action', 'Crime', 'Adventure', 'Thriller', 'Romance', 'Horror', 'Mystery', 'Sci-Fi', 'Fantasy', 'Animation', 'Biography', 'Family', 'History', 'Documentary', 'War', 'Music', 'Sport', 'Western', 'Musical', 'Reality-TV'];
const WORDS = ['Night', 'Shadow', 'River', 'Last', 'King', 'Dark', 'Blue', 'House', 'Fire', 'Stone', 'Silent', 'City', 'Road', 'Iron', 'Glass', 'Winter', 'Lost', 'Red', 'Echo', 'Garden', 'Storm', 'Ghost', 'Crown', 'Empire'];

function imdb(dir: string, seed: number) {
  const rnd = prng(seed);
  const pick = <T,>(xs: T[]) => xs[Math.floor(rnd() * xs.length)];
  const N = '\\N';
  const basics = ['tconst\ttitleType\tprimaryTitle\toriginalTitle\tisAdult\tstartYear\tendYear\truntimeMinutes\tgenres'];
  const ratings = ['tconst\taverageRating\tnumVotes'];
  const episodes = ['tconst\tparentTconst\tseasonNumber\tepisodeNumber'];
  let id = 1000;
  const tt = () => `tt${String(id++).padStart(7, '0')}`;
  const title = () => `${pick(WORDS)} ${pick(WORDS)}${rnd() < 0.2 ? ' ' + Math.ceil(rnd() * 4) : ''}`;
  const genres = () => {
    const k = rnd() < 0.25 ? 1 : rnd() < 0.5 ? 2 : 3;
    const g = [...new Set(Array.from({ length: k }, () => pick(GENRES)))].sort();
    return rnd() < 0.01 ? N : g.join(',');
  };
  // Votes are heavy-tailed: most titles have a few hundred, a few have millions.
  const votes = () => Math.round(40 * Math.exp(rnd() * 11.5));
  const rating = () => Math.min(9.6, Math.max(1.2, 6.4 + 1.1 * Math.sqrt(-2 * Math.log(rnd() + 1e-9)) * Math.cos(2 * Math.PI * rnd()))).toFixed(1);
  for (let i = 0; i < 24_000; i++) {
    const r = rnd();
    const type = r < 0.78 ? 'movie' : r < 0.9 ? 'tvSeries' : r < 0.94 ? 'tvMiniSeries' : r < 0.97 ? 'tvMovie' : r < 0.985 ? 'video' : 'short';
    const t = tt();
    const name = title();
    const start = 1920 + Math.floor(rnd() ** 0.5 * 105);
    const series = type === 'tvSeries' || type === 'tvMiniSeries';
    const end = series && rnd() < 0.7 ? String(start + Math.floor(rnd() * 12)) : N;
    const runtime = rnd() < 0.03 ? N : String(series ? 20 + Math.floor(rnd() * 40) : 70 + Math.floor(rnd() * 80));
    const v = votes();
    basics.push([t, type, name, rnd() < 0.1 ? title() : name, rnd() < 0.002 ? '1' : '0', String(start), type === 'movie' ? N : end, runtime, genres()].join('\t'));
    if (rnd() < 0.97) ratings.push([t, rating(), String(v)].join('\t'));
    if (series && v >= 150_000 && rnd() < 0.35) {
      const seasons = 1 + Math.floor(rnd() * 8);
      for (let s = 1; s <= seasons; s++) {
        for (let e = 1, n = 6 + Math.floor(rnd() * 16); e <= n; e++) {
          const et = tt();
          basics.push([et, 'tvEpisode', `Episode #${s}.${e}`, `Episode #${s}.${e}`, '0', String(start + s - 1), N, runtime, genres()].join('\t'));
          // Seasons and episode numbers are missing for some episodes in the real file.
          episodes.push([et, t, rnd() < 0.02 ? N : String(s), rnd() < 0.02 ? N : String(e)].join('\t'));
          if (rnd() < 0.9) ratings.push([et, rating(), String(Math.round(v / (50 + rnd() * 400)))].join('\t'));
        }
      }
    }
  }
  // Real-file defects in small numbers: a startYear after endYear, a non-numeric runtime, a duplicated
  // row, an orphaned episode pointing at a title that is not in the file.
  const bad = basics.findIndex((l, i) => i > 0 && l.includes('\ttvSeries\t') && !l.includes(`\t${N}\t`));
  if (bad > 0) {
    const f = basics[bad].split('\t');
    basics[bad] = [...f.slice(0, 5), String(Number(f[6]) + 3), f[5], ...f.slice(7)].join('\t');
  }
  basics.push(['tt9999901', 'movie', 'Untitled Project', 'Untitled Project', '0', '2021', N, 'Drama', N].join('\t'));
  ratings.push(['tt9999901', '7.0', '90000'].join('\t'));
  basics.push(basics[5]);
  episodes.push(['tt9999902', episodes[1].split('\t')[1], '1', '1'].join('\t'));
  for (const [name, lines] of [['imdb-basics', basics], ['imdb-ratings', ratings], ['imdb-episodes', episodes]] as const) {
    writeFileSync(join(dir, `${name}.tsv.gz`), gzipSync(lines.join('\n') + '\n', { level: 6 }));
  }
}

/** Write synthetic raw files and return their paths keyed by source id, like fetchSources. */
export async function generateSources(datasets: Set<string>, seed = SEED): Promise<Record<string, string>> {
  const dir = join(rawDir(), 'synthetic', String(seed));
  mkdirSync(dir, { recursive: true });
  const paths: Record<string, string> = {};
  if (datasets.has('chinook')) {
    // Chinook is MIT-licensed and small, so the real file ships in the repository instead of a generator.
    paths.chinook = join(dir, 'chinook.sqlite');
    copyFileSync(join(ROOT, 'data', 'vendor', 'Chinook_Sqlite.sqlite'), paths.chinook);
  }
  if (datasets.has('taxi')) {
    for (const m of [1, 2]) {
      const p = join(dir, `taxi-2024-0${m}.parquet`);
      await taxiMonth(p, m, seed + m);
      paths[`taxi-2024-0${m}`] = p;
    }
    paths['taxi-zones'] = join(dir, 'taxi-zones.csv');
    copyFileSync(join(ROOT, 'data', 'vendor', 'taxi_zone_lookup.csv'), paths['taxi-zones']);
  }
  if (datasets.has('imdb')) {
    imdb(dir, seed);
    for (const s of ['imdb-basics', 'imdb-ratings', 'imdb-episodes']) paths[s] = join(dir, `${s}.tsv.gz`);
  }
  return paths;
}
