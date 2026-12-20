"""Rollback from the API: the API role may change a model's status column, and nothing else on that table.

Revision ID: 0005
Revises: 0004
"""

from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade() -> None:
    op.execute("GRANT UPDATE (status) ON model_version TO carprice_api_role")


def downgrade() -> None:
    op.execute("REVOKE UPDATE (status) ON model_version FROM carprice_api_role")
