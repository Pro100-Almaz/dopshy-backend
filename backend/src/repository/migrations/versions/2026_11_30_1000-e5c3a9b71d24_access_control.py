"""access control (ZKTeco face-ID)

Revision ID: e5c3a9b71d24
Revises: a41f7c2d9e10
Create Date: 2026-11-30 10:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'e5c3a9b71d24'
down_revision = 'a41f7c2d9e10'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('access_device',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('sn', sa.String(length=64), nullable=False),
    sa.Column('name', sa.String(length=128), nullable=False),
    sa.Column('direction', sa.String(length=3), nullable=False),
    sa.Column('protocol', sa.String(length=16), nullable=False),
    sa.Column('firmware', sa.String(length=64), nullable=True),
    sa.Column('registry_code', sa.String(length=32), nullable=True),
    sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('attlog_stamp', sa.String(length=64), nullable=True),
    sa.Column('is_active', sa.Boolean(), server_default=sa.true(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('sn')
    )
    op.create_table('access_person',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('pin', sa.BigInteger(), nullable=False),
    sa.Column('person_type', sa.String(length=16), nullable=False),
    sa.Column('platform_ref_id', sa.BigInteger(), nullable=True),
    sa.Column('name', sa.String(length=128), nullable=False),
    sa.Column('card_no', sa.BigInteger(), nullable=True),
    sa.Column('valid_from', sa.DateTime(timezone=True), nullable=True),
    sa.Column('valid_to', sa.DateTime(timezone=True), nullable=True),
    sa.Column('face_photo_url', sa.Text(), nullable=True),
    sa.Column('consent_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('status', sa.String(length=16), server_default='active', nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('pin'),
    sa.UniqueConstraint('card_no')
    )
    op.create_table('device_person_sync',
    sa.Column('device_id', sa.Integer(), nullable=False),
    sa.Column('person_id', sa.Integer(), nullable=False),
    sa.Column('user_synced', sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.Column('face_synced', sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.Column('last_error', sa.Text(), nullable=True),
    sa.ForeignKeyConstraint(['device_id'], ['access_device.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['person_id'], ['access_person.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('device_id', 'person_id')
    )
    op.create_table('device_command',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('device_id', sa.Integer(), nullable=False),
    sa.Column('person_id', sa.Integer(), nullable=True),
    sa.Column('kind', sa.String(length=32), nullable=False),
    sa.Column('payload', sa.Text(), nullable=False),
    sa.Column('status', sa.String(length=16), server_default='pending', nullable=False),
    sa.Column('return_code', sa.Integer(), nullable=True),
    sa.Column('attempts', sa.Integer(), server_default='0', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('done_at', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['device_id'], ['access_device.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['person_id'], ['access_person.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_device_command_device_status_id', 'device_command', ['device_id', 'status', 'id'], unique=False)
    op.create_table('access_event',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('device_id', sa.Integer(), nullable=False),
    sa.Column('person_id', sa.Integer(), nullable=True),
    sa.Column('pin', sa.BigInteger(), nullable=False),
    sa.Column('event_time', sa.DateTime(timezone=True), nullable=False),
    sa.Column('direction', sa.String(length=3), nullable=False),
    sa.Column('verify_type', sa.Integer(), nullable=True),
    sa.Column('event_code', sa.Integer(), nullable=False),
    sa.Column('granted', sa.Boolean(), nullable=False),
    sa.Column('raw', sa.Text(), nullable=False),
    sa.Column('received_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['device_id'], ['access_device.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['person_id'], ['access_person.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('device_id', 'pin', 'event_time', 'event_code', name='uq_access_event_dedup')
    )
    op.create_index('ix_access_event_event_time', 'access_event', ['event_time'], unique=False)
    op.create_table('access_event_rejected',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('device_id', sa.Integer(), nullable=False),
    sa.Column('table_name', sa.String(length=32), nullable=False),
    sa.Column('raw', sa.Text(), nullable=False),
    sa.Column('error', sa.Text(), nullable=False),
    sa.Column('received_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['device_id'], ['access_device.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_table('access_presence',
    sa.Column('person_id', sa.Integer(), nullable=False),
    sa.Column('state', sa.String(length=3), nullable=False),
    sa.Column('last_event_id', sa.Integer(), nullable=True),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['last_event_id'], ['access_event.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['person_id'], ['access_person.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('person_id')
    )


def downgrade() -> None:
    op.drop_table('access_event_rejected')
    op.drop_table('access_presence')
    op.drop_index('ix_access_event_event_time', table_name='access_event')
    op.drop_table('access_event')
    op.drop_index('ix_device_command_device_status_id', table_name='device_command')
    op.drop_table('device_command')
    op.drop_table('device_person_sync')
    op.drop_table('access_person')
    op.drop_table('access_device')
