"""Group roles with the least each service needs. Login users join these roles (deploy/init-roles.sh).

  reco_api_role       serving pods: read the catalog, history, registry and index tables; record interactions and
                      new users; create and edit items (which marks them for the next index refresh). No deletes.
  reco_pipeline_role  batch jobs (load, build-index, refresh, train registration): write catalog, registry,
                      index builds and deltas, ingest runs. No deletes, no DDL.

Revision ID: 0002
Revises: 0001
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

TABLES = "items, users, interactions, model_versions, index_builds, index_deltas, ingest_runs"


def upgrade() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'reco_api_role') THEN
                CREATE ROLE reco_api_role NOLOGIN;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'reco_pipeline_role') THEN
                CREATE ROLE reco_pipeline_role NOLOGIN;
            END IF;
        END $$;

        GRANT USAGE ON SCHEMA public TO reco_api_role, reco_pipeline_role;

        GRANT SELECT ON {TABLES} TO reco_api_role;
        GRANT INSERT ON users, interactions TO reco_api_role;
        GRANT INSERT, UPDATE ON items TO reco_api_role;
        GRANT USAGE ON SEQUENCE item_id_seq, user_id_seq TO reco_api_role;

        GRANT SELECT ON {TABLES} TO reco_pipeline_role;
        GRANT INSERT ON items, users, interactions, model_versions, index_builds, index_deltas, ingest_runs
            TO reco_pipeline_role;
        GRANT UPDATE ON items, model_versions, index_builds TO reco_pipeline_role;
        GRANT USAGE, SELECT, UPDATE ON SEQUENCE item_id_seq, user_id_seq TO reco_pipeline_role;
        """
    )


def downgrade() -> None:
    op.execute(
        f"""
        REVOKE ALL ON {TABLES} FROM reco_api_role, reco_pipeline_role;
        REVOKE ALL ON SEQUENCE item_id_seq, user_id_seq FROM reco_api_role, reco_pipeline_role;
        REVOKE USAGE ON SCHEMA public FROM reco_api_role, reco_pipeline_role;
        """
    )
