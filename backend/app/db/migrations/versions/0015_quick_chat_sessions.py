"""Add persistent multi-turn quick job chat sessions and messages."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0015_quick_chat_sessions"
down_revision = "0014_job_ranking_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "job_chat_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("snapshot_id", sa.Uuid(), nullable=True),
        sa.Column("title", sa.String(length=120), server_default="", nullable=False),
        sa.Column("include_profile", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "allow_external_model", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("last_seq", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_job_chat_session_owner_updated",
        "job_chat_sessions",
        ["user_id", "updated_at"],
    )
    op.create_index(
        "ix_job_chat_session_owner_job",
        "job_chat_sessions",
        ["user_id", "job_id", "updated_at"],
    )
    op.create_table(
        "job_chat_messages",
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(length=12), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("mode", sa.String(length=16), server_default="local", nullable=False),
        sa.Column(
            "citation_evidence_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "limitations",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("model_id", sa.String(length=120), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["session_id"], ["job_chat_sessions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("session_id", "seq"),
    )


def downgrade() -> None:
    op.drop_table("job_chat_messages")
    op.drop_index("ix_job_chat_session_owner_job", table_name="job_chat_sessions")
    op.drop_index("ix_job_chat_session_owner_updated", table_name="job_chat_sessions")
    op.drop_table("job_chat_sessions")
