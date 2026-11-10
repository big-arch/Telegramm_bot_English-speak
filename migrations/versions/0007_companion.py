"""Grounded companion memory and durable initiative journal.

Revision ID: 0007
Revises: 0006
"""
import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade():
    columns = [
        sa.Column("timezone_confirmed", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("proactive_limit", sa.SmallInteger(), server_default="0", nullable=False),
        sa.Column("proactive_paused_until", sa.DateTime(timezone=True)),
        sa.Column("proactive_unanswered", sa.SmallInteger(), server_default="0", nullable=False),
        sa.Column("last_substantive_at", sa.DateTime(timezone=True)),
        sa.Column("memory_watermark", sa.Integer(), server_default="0", nullable=False),
        sa.Column("memory_cursor", sa.Integer(), server_default="0", nullable=False),
        sa.Column("memory_refreshed_at", sa.DateTime(timezone=True)),
        sa.Column("memory_retry_at", sa.DateTime(timezone=True)),
    ]
    for column in columns:
        op.add_column("users", column)
    op.create_table("memory_facts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_turn_id", sa.Integer(), sa.ForeignKey("turns.id", ondelete="CASCADE"), nullable=False),
        sa.Column("quote", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("reason_key", sa.String(64), nullable=False),
        sa.Column("mentioned_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("user_id", "reason_key", name="uq_memory_reason"))
    op.create_index("ix_memory_facts_user_id", "memory_facts", ["user_id"])
    op.create_table("initiatives",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("local_day", sa.String(10), nullable=False),
        sa.Column("slot", sa.SmallInteger(), nullable=False),
        sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("window_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(8), nullable=False),
        sa.Column("timezone_name", sa.String(64)),
        sa.Column("reason_key", sa.String(64)),
        sa.Column("text", sa.Text()),
        sa.Column("persona_key", sa.String(16)),
        sa.Column("session_id", sa.Integer(), sa.ForeignKey("sessions.id", ondelete="SET NULL")),
        sa.Column("telegram_message_id", sa.BigInteger()),
        sa.Column("retry_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
        sa.Column("replied_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("user_id", "local_day", "slot", name="uq_initiative_slot"))
    op.create_index("ix_initiatives_user_id", "initiatives", ["user_id"])
    op.create_index("ix_initiatives_session_id", "initiatives", ["session_id"])
    op.create_index("ix_initiatives_status_schedule", "initiatives", ["status", "scheduled_at"])


def downgrade():
    op.drop_table("initiatives")
    op.drop_table("memory_facts")
    for name in ("memory_retry_at", "memory_refreshed_at", "memory_cursor", "memory_watermark",
                 "last_substantive_at", "proactive_unanswered", "proactive_paused_until",
                 "proactive_limit", "timezone_confirmed"):
        op.drop_column("users", name)
