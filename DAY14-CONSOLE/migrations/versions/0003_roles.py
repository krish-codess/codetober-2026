"""Least-privilege group roles. Login users are created by ops (deploy/init-roles.sh) as members of these.

* loader    writes the warehouse (raw files, observations, quarantine) and imports source annotations.
* reader    reads the warehouse observations and nothing else: what `WHYMOVED_WAREHOUSE_URL` should log in as, and on
            a real deployment the only grant the console needs on someone else's warehouse.
* engine    defines metrics, computes points, detects and attributes changes, writes narratives and briefings.
            It cannot write the warehouse.
* api       reads the console's tables and writes exactly one: annotations. It cannot read the raw warehouse.

Revision ID: 0003
Revises: 0002
"""

from alembic import op

revision = "0003"
down_revision = "0002"

ROLES = ("whymoved_loader_role", "whymoved_reader_role", "whymoved_engine_role", "whymoved_api_role")


def upgrade() -> None:
    creates = "\n".join(
        f"IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{r}') THEN CREATE ROLE {r} NOLOGIN; END IF;"
        for r in ROLES
    )
    op.execute(
        f"""
        DO $$ BEGIN {creates} END $$;

        GRANT USAGE ON SCHEMA warehouse TO whymoved_loader_role, whymoved_reader_role;
        GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA warehouse TO whymoved_loader_role;
        GRANT USAGE ON ALL SEQUENCES IN SCHEMA warehouse TO whymoved_loader_role;
        GRANT SELECT ON warehouse.observation TO whymoved_reader_role;
        GRANT SELECT ON metric TO whymoved_loader_role;
        GRANT SELECT, INSERT, UPDATE ON annotation TO whymoved_loader_role;

        GRANT SELECT ON ALL TABLES IN SCHEMA public TO whymoved_engine_role;
        GRANT INSERT, UPDATE ON metric TO whymoved_engine_role;
        GRANT INSERT, UPDATE, DELETE ON metric_point, segment_point, change, contribution TO whymoved_engine_role;
        GRANT INSERT, UPDATE ON briefing TO whymoved_engine_role;

        GRANT SELECT ON ALL TABLES IN SCHEMA public TO whymoved_api_role;
        GRANT INSERT, UPDATE ON annotation TO whymoved_api_role;

        GRANT INSERT, UPDATE ON job_run TO whymoved_loader_role, whymoved_engine_role;
        GRANT USAGE ON SEQUENCE job_run_id_seq TO whymoved_loader_role, whymoved_engine_role;
        GRANT SELECT ON job_run TO whymoved_loader_role, whymoved_engine_role;
        """
    )


def downgrade() -> None:
    # The roles are cluster-wide and may serve another database; only this database's grants are removed.
    roles = ", ".join(ROLES)
    op.execute(
        f"""
        REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {roles};
        REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {roles};
        REVOKE ALL ON ALL TABLES IN SCHEMA warehouse FROM {roles};
        REVOKE ALL ON ALL SEQUENCES IN SCHEMA warehouse FROM {roles};
        REVOKE ALL ON SCHEMA warehouse FROM {roles};
        """
    )
