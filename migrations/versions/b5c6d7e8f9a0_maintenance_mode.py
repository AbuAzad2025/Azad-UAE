"""Add the platform maintenance switch.

``system_settings.maintenance_mode`` drives the owner-panel switch that puts
every tenant surface into maintenance (503) while the owner console, login and
payment webhooks stay reachable. Nullable with a false server default so the
existing settings row keeps working without a data migration.

Revision ID: b5c6d7e8f9a0
Revises: a4b5c6d7e8f9
"""

import sqlalchemy as sa
from alembic import op

revision = "b5c6d7e8f9a0"
down_revision = "a4b5c6d7e8f9"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("system_settings") as batch:
        batch.add_column(sa.Column("maintenance_mode", sa.Boolean(), nullable=True, server_default=sa.false()))


def downgrade():
    with op.batch_alter_table("system_settings") as batch:
        batch.drop_column("maintenance_mode")
