// Stage 2: raw snapshots -> typed, validated tables. Rows that break a rule go to a quarantine table
// with the rule they broke and the original record, never silently dropped. Defects a learner should
// see (NULL passenger counts, refund rows with negative fares, comma-packed genres) are kept on purpose.
import { DatabaseSync } from 'node:sqlite';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { type Conn, rows, sqlPath } from './duck.ts';
import { log } from './log.ts';

/** Every table a bundle publishes, in load order. */
export const BUNDLE_TABLES: Record<string, string[]> = {
  chinook: ['artists', 'albums', 'genres', 'media_types', 'tracks', 'playlists', 'playlist_tracks', 'employees', 'customers', 'invoices', 'invoice_lines'],
  taxi: ['zones', 'payment_types', 'trips'],
  imdb: ['titles', 'ratings', 'episodes'],
};

/** Taxi trips outside this pickup window belong to another month's bundle. */
export const TAXI_WINDOW = { from: '2024-01-01', to: '2024-03-01' };
/** Titles with at least this many votes make up the IMDb bundle; series above the second bar bring their episodes. */
export const IMDB_MIN_VOTES = 25_000;
export const IMDB_EPISODE_SERIES_MIN_VOTES = 150_000;

function quarantine(c: Conn, dataset: string, table: string, reason: string, fromSql: string) {
  c.query(`INSERT INTO quarantine SELECT '${dataset}', '${table}', '${reason}', to_json(q)::VARCHAR FROM (${fromSql}) q`);
}

export function createQuarantine(c: Conn) {
  c.query('CREATE OR REPLACE TABLE quarantine (dataset VARCHAR NOT NULL, source_table VARCHAR NOT NULL, reason VARCHAR NOT NULL, record VARCHAR NOT NULL)');
}

// ---------------------------------------------------------------------------------------------- chinook

const CHINOOK: Record<string, { from: string; cols: [string, string, string][]; pk: string }> = {
  artists: { from: 'Artist', pk: 'artist_id', cols: [['ArtistId', 'artist_id', 'INTEGER NOT NULL'], ['Name', 'name', 'VARCHAR']] },
  albums: { from: 'Album', pk: 'album_id', cols: [['AlbumId', 'album_id', 'INTEGER NOT NULL'], ['Title', 'title', 'VARCHAR NOT NULL'], ['ArtistId', 'artist_id', 'INTEGER NOT NULL REFERENCES artists']] },
  genres: { from: 'Genre', pk: 'genre_id', cols: [['GenreId', 'genre_id', 'INTEGER NOT NULL'], ['Name', 'name', 'VARCHAR']] },
  media_types: { from: 'MediaType', pk: 'media_type_id', cols: [['MediaTypeId', 'media_type_id', 'INTEGER NOT NULL'], ['Name', 'name', 'VARCHAR']] },
  tracks: {
    from: 'Track', pk: 'track_id',
    cols: [['TrackId', 'track_id', 'INTEGER NOT NULL'], ['Name', 'name', 'VARCHAR NOT NULL'], ['AlbumId', 'album_id', 'INTEGER REFERENCES albums'], ['MediaTypeId', 'media_type_id', 'INTEGER NOT NULL REFERENCES media_types'], ['GenreId', 'genre_id', 'INTEGER REFERENCES genres'], ['Composer', 'composer', 'VARCHAR'], ['Milliseconds', 'milliseconds', 'INTEGER NOT NULL'], ['Bytes', 'bytes', 'INTEGER'], ['UnitPrice', 'unit_price', 'DECIMAL(10,2) NOT NULL']],
  },
  playlists: { from: 'Playlist', pk: 'playlist_id', cols: [['PlaylistId', 'playlist_id', 'INTEGER NOT NULL'], ['Name', 'name', 'VARCHAR']] },
  playlist_tracks: { from: 'PlaylistTrack', pk: 'playlist_id, track_id', cols: [['PlaylistId', 'playlist_id', 'INTEGER NOT NULL REFERENCES playlists'], ['TrackId', 'track_id', 'INTEGER NOT NULL REFERENCES tracks']] },
  employees: {
    from: 'Employee', pk: 'employee_id',
    cols: [['EmployeeId', 'employee_id', 'INTEGER NOT NULL'], ['LastName', 'last_name', 'VARCHAR NOT NULL'], ['FirstName', 'first_name', 'VARCHAR NOT NULL'], ['Title', 'title', 'VARCHAR'], ['ReportsTo', 'reports_to', 'INTEGER'], ['BirthDate', 'birth_date', 'DATE'], ['HireDate', 'hire_date', 'DATE'], ['City', 'city', 'VARCHAR'], ['Country', 'country', 'VARCHAR'], ['Email', 'email', 'VARCHAR']],
  },
  customers: {
    from: 'Customer', pk: 'customer_id',
    cols: [['CustomerId', 'customer_id', 'INTEGER NOT NULL'], ['FirstName', 'first_name', 'VARCHAR NOT NULL'], ['LastName', 'last_name', 'VARCHAR NOT NULL'], ['Company', 'company', 'VARCHAR'], ['City', 'city', 'VARCHAR'], ['State', 'state', 'VARCHAR'], ['Country', 'country', 'VARCHAR NOT NULL'], ['PostalCode', 'postal_code', 'VARCHAR'], ['Email', 'email', 'VARCHAR NOT NULL'], ['SupportRepId', 'support_rep_id', 'INTEGER REFERENCES employees']],
  },
  invoices: {
    from: 'Invoice', pk: 'invoice_id',
    cols: [['InvoiceId', 'invoice_id', 'INTEGER NOT NULL'], ['CustomerId', 'customer_id', 'INTEGER NOT NULL REFERENCES customers'], ['InvoiceDate', 'invoice_date', 'DATE NOT NULL'], ['BillingCity', 'billing_city', 'VARCHAR'], ['BillingState', 'billing_state', 'VARCHAR'], ['BillingCountry', 'billing_country', 'VARCHAR'], ['Total', 'total', 'DECIMAL(10,2) NOT NULL']],
  },
  invoice_lines: {
    from: 'InvoiceLine', pk: 'invoice_line_id',
    cols: [['InvoiceLineId', 'invoice_line_id', 'INTEGER NOT NULL'], ['InvoiceId', 'invoice_id', 'INTEGER NOT NULL REFERENCES invoices'], ['TrackId', 'track_id', 'INTEGER NOT NULL REFERENCES tracks'], ['UnitPrice', 'unit_price', 'DECIMAL(10,2) NOT NULL'], ['Quantity', 'quantity', 'INTEGER NOT NULL CHECK (quantity > 0)']],
  },
};

export function stageChinook(c: Conn, sqlitePath: string) {
  const src = new DatabaseSync(sqlitePath, { readOnly: true });
  const tmp = mkdtempSync(join(tmpdir(), 'dungeon-chinook-'));
  try {
    for (const name of BUNDLE_TABLES.chinook) {
      const t = CHINOOK[name];
      const file = join(tmp, `${name}.json`);
      writeFileSync(file, JSON.stringify(src.prepare(`SELECT ${t.cols.map(([s]) => `"${s}"`).join(', ')} FROM "${t.from}"`).all()));
      const raw = `read_json(${sqlPath(file)}, format='array', columns={${t.cols.map(([s]) => `'${s}': 'VARCHAR'`).join(', ')}})`;
      c.query(`CREATE TABLE ${name} (${t.cols.map(([, d, ty]) => `${d} ${ty}`).join(', ')}, PRIMARY KEY (${t.pk}))`);
      // SQLite is dynamically typed: a value that does not cast to the declared type is quarantined.
      const casts = t.cols.map(([s, d, ty]) => `TRY_CAST(nullif(trim("${s}"), '') AS ${ty.split(' ')[0]}) AS ${d}`).join(', ');
      const bad = t.cols.map(([s, , ty]) => `("${s}" IS NOT NULL AND TRY_CAST("${s}" AS ${ty.split(' ')[0]}) IS NULL)`).join(' OR ');
      quarantine(c, 'chinook', name, 'type_mismatch', `SELECT * FROM ${raw} WHERE ${bad}`);
      c.query(`INSERT INTO ${name} SELECT ${casts} FROM ${raw} WHERE NOT (${bad})`);
    }
  } finally {
    src.close();
    rmSync(tmp, { recursive: true, force: true });
  }
}

// ------------------------------------------------------------------------------------------------- taxi

export function stageTaxi(c: Conn, trips: string[], zonesCsv: string) {
  c.query(`CREATE TABLE zones (zone_id INTEGER PRIMARY KEY, borough VARCHAR, zone VARCHAR, service_zone VARCHAR)`);
  // 264/265 use 'Unknown'/'N/A' as values; they mean "not known", so they become NULL.
  c.query(`INSERT INTO zones SELECT LocationID, nullif(nullif(Borough, 'Unknown'), 'N/A'), nullif(Zone, 'N/A'), nullif(service_zone, 'N/A')
           FROM read_csv(${sqlPath(zonesCsv)}, header=true, columns={'LocationID': 'INTEGER', 'Borough': 'VARCHAR', 'Zone': 'VARCHAR', 'service_zone': 'VARCHAR'})`);
  // From the TLC data dictionary for LPEP trip records.
  c.query(`CREATE TABLE payment_types (payment_type INTEGER PRIMARY KEY, description VARCHAR NOT NULL)`);
  c.query(`INSERT INTO payment_types VALUES (0, 'Flex fare'), (1, 'Credit card'), (2, 'Cash'), (3, 'No charge'), (4, 'Dispute'), (5, 'Unknown'), (6, 'Voided trip')`);

  const union = trips.map((f, i) => `SELECT *, ${i} AS source_file FROM read_parquet(${sqlPath(f)})`).join(' UNION ALL BY NAME ');
  c.query(`CREATE TEMP TABLE raw_trips AS SELECT * FROM (${union})`);
  const w = `TIMESTAMP '${TAXI_WINDOW.from}' <= lpep_pickup_datetime AND lpep_pickup_datetime < TIMESTAMP '${TAXI_WINDOW.to}'`;
  const rules: [string, string][] = [
    ['missing_timestamp', 'lpep_pickup_datetime IS NULL OR lpep_dropoff_datetime IS NULL'],
    ['outside_window', `NOT (${w})`],
    ['negative_duration', 'lpep_dropoff_datetime < lpep_pickup_datetime'],
    ['implausible_duration', `lpep_dropoff_datetime - lpep_pickup_datetime > INTERVAL 24 HOUR`],
    ['implausible_distance', 'trip_distance < 0 OR trip_distance > 500'],
    ['unknown_zone', 'PULocationID NOT IN (SELECT zone_id FROM zones) OR DOLocationID NOT IN (SELECT zone_id FROM zones)'],
  ];
  // The first rule a row breaks is the one it is quarantined under.
  const reason = `CASE ${rules.map(([r, cond]) => `WHEN coalesce(${cond}, false) THEN '${r}'`).join(' ')} END`;
  c.query(`CREATE TEMP TABLE checked AS SELECT *, ${reason} AS reason,
             row_number() OVER (PARTITION BY VendorID, lpep_pickup_datetime, lpep_dropoff_datetime, PULocationID, DOLocationID, fare_amount, total_amount
                                ORDER BY source_file) AS copy_no FROM raw_trips`);
  quarantine(c, 'taxi', 'trips', 'rule', `SELECT * EXCLUDE (copy_no) FROM checked WHERE reason IS NOT NULL`);
  // A trip republished in a later month's file is a late arrival: the first copy wins, later copies are duplicates.
  quarantine(c, 'taxi', 'trips', 'duplicate', `SELECT * EXCLUDE (copy_no, reason) FROM checked WHERE reason IS NULL AND copy_no > 1`);
  c.query(`UPDATE quarantine SET reason = json_extract_string(record, '$.reason') WHERE dataset = 'taxi' AND reason = 'rule'`);
  c.query(`CREATE TABLE trips (
      trip_id INTEGER PRIMARY KEY, vendor_id INTEGER, pickup_at TIMESTAMP NOT NULL, dropoff_at TIMESTAMP NOT NULL,
      pu_zone_id INTEGER NOT NULL REFERENCES zones, do_zone_id INTEGER NOT NULL REFERENCES zones,
      passenger_count INTEGER, trip_distance DOUBLE NOT NULL, rate_code_id INTEGER, payment_type INTEGER REFERENCES payment_types,
      trip_type INTEGER, fare_amount DECIMAL(9,2), tip_amount DECIMAL(9,2), tolls_amount DECIMAL(9,2), congestion_surcharge DECIMAL(9,2),
      total_amount DECIMAL(9,2), late_arrival BOOLEAN NOT NULL)`);
  c.query(`INSERT INTO trips SELECT
      row_number() OVER (ORDER BY lpep_pickup_datetime, lpep_dropoff_datetime, VendorID, PULocationID, DOLocationID, total_amount, fare_amount, source_file),
      VendorID, lpep_pickup_datetime, lpep_dropoff_datetime, PULocationID, DOLocationID, passenger_count, trip_distance,
      RatecodeID, payment_type, trip_type, fare_amount, tip_amount, tolls_amount, congestion_surcharge, total_amount,
      -- the file a trip arrived in is later than the month it happened in
      source_file > (date_part('month', lpep_pickup_datetime) - 1)
    FROM checked WHERE reason IS NULL AND copy_no = 1 ORDER BY lpep_pickup_datetime`);
}

// ------------------------------------------------------------------------------------------------- imdb

function tsv(p: string) {
  // IMDb TSVs use \N for null and no quoting; malformed lines are kept in reject tables, not dropped.
  return `read_csv(${sqlPath(p)}, delim='\t', quote='', escape='', header=true, all_varchar=true, nullstr='\\N', store_rejects=true)`;
}

export function stageImdb(c: Conn, basics: string, ratings: string, episodes: string) {
  const t0 = Date.now();
  c.query(`CREATE TEMP TABLE raw_ratings AS SELECT * FROM ${tsv(ratings)}`);
  c.query(`CREATE TEMP TABLE keep_titles AS SELECT tconst FROM raw_ratings WHERE TRY_CAST(numVotes AS INTEGER) >= ${IMDB_MIN_VOTES}`);
  c.query(`CREATE TEMP TABLE raw_episodes AS SELECT * FROM ${tsv(episodes)} WHERE parentTconst IN
             (SELECT tconst FROM raw_ratings WHERE TRY_CAST(numVotes AS INTEGER) >= ${IMDB_EPISODE_SERIES_MIN_VOTES})`);
  c.query(`CREATE TEMP TABLE raw_basics AS SELECT * FROM ${tsv(basics)} WHERE tconst IN (SELECT tconst FROM keep_titles UNION ALL SELECT tconst FROM raw_episodes)`);
  quarantine(c, 'imdb', 'raw', 'unparseable_line', `SELECT file_id, line, error_type, error_message, csv_line FROM reject_errors`);
  log.info('imdb raw subset loaded', { ms: Date.now() - t0, basics: rows(c, 'SELECT count(*) n FROM raw_basics')[0].n });

  const maxYear = new Date().getUTCFullYear() + 10;
  const rules: [string, string][] = [
    ['bad_tconst', `NOT regexp_full_match(tconst, 'tt[0-9]{7,9}')`],
    ['missing_title', 'primaryTitle IS NULL OR titleType IS NULL'],
    ['bad_is_adult', `isAdult NOT IN ('0', '1')`],
    ['bad_year', `(startYear IS NOT NULL AND TRY_CAST(startYear AS INTEGER) NOT BETWEEN 1870 AND ${maxYear})
                  OR (endYear IS NOT NULL AND TRY_CAST(endYear AS INTEGER) NOT BETWEEN 1870 AND ${maxYear})
                  OR (startYear IS NOT NULL AND TRY_CAST(startYear AS INTEGER) IS NULL) OR (endYear IS NOT NULL AND TRY_CAST(endYear AS INTEGER) IS NULL)`],
    ['end_before_start', 'TRY_CAST(endYear AS INTEGER) < TRY_CAST(startYear AS INTEGER)'],
    ['bad_runtime', `runtimeMinutes IS NOT NULL AND coalesce(TRY_CAST(runtimeMinutes AS INTEGER) NOT BETWEEN 1 AND 6000, true)`],
  ];
  const reason = `CASE ${rules.map(([r, cond]) => `WHEN coalesce(${cond}, false) THEN '${r}'`).join(' ')} END`;
  c.query(`CREATE TEMP TABLE checked AS SELECT *, ${reason} AS reason, row_number() OVER (PARTITION BY tconst ORDER BY primaryTitle) AS copy_no FROM raw_basics`);
  quarantine(c, 'imdb', 'titles', 'rule', `SELECT * EXCLUDE (copy_no) FROM checked WHERE reason IS NOT NULL`);
  quarantine(c, 'imdb', 'titles', 'duplicate', `SELECT * EXCLUDE (copy_no, reason) FROM checked WHERE reason IS NULL AND copy_no > 1`);
  c.query(`UPDATE quarantine SET reason = json_extract_string(record, '$.reason') WHERE dataset = 'imdb' AND reason = 'rule'`);

  c.query(`CREATE TABLE titles (tconst VARCHAR PRIMARY KEY, title_type VARCHAR NOT NULL, primary_title VARCHAR NOT NULL, original_title VARCHAR,
             is_adult BOOLEAN NOT NULL, start_year INTEGER, end_year INTEGER, runtime_minutes INTEGER, genres VARCHAR)`);
  c.query(`INSERT INTO titles SELECT tconst, titleType, primaryTitle, originalTitle, isAdult = '1', TRY_CAST(startYear AS INTEGER),
             TRY_CAST(endYear AS INTEGER), TRY_CAST(runtimeMinutes AS INTEGER), genres
           FROM checked WHERE reason IS NULL AND copy_no = 1 ORDER BY tconst`);

  c.query(`CREATE TABLE ratings (tconst VARCHAR PRIMARY KEY REFERENCES titles, average_rating DECIMAL(3,1) NOT NULL CHECK (average_rating BETWEEN 1 AND 10),
             num_votes INTEGER NOT NULL CHECK (num_votes > 0))`);
  const ratingOk = `TRY_CAST(averageRating AS DECIMAL(3,1)) BETWEEN 1 AND 10 AND TRY_CAST(numVotes AS INTEGER) > 0`;
  quarantine(c, 'imdb', 'ratings', 'bad_rating', `SELECT * FROM raw_ratings WHERE tconst IN (SELECT tconst FROM titles) AND NOT coalesce(${ratingOk}, false)`);
  c.query(`INSERT INTO ratings SELECT DISTINCT ON (tconst) tconst, averageRating::DECIMAL(3,1), numVotes::INTEGER FROM raw_ratings
           WHERE tconst IN (SELECT tconst FROM titles) AND coalesce(${ratingOk}, false) ORDER BY tconst`);

  c.query(`CREATE TABLE episodes (tconst VARCHAR PRIMARY KEY REFERENCES titles, parent_tconst VARCHAR NOT NULL REFERENCES titles,
             season_number INTEGER CHECK (season_number >= 0), episode_number INTEGER CHECK (episode_number >= 0))`);
  const epOk = `tconst IN (SELECT tconst FROM titles) AND parentTconst IN (SELECT tconst FROM titles)
                AND (seasonNumber IS NULL OR TRY_CAST(seasonNumber AS INTEGER) >= 0) AND (episodeNumber IS NULL OR TRY_CAST(episodeNumber AS INTEGER) >= 0)`;
  quarantine(c, 'imdb', 'episodes', 'orphan_or_bad_number', `SELECT * FROM raw_episodes WHERE NOT coalesce(${epOk}, false)`);
  c.query(`INSERT INTO episodes SELECT DISTINCT ON (tconst) tconst, parentTconst, TRY_CAST(seasonNumber AS INTEGER), TRY_CAST(episodeNumber AS INTEGER)
           FROM raw_episodes WHERE coalesce(${epOk}, false) ORDER BY tconst`);
}
