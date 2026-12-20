// Data tests that run on every build, real or synthetic. Each query returns the rows that violate
// the contract; any row fails the build. A pipeline that runs and produces wrong data stops here.
import { type Conn, rows } from './duck.ts';

export interface Contract { dataset: string; name: string; sql: string }

const between = (dataset: string, name: string, expr: string, lo: number, hi: number): Contract => ({
  dataset, name, sql: `SELECT v FROM (SELECT (${expr}) AS v) WHERE v IS NULL OR v NOT BETWEEN ${lo} AND ${hi}`,
});
const unique = (dataset: string, table: string, key: string): Contract => ({
  dataset, name: `${table} unique on (${key})`, sql: `SELECT ${key}, count(*) FROM ${table} GROUP BY ALL HAVING count(*) > 1`,
});
const refs = (dataset: string, table: string, col: string, parent: string, pcol: string): Contract => ({
  dataset, name: `${table}.${col} -> ${parent}.${pcol}`, sql: `SELECT ${col} FROM ${table} WHERE ${col} IS NOT NULL AND ${col} NOT IN (SELECT ${pcol} FROM ${parent})`,
});

export const CONTRACTS: Contract[] = [
  between('chinook', 'tracks row count', 'SELECT count(*) FROM tracks', 3000, 4000),
  between('chinook', 'invoice_lines row count', 'SELECT count(*) FROM invoice_lines', 2000, 2500),
  unique('chinook', 'playlist_tracks', 'playlist_id, track_id'),
  refs('chinook', 'albums', 'artist_id', 'artists', 'artist_id'),
  refs('chinook', 'tracks', 'album_id', 'albums', 'album_id'),
  refs('chinook', 'invoice_lines', 'track_id', 'tracks', 'track_id'),
  refs('chinook', 'invoices', 'customer_id', 'customers', 'customer_id'),
  refs('chinook', 'employees', 'reports_to', 'employees', 'employee_id'),
  { dataset: 'chinook', name: 'exactly one employee has no manager', sql: `SELECT n FROM (SELECT count(*) n FROM employees WHERE reports_to IS NULL) WHERE n <> 1` },
  { dataset: 'chinook', name: 'invoice total = sum of its lines', sql: `SELECT i.invoice_id FROM invoices i JOIN (SELECT invoice_id, sum(unit_price * quantity) s FROM invoice_lines GROUP BY 1) l USING (invoice_id) WHERE i.total <> l.s` },

  between('taxi', 'trips row count', 'SELECT count(*) FROM trips', 50_000, 200_000),
  between('taxi', 'zones row count', 'SELECT count(*) FROM zones', 250, 300),
  unique('taxi', 'trips', 'trip_id'),
  refs('taxi', 'trips', 'pu_zone_id', 'zones', 'zone_id'),
  refs('taxi', 'trips', 'do_zone_id', 'zones', 'zone_id'),
  refs('taxi', 'trips', 'payment_type', 'payment_types', 'payment_type'),
  { dataset: 'taxi', name: 'every pickup inside the window', sql: `SELECT trip_id FROM trips WHERE pickup_at < TIMESTAMP '2024-01-01' OR pickup_at >= TIMESTAMP '2024-03-01'` },
  { dataset: 'taxi', name: 'no day without trips (a missing file shows up here)', sql: `SELECT d FROM range(DATE '2024-01-01', DATE '2024-03-01', INTERVAL 1 DAY) t(d) WHERE d::DATE NOT IN (SELECT DISTINCT pickup_at::DATE FROM trips)` },
  between('taxi', 'share of trips with no payment type', 'SELECT avg((payment_type IS NULL)::INT) FROM trips', 0.01, 0.15),
  between('taxi', 'share of refund rows (negative total)', 'SELECT avg((total_amount < 0)::INT) FROM trips', 0.0005, 0.02),
  between('taxi', 'median total amount, dollars', 'SELECT median(total_amount) FROM trips', 10, 40),
  between('taxi', 'median trip distance, miles', 'SELECT median(trip_distance) FROM trips', 0.5, 6),
  between('taxi', 'late arrivals present but rare', 'SELECT count(*) FILTER (late_arrival) FROM trips', 1, 1000),

  between('imdb', 'titles row count', 'SELECT count(*) FROM titles', 5_000, 100_000),
  unique('imdb', 'titles', 'tconst'),
  refs('imdb', 'ratings', 'tconst', 'titles', 'tconst'),
  refs('imdb', 'episodes', 'tconst', 'titles', 'tconst'),
  refs('imdb', 'episodes', 'parent_tconst', 'titles', 'tconst'),
  { dataset: 'imdb', name: 'episode parents are series', sql: `SELECT e.tconst FROM episodes e JOIN titles t ON t.tconst = e.parent_tconst WHERE t.title_type NOT IN ('tvSeries', 'tvMiniSeries')` },
  between('imdb', 'mean rating', 'SELECT avg(average_rating) FROM ratings', 5.5, 8.5),
  between('imdb', 'share of titles with no runtime', 'SELECT avg((runtime_minutes IS NULL)::INT) FROM titles', 0.005, 0.5),
  between('imdb', 'share of multi-genre titles', `SELECT avg((genres LIKE '%,%')::INT) FROM titles`, 0.3, 0.95),
  between('imdb', 'series with episodes', 'SELECT count(DISTINCT parent_tconst) FROM episodes', 20, 2000),
];

export function checkContracts(c: Conn, dataset: string): { name: string; violations: number; sample: unknown[] }[] {
  return CONTRACTS.filter((k) => k.dataset === dataset).map((k) => {
    const bad = rows(c, k.sql);
    return { name: k.name, violations: bad.length, sample: bad.slice(0, 3) };
  });
}
