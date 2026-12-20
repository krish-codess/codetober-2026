// DuckDB for the pipeline: the same WASM build the browser runs, in Node's blocking mode, so a
// result computed here is computed by the engine the learner's browser will use.
import { createRequire } from 'node:module';
import { dirname, join } from 'node:path';

const require = createRequire(import.meta.url);
const dist = dirname(require.resolve('@duckdb/duckdb-wasm/dist/duckdb-node-blocking.cjs'));
const duckdb = require('@duckdb/duckdb-wasm/dist/duckdb-node-blocking.cjs') as typeof import('@duckdb/duckdb-wasm/blocking');

export type Conn = ReturnType<Awaited<ReturnType<typeof open>>['connect']>;

export async function open() {
  const db = await duckdb.createDuckDB(
    {
      mvp: { mainModule: join(dist, 'duckdb-mvp.wasm'), mainWorker: join(dist, 'duckdb-node-mvp.worker.cjs') },
      eh: { mainModule: join(dist, 'duckdb-eh.wasm'), mainWorker: join(dist, 'duckdb-node-eh.worker.cjs') },
    },
    new duckdb.VoidLogger(),
    duckdb.NODE_RUNTIME,
  );
  await db.instantiate();
  return db;
}

/** Forward slashes and single quotes escaped, for paths spliced into DuckDB SQL. */
export function sqlPath(p: string): string {
  return `'${p.replaceAll('\\', '/').replaceAll("'", "''")}'`;
}

export function rows(c: Conn, sql: string): Record<string, unknown>[] {
  return c.query(sql).toArray().map((r: { toJSON(): Record<string, unknown> }) => {
    const o = r.toJSON();
    for (const k of Object.keys(o)) if (typeof o[k] === 'bigint') o[k] = Number(o[k]);
    return o;
  });
}
