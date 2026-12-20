"""The batch role refreshes planner statistics after each bulk load (ANALYZE), which needs MAINTAIN on the tables.
It still cannot alter, drop or own them. MAINTAIN exists from PostgreSQL 17.

Revision ID: 0004
Revises: 0003
"""

from alembic import op

revision = "0004"
down_revision = "0003"


def upgrade() -> None:
    op.execute("GRANT MAINTAIN ON listing, listing_features TO carprice_batch_role")


def downgrade() -> None:
    op.execute("REVOKE MAINTAIN ON listing, listing_features FROM carprice_batch_role")
