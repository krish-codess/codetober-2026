REVOKE ALL ON ALL TABLES IN SCHEMA public FROM fc_ingest, fc_refit, fc_api;
REVOKE ALL ON SCHEMA public FROM fc_ingest, fc_refit, fc_api;
DROP ROLE IF EXISTS fc_ingest;
DROP ROLE IF EXISTS fc_refit;
DROP ROLE IF EXISTS fc_api;
