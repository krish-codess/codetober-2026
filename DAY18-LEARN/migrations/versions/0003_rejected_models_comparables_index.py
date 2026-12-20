"""A trained model that fails the promotion gate is kept, as 'rejected', rather than failed or served.
The comparables index leads with what the lookup filters on (model) and drops the posting day it never uses.

Revision ID: 0003
Revises: 0002
"""

from alembic import op

revision = "0003"
down_revision = "0002"


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE model_version DROP CONSTRAINT model_version_status_check;
        ALTER TABLE model_version ADD CONSTRAINT model_version_status_check
            CHECK (status IN ('running', 'complete', 'failed', 'retired', 'rejected'));
        ALTER TABLE model_version ADD CONSTRAINT model_version_rejected_has_reason
            CHECK (status <> 'rejected' OR (error IS NOT NULL AND artifact_sha256 IS NOT NULL));
        DROP INDEX listing_features_comparables;
        CREATE INDEX listing_features_comparables ON listing_features (source_id, model_base);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP INDEX listing_features_comparables;
        CREATE INDEX listing_features_comparables ON listing_features (source_id, model_base, posted_day);
        UPDATE model_version SET status = 'failed' WHERE status = 'rejected';
        ALTER TABLE model_version DROP CONSTRAINT model_version_rejected_has_reason;
        ALTER TABLE model_version DROP CONSTRAINT model_version_status_check;
        ALTER TABLE model_version ADD CONSTRAINT model_version_status_check
            CHECK (status IN ('running', 'complete', 'failed', 'retired'));
        """
    )
