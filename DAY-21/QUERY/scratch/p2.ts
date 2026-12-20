import { open, rows, sqlPath } from '../pipeline/duck.ts';
import { DatabaseSync } from 'node:sqlite';
const R = process.env.LOCALAPPDATA + '/sql-dungeon/raw/';
const db = await open(); const c = db.connect();
const q = (s: string) => { try { console.table(rows(c, s)); } catch (e) { console.log('ERR', (e as Error).message.slice(0, 300)); } };
q(`select * from read_csv(${sqlPath(R + 'taxi_zone_lookup.csv')}) where LocationID > 262 or Borough is null or Zone is null or service_zone is null`);
q(`select count(*), count(distinct LocationID), count(distinct Zone) from read_csv(${sqlPath(R + 'taxi_zone_lookup.csv')})`);
q(`select Zone, count(*) from read_csv(${sqlPath(R + 'taxi_zone_lookup.csv')}) group by 1 having count(*)>1`);
const s = new DatabaseSync(R + 'Chinook_Sqlite.sqlite', { readOnly: true });
for (const t of s.prepare("select name from sqlite_master where type='table'").all() as { name: string }[]) {
  const n = s.prepare(`select count(*) n from "${t.name}"`).get() as { n: number };
  const cols = s.prepare(`pragma table_info("${t.name}")`).all() as { name: string; type: string; notnull: number }[];
  const nulls = cols.map(col => `${col.name}:${col.type}${col.notnull ? '!' : ''}=${(s.prepare(`select count(*) n from "${t.name}" where "${col.name}" is null`).get() as { n: number }).n}`);
  console.log(t.name, n.n, nulls.join(' '));
}
console.log(s.prepare('select EmployeeId, LastName, Title, ReportsTo from Employee').all());
console.log(s.prepare('select min(InvoiceDate) a, max(InvoiceDate) b, typeof(InvoiceDate) t, typeof(Total) tt from Invoice').all());
console.log(s.prepare('select typeof(UnitPrice) t, min(UnitPrice), max(UnitPrice), count(distinct UnitPrice) from InvoiceLine').all());
console.log(s.prepare('select count(*) from (select Name, AlbumId from Track group by 1,2 having count(*)>1)').all());
console.log(s.prepare('select count(*) n from Customer where SupportRepId is null').all());
console.log(s.prepare("select Country, count(*) from Customer group by 1 order by 2 desc limit 5").all());
console.log(s.prepare("select count(*) from Track where Composer is null").all(), s.prepare("select count(*) from Album a where not exists (select 1 from Track t where t.AlbumId=a.AlbumId)").all(), s.prepare("select count(*) from Artist a where not exists (select 1 from Album t where t.ArtistId=a.ArtistId)").all(), s.prepare("select count(*) from Track t where not exists (select 1 from InvoiceLine i where i.TrackId=t.TrackId)").all());
