"""Create devices table (TASK-8.10)

Revision ID: 007_create_devices
Revises: 006_add_indexes
Create Date: 2026-11-30 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic
revision = '007_create_devices'
down_revision = '006_add_indexes'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'devices',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('apns_token', sa.Text(), nullable=False),
        sa.Column('platform', sa.Text(), nullable=False, server_default='ios'),
        sa.Column('created_at', sa.TIMESTAMP(), nullable=False),
        sa.Column('updated_at', sa.TIMESTAMP(), nullable=False),
        sa.UniqueConstraint('user_id', 'platform', name='uq_devices_user_platform'),
    )
    op.create_index('ix_devices_user_id', 'devices', ['user_id'])


def downgrade() -> None:
    op.drop_index('ix_devices_user_id', table_name='devices')
    op.drop_table('devices')
