"""Durable incoming transcript and saved reply recovery.

Revision ID: 0009
Revises: 0008
"""
import sqlalchemy as sa
from alembic import op

revision = '0009'
down_revision = '0008'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('incoming_turns',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('chat_id', sa.BigInteger(), nullable=False),
        sa.Column('message_id', sa.BigInteger(), nullable=False),
        sa.Column('modality', sa.String(12), nullable=False),
        sa.Column('transcript', sa.Text()),
        sa.Column('input_json', sa.Text(), nullable=False),
        sa.Column('result_json', sa.Text()),
        sa.Column('session_id', sa.Integer(), sa.ForeignKey('sessions.id', ondelete='SET NULL')),
        sa.Column('turn_id', sa.Integer(), sa.ForeignKey('turns.id', ondelete='SET NULL'), unique=True),
        sa.Column('state', sa.String(20), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint('chat_id', 'message_id', name='uq_incoming_message'))
    op.create_index('ix_incoming_turns_user_id', 'incoming_turns', ['user_id'])


def downgrade():
    op.drop_table('incoming_turns')
