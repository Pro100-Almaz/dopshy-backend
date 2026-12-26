"""account permissions (can_manage_subscription_terms)

Revision ID: b7d2e4f6a813
Revises: e5c3a9b71d24
Create Date: 2026-12-26 10:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "b7d2e4f6a813"
down_revision = "e5c3a9b71d24"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "account",
        sa.Column("can_manage_subscription_terms", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("account", "can_manage_subscription_terms")
