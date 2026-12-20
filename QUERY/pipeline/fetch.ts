// Stage 1: get raw inputs. Every raw file is stored content-addressed (raw/<source>/<sha256>.<ext>)
// and never overwritten, so any bundle can be rebuilt from exactly the bytes it came from.
// data/sources.lock.json records which snapshot each source resolves to.
import { createHash } from 'node:crypto';
import { copyFileSync, existsSync, mkdirSync, readFileSync, renameSync, statSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { log } from './log.ts';

export const ROOT = join(import.meta.dirname, '..');
export const LOCK_FILE = join(ROOT, 'data', 'sources.lock.json');

export interface Source {
  id: string;
  dataset: 'chinook' | 'taxi' | 'imdb';
  url: string;
  ext: string;
  /** Upstream republishes this file (IMDb daily), so a new hash on refresh is expected, not an error. */
  mutable: boolean;
  /** Committed copy used when the network is unavailable. Only for sources whose license allows it. */
  vendored?: string;
  license: string;
}

export const SOURCES: Source[] = [
  { id: 'chinook', dataset: 'chinook', url: 'https://github.com/lerocha/chinook-database/releases/download/v1.4.5/Chinook_Sqlite.sqlite', ext: 'sqlite', mutable: false, vendored: 'data/vendor/Chinook_Sqlite.sqlite', license: 'MIT (Luis Rocha)' },
  { id: 'taxi-2024-01', dataset: 'taxi', url: 'https://d37ci6vzurychx.cloudfront.net/trip-data/green_tripdata_2024-01.parquet', ext: 'parquet', mutable: false, license: 'NYC TLC open data' },
  { id: 'taxi-2024-02', dataset: 'taxi', url: 'https://d37ci6vzurychx.cloudfront.net/trip-data/green_tripdata_2024-02.parquet', ext: 'parquet', mutable: false, license: 'NYC TLC open data' },
  { id: 'taxi-zones', dataset: 'taxi', url: 'https://d37ci6vzurychx.cloudfront.net/misc/taxi_zone_lookup.csv', ext: 'csv', mutable: false, license: 'NYC TLC open data' },
  { id: 'imdb-basics', dataset: 'imdb', url: 'https://datasets.imdbws.com/title.basics.tsv.gz', ext: 'tsv.gz', mutable: true, license: 'IMDb non-commercial; not redistributed' },
  { id: 'imdb-ratings', dataset: 'imdb', url: 'https://datasets.imdbws.com/title.ratings.tsv.gz', ext: 'tsv.gz', mutable: true, license: 'IMDb non-commercial; not redistributed' },
  { id: 'imdb-episodes', dataset: 'imdb', url: 'https://datasets.imdbws.com/title.episode.tsv.gz', ext: 'tsv.gz', mutable: true, license: 'IMDb non-commercial; not redistributed' },
];

export interface LockEntry { sha256: string; bytes: number; fetchedAt: string; url: string }
export type Lock = Record<string, LockEntry>;

export function rawDir(): string {
  return process.env.DUNGEON_RAW_DIR ?? join(ROOT, '.data', 'raw');
}

export function readLock(): Lock {
  return existsSync(LOCK_FILE) ? (JSON.parse(readFileSync(LOCK_FILE, 'utf8')) as Lock) : {};
}

export function snapshotPath(s: Source, sha: string): string {
  return join(rawDir(), s.id, `${sha}.${s.ext}`);
}

export function sha256File(p: string): string {
  return createHash('sha256').update(readFileSync(p)).digest('hex');
}

/** Capped exponential backoff with jitter; the error from the last attempt is rethrown. */
export async function withRetry<T>(what: string, fn: () => Promise<T>, attempts = 4, baseMs = 500): Promise<T> {
  for (let i = 1; ; i++) {
    try {
      return await fn();
    } catch (e) {
      if (i >= attempts) throw e;
      const wait = Math.min(8000, baseMs * 2 ** (i - 1)) * (0.5 + Math.random() / 2);
      log.warn('retrying', { what, attempt: i, waitMs: Math.round(wait), error: String(e) });
      await new Promise((r) => setTimeout(r, wait));
    }
  }
}

async function download(url: string, dest: string): Promise<void> {
  const res = await fetch(url, { signal: AbortSignal.timeout(10 * 60_000) });
  if (!res.ok || !res.body) throw new Error(`GET ${url} -> ${res.status}`);
  const tmp = `${dest}.part`;
  mkdirSync(dirname(dest), { recursive: true });
  writeFileSync(tmp, Buffer.from(await res.arrayBuffer()));
  renameSync(tmp, dest);
}

/** Store a file under its own hash. Idempotent: an existing snapshot is left untouched. */
function store(s: Source, file: string): LockEntry & { path: string } {
  const sha = sha256File(file);
  const dest = snapshotPath(s, sha);
  if (!existsSync(dest)) {
    mkdirSync(dirname(dest), { recursive: true });
    copyFileSync(file, dest);
  }
  return { sha256: sha, bytes: statSync(dest).size, fetchedAt: new Date().toISOString(), url: s.url, path: dest };
}

/**
 * Resolve each source to a raw snapshot on disk. Reuses the locked snapshot when present; downloads
 * otherwise (or always with refresh). A stable source whose bytes changed upstream fails loudly
 * instead of silently changing every puzzle's answer.
 */
export async function fetchSources(datasets: Set<string>, opts: { refresh: boolean }): Promise<Record<string, string>> {
  const lock = readLock();
  const paths: Record<string, string> = {};
  for (const s of SOURCES.filter((x) => datasets.has(x.dataset))) {
    const locked = lock[s.id];
    if (locked && !opts.refresh && existsSync(snapshotPath(s, locked.sha256))) {
      paths[s.id] = snapshotPath(s, locked.sha256);
      continue;
    }
    const tmp = join(rawDir(), s.id, `download.${s.ext}`);
    let entry: LockEntry & { path: string };
    try {
      await withRetry(`download ${s.id}`, () => download(s.url, tmp));
      entry = store(s, tmp);
    } catch (e) {
      if (!s.vendored) throw new Error(`cannot fetch ${s.id} (${String(e)}); run with --synthetic to build from generated data`);
      log.warn('using vendored copy', { source: s.id, error: String(e) });
      entry = store(s, join(ROOT, s.vendored));
    }
    if (locked && locked.sha256 !== entry.sha256 && !s.mutable && !opts.refresh) {
      throw new Error(`${s.id} changed upstream (${locked.sha256} -> ${entry.sha256}); rerun with --refresh to accept`);
    }
    lock[s.id] = { sha256: entry.sha256, bytes: entry.bytes, fetchedAt: entry.fetchedAt, url: s.url };
    paths[s.id] = entry.path;
    log.info('fetched', { source: s.id, sha256: entry.sha256, bytes: entry.bytes });
  }
  writeFileSync(LOCK_FILE, JSON.stringify(lock, null, 2) + '\n');
  return paths;
}
