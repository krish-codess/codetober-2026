// One JSON object per line on stderr, with a run id that ties together every line of one pipeline run.
import { randomUUID } from 'node:crypto';

const runId = process.env.DUNGEON_RUN_ID ?? randomUUID();

function emit(level: string, msg: string, fields: Record<string, unknown> = {}) {
  process.stderr.write(JSON.stringify({ ts: new Date().toISOString(), level, msg, runId, ...fields }) + '\n');
}

export const log = {
  info: (msg: string, f?: Record<string, unknown>) => emit('info', msg, f),
  warn: (msg: string, f?: Record<string, unknown>) => emit('warn', msg, f),
  error: (msg: string, f?: Record<string, unknown>) => emit('error', msg, f),
};
