"""Optional feedback on an owned research report."""

import sqlalchemy as sa
from alembic import op

revision = "0016_report_helpfulness"
down_revision = "0015_quick_chat_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("research_reports", sa.Column("helpful", sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.drop_column("research_reports", "helpful")
