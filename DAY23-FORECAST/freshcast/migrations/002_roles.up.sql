-- One login role per service, each with only what that service does. Passwords are set by the migration
-- runner from FC_<ROLE>_PASSWORD; roles without one cannot log in.
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'fc_ingest') THEN CREATE ROLE fc_ingest LOGIN; END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'fc_refit') THEN CREATE ROLE fc_refit LOGIN; END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'fc_api') THEN CREATE ROLE fc_api LOGIN; END IF;
END $$;

-- Ingest: appends observations and raw messages (never updates them), keeps model state current,
-- creates series on first sight, asks for refits, and fills in a promoted model's "after" score.
GRANT SELECT, INSERT ON series, observations, raw_messages TO fc_ingest;
GRANT SELECT, INSERT, UPDATE ON model_state TO fc_ingest;
GRANT SELECT, INSERT, UPDATE ON refit_queue TO fc_ingest;
GRANT SELECT ON refits TO fc_ingest;
GRANT UPDATE (mase_after, after_n) ON refits TO fc_ingest;

-- Refit: reads history, writes artifacts and decisions, promotes, works the queue.
GRANT SELECT ON series, observations, regime_events TO fc_refit;
GRANT UPDATE (seasonal_strength, noise_ratio, level_scale, traits_at) ON series TO fc_refit;
GRANT SELECT, INSERT ON model_artifacts, refits TO fc_refit;
GRANT SELECT, UPDATE ON model_state TO fc_refit;
GRANT SELECT, UPDATE, DELETE ON refit_queue TO fc_refit;

-- API: reads everything it shows; its only write is asking for a manual refit.
GRANT SELECT ON series, model_state, model_artifacts, observations, refits, refit_queue, regime_events TO fc_api;
GRANT SELECT (topic, part, "offset", received_at, payload, reason, series_id, t, outcome) ON raw_messages TO fc_api;
GRANT INSERT, UPDATE ON refit_queue TO fc_api;
GRANT USAGE ON SCHEMA public TO fc_ingest, fc_refit, fc_api;
