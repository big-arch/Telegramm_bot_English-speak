"""Stable daily practice and text-free learning events.

Revision ID: 0008
Revises: 0007
"""
import sqlalchemy as sa
from alembic import op

revision = '0008'
down_revision = '0007'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("sessions", sa.Column("finish_reason", sa.String(12)))
    op.create_table('daily_plans',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('local_day', sa.String(10), nullable=False),
        sa.Column('timezone_name', sa.String(64), nullable=False),
        sa.Column('conversation_prompt', sa.Text(), nullable=False),
        sa.Column('skill_category', sa.String(24)),
        sa.Column('skill_prompt', sa.Text(), nullable=False),
        sa.Column('active_task', sa.String(16)),
        sa.Column('card_ids_json', sa.Text(), nullable=False),
        sa.Column('session_id', sa.Integer(), sa.ForeignKey('sessions.id', ondelete='SET NULL')),
        sa.Column('skill_session_id', sa.Integer(), sa.ForeignKey('sessions.id', ondelete='SET NULL')),
        *[sa.Column(name, sa.DateTime(timezone=True)) for name in (
            'conversation_started_at', 'skill_started_at', 'conversation_completed_at',
            'skill_completed_at', 'cards_completed_at')],
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint('user_id', 'local_day', name='uq_daily_user_day'))
    op.create_index('ix_daily_plans_user_id', 'daily_plans', ['user_id'])
    op.create_table('daily_practice',
        sa.Column('turn_id', sa.Integer(), sa.ForeignKey('turns.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('plan_id', sa.Integer(), sa.ForeignKey('daily_plans.id', ondelete='CASCADE'), nullable=False),
        sa.Column('kind', sa.String(16), nullable=False))
    op.create_index('ix_daily_practice_plan_id', 'daily_practice', ['plan_id'])
    op.create_table('learning_events',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('kind', sa.String(32), nullable=False),
        sa.Column('source_key', sa.String(96), nullable=False),
        sa.Column('local_day', sa.String(10), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint('user_id', 'kind', 'source_key', name='uq_learning_event'))
    op.create_index('ix_learning_events_user_id', 'learning_events', ['user_id'])


def downgrade():
    op.drop_table('daily_practice')
    op.drop_table('learning_events')
    op.drop_table('daily_plans')
    op.drop_column('sessions', 'finish_reason')
