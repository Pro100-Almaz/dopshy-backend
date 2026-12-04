"""access person: link to bot students + subscription block; access event deny reason

Revision ID: b7d2e4f6a813
Revises: e5c3a9b71d24
Create Date: 2026-12-04 10:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'b7d2e4f6a813'
down_revision = 'e5c3a9b71d24'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('access_person', sa.Column('ref_phone', sa.String(length=20), nullable=True))
    op.add_column('access_person', sa.Column('ref_name_key', sa.String(length=128), nullable=True))
    op.add_column(
        'access_person',
        sa.Column('subscription_blocked', sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.create_unique_constraint('uq_access_person_ref', 'access_person', ['ref_phone', 'ref_name_key'])
    op.add_column('access_event', sa.Column('deny_reason', sa.String(length=32), nullable=True))


def downgrade() -> None:
    op.drop_column('access_event', 'deny_reason')
    op.drop_constraint('uq_access_person_ref', 'access_person', type_='unique')
    op.drop_column('access_person', 'subscription_blocked')
    op.drop_column('access_person', 'ref_name_key')
    op.drop_column('access_person', 'ref_phone')
