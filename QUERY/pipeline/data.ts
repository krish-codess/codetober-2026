// Data pipeline entry point: raw snapshots (fetched or generated) -> staged tables -> data contracts
// -> Parquet bundles + manifest. Each dataset is built in its own fresh database, so a run for one
// dataset is independent of the others and rerunning with the same inputs writes identical files.
//
//   node pipeline/data.ts [--synthetic] [--refresh] [--datasets chinook,taxi,imdb]
import { existsSync, mkdirSync, readFileSync, readdirSync, renameSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { parseArgs } from 'node:util';
import { checkContracts } from './contracts.ts';
import { open, rows, sqlPath } from './duck.ts';
import { fetchSources, ROOT, sha256File } from './fetch.ts';
import { generateSources } from './generate.ts';
import { log } from './log.ts';
import { BUNDLE_TABLES, createQuarantine, stageChinook, stageImdb, stageTaxi } from './stage.ts';

export const SITE_DIR = process.env.DUNGEON_SITE_DIR ?? join(ROOT, 'build', 'site');
export const BUNDLE_DIR = join(SITE_DIR, 'bundles');
export const QUARANTINE_DIR = join(ROOT, 'build', 'quarantine');

/** Trips are sorted by pickup time and cut into small row groups so a date filter skips most of the file. */
const ROW_GROUP_SIZE: Record<string, number> = { trips: 16_384 };

export interface BundleTable {
  name: string;
  file: string;
  rows: number;
  bytes: number;
  sha256: string;
  columns: { name: string; type: string; nullable: boolean }[];
}
export interface DatasetManifest {
  dataset: string;
  source: 'real' | 'synthetic';
  inputs: Record<string, string>;
  tables: BundleTable[];
  quarantine: Record<string, number>;
  builtMs: number;
}
export type BundleManifest = Record<string, DatasetManifest>;

export function readManifest(dir = BUNDLE_DIR): BundleManifest {
  const p = join(dir, 'manifest.json');
  return existsSync(p) ? (JSON.parse(readFileSync(p, 'utf8')) as BundleManifest) : {};
}

async function buildDataset(dataset: string, paths: Record<string, string>, source: 'real' | 'synthetic'): Promise<DatasetManifest> {
  const t0 = Date.now();
  const db = await open();
  const c = db.connect();
  try {
    createQuarantine(c);
    if (dataset === 'chinook') stageChinook(c, paths['chinook']);
    if (dataset === 'taxi') stageTaxi(c, [paths['taxi-2024-01'], paths['taxi-2024-02']], paths['taxi-zones']);
    if (dataset === 'imdb') stageImdb(c, paths['imdb-basics'], paths['imdb-ratings'], paths['imdb-episodes']);

    const failed = checkContracts(c, dataset).filter((r) => r.violations > 0);
    if (failed.length) throw new Error(`${dataset}: ${failed.length} data contract(s) failed: ${JSON.stringify(failed)}`);

    const out = join(BUNDLE_DIR, dataset);
    rmSync(out, { recursive: true, force: true });
    mkdirSync(out, { recursive: true });
    const tables: BundleTable[] = [];
    for (const name of BUNDLE_TABLES[dataset]) {
      const tmp = join(out, `${name}.parquet`);
      const rg = ROW_GROUP_SIZE[name] ? `, ROW_GROUP_SIZE ${ROW_GROUP_SIZE[name]}` : '';
      c.query(`COPY ${name} TO ${sqlPath(tmp)} (FORMAT parquet, COMPRESSION zstd${rg})`);
      const sha = sha256File(tmp);
      // Content-addressed file names let the CDN cache bundles forever; the manifest is the only mutable file.
      const file = `${name}-${sha.slice(0, 12)}.parquet`;
      renameSync(tmp, join(out, file));
      tables.push({
        name, file, sha256: sha, bytes: statSync(join(out, file)).size,
        rows: rows(c, `SELECT count(*) n FROM ${name}`)[0].n as number,
        columns: rows(c, `SELECT column_name, data_type, is_nullable FROM information_schema.columns WHERE table_name = '${name}' ORDER BY ordinal_position`).map((r) => ({
          name: r.column_name as string, type: r.data_type as string, nullable: r.is_nullable === 'YES',
        })),
      });
    }
    mkdirSync(QUARANTINE_DIR, { recursive: true });
    c.query(`COPY (SELECT * FROM quarantine ORDER BY ALL) TO ${sqlPath(join(QUARANTINE_DIR, `${dataset}.parquet`))} (FORMAT parquet)`);
    const quarantine = Object.fromEntries(rows(c, `SELECT source_table || ':' || reason k, count(*) n FROM quarantine GROUP BY 1 ORDER BY 1`).map((r) => [r.k, r.n]));
    const inputs = Object.fromEntries(Object.entries(paths).filter(([id]) => id.startsWith(dataset === 'taxi' ? 'taxi' : dataset)).map(([id, p]) => [id, sha256File(p)]));
    const m: DatasetManifest = { dataset, source, inputs, tables, quarantine, builtMs: Date.now() - t0 };
    log.info('bundle built', { dataset, source, ms: m.builtMs, tables: tables.map((t) => `${t.name}:${t.rows}`).join(' '), quarantine });
    return m;
  } finally {
    c.close();
    db.reset();
  }
}

export async function buildBundles(opts: { synthetic: boolean; refresh: boolean; datasets: string[] }) {
  const want = new Set(opts.datasets);
  const paths = opts.synthetic ? await generateSources(want) : await fetchSources(want, { refresh: opts.refresh });
  const manifest = readManifest();
  for (const d of opts.datasets) manifest[d] = await buildDataset(d, paths, opts.synthetic ? 'synthetic' : 'real');
  // Datasets dropped from the manifest leave no orphaned directories behind.
  for (const d of existsSync(BUNDLE_DIR) ? readdirSync(BUNDLE_DIR) : []) {
    if (d !== 'manifest.json' && !manifest[d]) rmSync(join(BUNDLE_DIR, d), { recursive: true, force: true });
  }
  writeFileSync(join(BUNDLE_DIR, 'manifest.json'), JSON.stringify(manifest, null, 2) + '\n');
  return manifest;
}

if (import.meta.main) {
  const { values } = parseArgs({
    options: {
      synthetic: { type: 'boolean', default: process.env.DUNGEON_DATA_SOURCE === 'synthetic' },
      refresh: { type: 'boolean', default: false },
      datasets: { type: 'string', default: Object.keys(BUNDLE_TABLES).join(',') },
    },
  });
  const datasets = values.datasets.split(',').filter((d) => d in BUNDLE_TABLES);
  if (!datasets.length) throw new Error(`--datasets must name some of ${Object.keys(BUNDLE_TABLES)}`);
  await buildBundles({ synthetic: values.synthetic, refresh: values.refresh, datasets });
}
