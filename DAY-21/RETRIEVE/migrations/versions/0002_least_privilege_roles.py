"""Group roles with the least each service needs. Login users join these roles (deploy/init-roles.sh).

  tant_api_role     reads the catalog, writes only the query audit log
  tant_ingest_role  writes the catalog (files, tables, columns, chunks, quarantine, runs); cannot touch the audit log

Revision ID: 0002
Revises: 0001
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tant_api_role') THEN
                CREATE ROLE tant_api_role NOLOGIN;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tant_ingest_role') THEN
                CREATE ROLE tant_ingest_role NOLOGIN;
            END IF;
        END $$;

        GRANT USAGE ON SCHEMA public TO tant_api_role, tant_ingest_role;

        GRANT SELECT ON source_file, extracted_table, table_column, quarantine, text_chunk, ingest_run
            TO tant_api_role;
        GRANT SELECT, INSERT ON query_audit TO tant_api_role;

        GRANT SELECT, INSERT, UPDATE ON source_file, extracted_table, table_column, quarantine, text_chunk, ingest_run
            TO tant_ingest_role;
        GRANT DELETE ON table_column, text_chunk TO tant_ingest_role;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        REVOKE ALL ON source_file, extracted_table, table_column, quarantine, text_chunk, ingest_run, query_audit
            FROM tant_api_role, tant_ingest_role;
        REVOKE USAGE ON SCHEMA public FROM tant_api_role, tant_ingest_role;
        """
    )
