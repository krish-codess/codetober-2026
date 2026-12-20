"""Let the transformer read the migration version, so `mim health` can verify the schema is at
head without holding the owner credential."""

from alembic import op

revision = "0003"
down_revision = "0002"


def upgrade() -> None:
    op.execute("grant select on public.alembic_version to mim_transformer")


def downgrade() -> None:
    op.execute("revoke select on public.alembic_version from mim_transformer")
