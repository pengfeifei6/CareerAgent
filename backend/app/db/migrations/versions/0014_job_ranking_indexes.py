"""Add partial indexes for job listing and qualification conflict ranking."""

import sqlalchemy as sa
from alembic import op

revision = "0014_job_ranking_indexes"
down_revision = "0013_collab_recs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_job_evidence_hard_qualification",
        "job_evidence",
        ["field_name", "snapshot_id"],
        postgresql_where=sa.text(
            "field_name IN ('degree_requirement', 'graduation_year', 'min_experience_months') "
            "AND review_status <> 'rejected' "
            "AND source_excerpt !~* '优先|加分|preferred|nice.to.have|bonus|非必须|不限'"
        ),
    )
    op.create_index(
        "ix_job_evidence_multi_cohort",
        "job_evidence",
        ["snapshot_id"],
        postgresql_where=sa.text(
            "field_name = 'requirements' AND source_excerpt ~ '[0-9]{4}.*[-至到、/,].*[0-9]{4}'"
        ),
    )
    op.create_index(
        "ix_jobs_member_listed",
        "jobs",
        ["last_verified_at", "first_seen_at", "id"],
        postgresql_where=sa.text(
            "shared_with_members AND member_shared_from_version IS NOT NULL "
            "AND is_listed AND NOT moderation_hidden"
        ),
    )
    op.create_index(
        "ix_jobs_listed_salary",
        "jobs",
        ["salary_currency", "salary_period", "salary_min", "salary_max"],
        postgresql_where=sa.text(
            "is_listed AND current_snapshot_id IS NOT NULL AND salary_min > 0"
        ),
    )


def downgrade() -> None:
    op.drop_index("ix_jobs_listed_salary", table_name="jobs")
    op.drop_index("ix_jobs_member_listed", table_name="jobs")
    op.drop_index("ix_job_evidence_multi_cohort", table_name="job_evidence")
    op.drop_index("ix_job_evidence_hard_qualification", table_name="job_evidence")
