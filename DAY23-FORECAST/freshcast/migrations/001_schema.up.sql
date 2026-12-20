-- Core schema. Integrity lives here, not in application code: every invariant the services rely on is a
-- constraint. Index justifications reference docs/evidence/explain.md, where each one is EXPLAIN ANALYZEd.

CREATE TABLE series (
    series_id         text PRIMARY KEY CHECK (series_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$'),
    source            text NOT NULL CHECK (source IN ('synthetic', 'm4', 'stream')),
    first_t           bigint NOT NULL,                       -- step index (epoch seconds / step) of the first observation
    created_at        timestamptz NOT NULL DEFAULT now(),
    -- Characteristics measured on the training window at the last fit. NULL until the first fit.
    seasonal_strength real CHECK (seasonal_strength BETWEEN 0 AND 1),
    noise_ratio       real CHECK (noise_ratio >= 0),          -- std of one-step differences / mean |level|
    level_scale       double precision CHECK (level_scale >= 0),  -- median |value| in the series' own units
    traits_at         timestamptz
);

-- Immutable, content-addressed model artifacts: what was trained, on which data, by which code.
CREATE TABLE model_artifacts (
    artifact_id  char(64) PRIMARY KEY CHECK (artifact_id ~ '^[0-9a-f]{64}$'),
    series_id    text NOT NULL REFERENCES series ON DELETE CASCADE,
    kind         text NOT NULL CHECK (kind IN ('hw', 'snaive')),
    params       jsonb NOT NULL,
    state        jsonb NOT NULL,                              -- state at the end of the training data
    train_from_t bigint NOT NULL,
    train_to_t   bigint NOT NULL CHECK (train_to_t >= train_from_t),
    n_train      integer NOT NULL CHECK (n_train > 0),
    data_sha256  char(64) NOT NULL CHECK (data_sha256 ~ '^[0-9a-f]{64}$'),
    code_version text NOT NULL,
    holdout      jsonb NOT NULL,                              -- candidate-selection scores, {"hw": mase, "snaive": mase}
    created_at   timestamptz NOT NULL DEFAULT now()
);
-- Serves: artifacts of one series, newest first (series detail page).
CREATE INDEX model_artifacts_series ON model_artifacts (series_id, created_at DESC);

CREATE FUNCTION forbid_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END $$;
CREATE TRIGGER model_artifacts_immutable BEFORE UPDATE ON model_artifacts
    FOR EACH ROW EXECUTE FUNCTION forbid_change();

-- The live model of each series: what the API serves and what each observation updates.
CREATE TABLE model_state (
    series_id     text PRIMARY KEY REFERENCES series ON DELETE CASCADE,
    kind          text NOT NULL CHECK (kind IN ('cold', 'hw', 'snaive')),
    status        text NOT NULL CHECK (status IN ('cold_start', 'ok', 'degraded', 'failed')),
    model_version integer NOT NULL DEFAULT 0 CHECK (model_version >= 0),  -- +1 on every promotion
    state_version bigint NOT NULL DEFAULT 0 CHECK (state_version >= 0),   -- +1 on every write; orders cache writes
    artifact_id   char(64) REFERENCES model_artifacts,
    state         jsonb NOT NULL,
    last_t        bigint NOT NULL,                             -- step of the last observation absorbed
    n_since_fit   integer NOT NULL DEFAULT 0 CHECK (n_since_fit >= 0),
    rolling_mase  real CHECK (rolling_mase >= 0),              -- one-step MASE over the last week of observations
    severity      real CHECK (severity >= 0),                  -- rolling_mase / MASE at fit time
    fitted_at     timestamptz,
    updated_at    timestamptz NOT NULL DEFAULT now(),
    CHECK ((kind = 'cold') = (artifact_id IS NULL)),
    CHECK ((kind = 'cold') = (model_version = 0)),
    CHECK (status <> 'cold_start' OR kind = 'cold')
);
-- Serves: the stream watermark, max(last_t), and the "stale" filter (last_t below watermark - k).
CREATE INDEX model_state_last_t ON model_state (last_t);
-- Serves: dashboard list filtered by status, paginated by series_id.
CREATE INDEX model_state_status ON model_state (status, series_id);
-- Serves: dashboard list sorted worst-first, paginated by (rolling_mase, series_id).
CREATE INDEX model_state_worst ON model_state (rolling_mase DESC NULLS LAST, series_id);

CREATE TABLE observations (
    series_id     text NOT NULL REFERENCES series ON DELETE CASCADE,
    t             bigint NOT NULL,
    value         double precision NOT NULL
                  CHECK (value <> 'NaN' AND value > '-Infinity' AND value < 'Infinity' AND abs(value) < 1e15),
    pred          double precision,      -- one-step forecast made just before this value was absorbed
    model_version integer,               -- the model that made `pred`
    applied       boolean NOT NULL,      -- false: arrived after a newer observation of the same series (late)
    received_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (series_id, t),          -- serves: dedupe on insert, refit training windows, per-series history
    CHECK (pred IS NULL OR applied),
    CHECK ((pred IS NULL) = (model_version IS NULL))
);
-- Serves: fleet accuracy by hour over a time range. Rows arrive roughly in t order, which is what BRIN needs.
CREATE INDEX observations_t ON observations USING brin (t) WITH (pages_per_range = 32);

-- Every Kafka message exactly as received, and what became of it. Insert-only for the ingest role.
CREATE TABLE raw_messages (
    topic       text NOT NULL,
    part        integer NOT NULL CHECK (part >= 0),
    "offset"    bigint NOT NULL CHECK ("offset" >= 0),
    received_at timestamptz NOT NULL DEFAULT now(),
    payload     bytea NOT NULL,
    outcome     text NOT NULL CHECK (outcome IN ('applied', 'late', 'duplicate', 'conflict', 'created', 'quarantined')),
    reason      text,
    series_id   text,
    t           bigint,
    PRIMARY KEY (topic, part, "offset"),  -- redelivery of the same message is a no-op
    CHECK ((outcome = 'quarantined') = (reason IS NOT NULL))
);
-- Serves: the quarantine list, newest first, without scanning the applied majority.
CREATE INDEX raw_messages_quarantined ON raw_messages (received_at DESC) WHERE outcome = 'quarantined';

-- One pending refit per series, claimed with a lease so a crashed worker's claims expire.
CREATE TABLE refit_queue (
    series_id   text PRIMARY KEY REFERENCES series ON DELETE CASCADE,
    reason      text NOT NULL CHECK (reason IN ('cusum', 'accuracy', 'cold_start', 'gap', 'failed', 'manual')),
    priority    real NOT NULL CHECK (priority > 0),           -- degradation severity; higher runs first
    severity    real,
    mase_before real,
    enqueued_at timestamptz NOT NULL DEFAULT now(),
    enqueued_t  bigint NOT NULL,
    claimed_by  text,
    lease_until timestamptz,
    attempts    integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    CHECK ((claimed_by IS NULL) = (lease_until IS NULL))
);
-- Serves: claim the most severe unclaimed (or lease-expired) items first.
CREATE INDEX refit_queue_next ON refit_queue (priority DESC, enqueued_at);

-- Every refit decision, kept forever: the refit history and the before/after analysis come from here.
CREATE TABLE refits (
    refit_id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    series_id          text NOT NULL REFERENCES series ON DELETE CASCADE,
    reason             text NOT NULL,
    severity           real,
    enqueued_at        timestamptz NOT NULL,
    started_at         timestamptz NOT NULL,
    finished_at        timestamptz NOT NULL CHECK (finished_at >= started_at),
    decided_t          bigint NOT NULL,                      -- stream step at decision time
    outcome            text NOT NULL CHECK (outcome IN ('promoted', 'rejected', 'failed')),
    why                text NOT NULL,
    incumbent_version  integer NOT NULL,
    incumbent_kind     text NOT NULL,
    candidate_kind     text,
    candidate_artifact char(64) REFERENCES model_artifacts,
    promoted_version   integer,
    incumbent_mase     real,             -- one-step MASE on the validation steps, as actually served
    candidate_mase     real,             -- same steps, candidate trained only on data before them
    mase_before        real,             -- rolling MASE when the refit was requested
    mase_after         real,             -- rolling MASE once the promoted model has served a full week
    after_n            integer,
    error              text,
    CHECK ((outcome = 'promoted') = (promoted_version IS NOT NULL)),
    CHECK ((outcome = 'failed') = (error IS NOT NULL)),
    CHECK (outcome = 'failed' OR candidate_artifact IS NOT NULL)
);
-- Serves: refit history of one series, newest first, and the cursor-paginated global history (by refit_id).
CREATE INDEX refits_series ON refits (series_id, refit_id DESC);
-- Serves: the ingest worker's lookup of promotions still waiting for their "after" measurement.
CREATE INDEX refits_awaiting_after ON refits (series_id) WHERE outcome = 'promoted' AND mase_after IS NULL;

-- Ground truth for synthetic series: the regime changes the generator injected.
CREATE TABLE regime_events (
    series_id text NOT NULL REFERENCES series ON DELETE CASCADE,
    t         bigint NOT NULL,
    kind      text NOT NULL CHECK (kind IN ('level_shift', 'amplitude', 'phase', 'noise')),
    magnitude real NOT NULL,
    PRIMARY KEY (series_id, t, kind)
);
