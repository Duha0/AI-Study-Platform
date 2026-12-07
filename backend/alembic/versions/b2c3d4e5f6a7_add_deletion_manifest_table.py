"""add_deletion_manifest_table

Revision ID: b2c3d4e5f6a7
Revises: a1b2c3d4e5f6
Create Date: 2026-12-07 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'b2c3d4e5f6a7'
down_revision = 'a1b2c3d4e5f6'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'deletion_manifest',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('deleted_email', sa.String(255), nullable=True, index=True),
        sa.Column('stored_name', sa.String(512), nullable=False),
        sa.Column('status', sa.String(32), nullable=False, server_default='pending'),
        sa.Column('attempts', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('last_error', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('user_id', 'stored_name', name='uq_deletion_manifest_user_file'),
    )
    op.create_index('ix_deletion_manifest_user_id', 'deletion_manifest', ['user_id'])
    op.create_index('ix_deletion_manifest_deleted_email', 'deletion_manifest', ['deleted_email'])
    op.create_index('ix_deletion_manifest_status', 'deletion_manifest', ['status'])


def downgrade() -> None:
    op.drop_index('ix_deletion_manifest_status', table_name='deletion_manifest')
    op.drop_index('ix_deletion_manifest_deleted_email', table_name='deletion_manifest')
    op.drop_index('ix_deletion_manifest_user_id', table_name='deletion_manifest')
    op.drop_table('deletion_manifest')
