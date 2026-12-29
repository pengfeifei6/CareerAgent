"""Publish only an explicitly reviewed, snapshot-bound selection of private jobs."""

from copy import deepcopy
from hashlib import sha256
from typing import Protocol
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.accounts import User
from app.db.admin import AdminAudit
from app.db.jobs import Job, JobEvidence, JobSnapshot, JobSource
from app.domain.jobs import safe_display_url
from app.services.job_records import JOB_FIELDS


class PublicationFiles(Protocol):
    def get(self, key: str) -> bytes: ...

    def put(self, key: str, data: bytes, mime: str) -> None: ...


class ReviewedJob(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    snapshot_id: UUID


class PublicationManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actor_user_id: UUID
    approval_reference: str = Field(min_length=1, max_length=500)
    jobs: list[ReviewedJob] = Field(min_length=1, max_length=10_000)


def publish_reviewed_jobs(
    db: Session,
    manifest: PublicationManifest,
    files: PublicationFiles,
    *,
    validate_only: bool = False,
) -> int:
    """Caller owns the transaction; any stale or invalid entry rejects the whole batch."""
    actor = db.get(User, manifest.actor_user_id)
    if actor is None or actor.role != "admin" or actor.status != "active" or actor.deleted_at:
        raise ValueError("Publication requires an active administrator")
    ids = {entry.job_id for entry in manifest.jobs}
    if len(ids) != len(manifest.jobs):
        raise ValueError("Duplicate job IDs in publication manifest")
    jobs = {
        job.id: job
        for job in db.scalars(select(Job).where(Job.id.in_(ids)).order_by(Job.id).with_for_update())
    }
    published = 0
    for entry in manifest.jobs:
        job = jobs.get(entry.job_id)
        if job is None or job.current_snapshot_id != entry.snapshot_id:
            raise ValueError("Reviewed job is missing or its current snapshot has changed")
        if (
            job.visibility != "private"
            or job.owner_user_id != actor.id
            or not job.is_listed
            or job.moderation_hidden
        ):
            raise ValueError("Job is not an available private import owned by the administrator")
        url = safe_display_url(job.source_url)
        parts = urlsplit(url or "")
        if not url or parts.scheme != "https" or not parts.hostname:
            raise ValueError("Reviewed publication requires an HTTPS recruitment source URL")
        snapshot = db.get(JobSnapshot, entry.snapshot_id)
        if snapshot is None or snapshot.job_id != job.id:
            raise ValueError("Reviewed snapshot does not belong to this job")
        slug = "reviewed-" + sha256(parts.hostname.encode()).hexdigest()[:24]
        source = db.scalar(select(JobSource).where(JobSource.slug == slug))
        if source is None:
            source = JobSource(
                slug=slug,
                name="已审核招聘来源 · " + parts.hostname,
                source_type="reviewed_import",
                base_url="https://" + parts.hostname,
                market="CN",
                license_status="approved",
                enabled=True,
                access_policy={
                    "approval_reference": manifest.approval_reference,
                    "public_listing_allowed": True,
                    "listing_hosts": [parts.hostname],
                    "embedding_allowed": False,
                    "automatic_sync_allowed": False,
                },
            )
            db.add(source)
            db.flush()
        elif (
            source.source_type != "reviewed_import"
            or source.market != "CN"
            or source.license_status != "approved"
            or not source.enabled
        ):
            raise ValueError("Publication source is disabled or has a conflicting policy")
        existing = db.scalar(
            select(Job).where(
                Job.source_id == source.id,
                Job.source_job_id == str(job.id),
            )
        )
        if existing:
            approved = db.scalar(
                select(AdminAudit).where(
                    AdminAudit.target_id == existing.id,
                    AdminAudit.action == "job.published",
                    AdminAudit.reason == manifest.approval_reference,
                )
            )
            if approved and approved.after_summary.get("reviewed_snapshot_id") == str(snapshot.id):
                continue
            raise ValueError("A public copy already exists with a different reviewed snapshot")
        public = Job(
            id=uuid5(NAMESPACE_URL, f"careeragent:published:{job.id}"),
            visibility="public",
            owner_user_id=None,
            source_id=source.id,
            source_job_id=str(job.id),
            country_code="CN",
            company_id=job.company_id,
            **{field: getattr(job, field) for field in JOB_FIELDS},
            **{
                field: deepcopy(getattr(job, field))
                for field in (
                    "description_summary",
                    "skills",
                    "search_text",
                    "first_seen_at",
                    "last_verified_at",
                    "last_checked_at",
                    "verification_status",
                    "is_listed",
                )
            },
        )
        db.add(public)
        db.flush()
        public_snapshot = JobSnapshot(
            id=uuid5(public.id, str(snapshot.id)),
            job_id=public.id,
            version=1,
            content_hash=snapshot.content_hash,
            source_url=snapshot.source_url,
            object_key="",
            fetched_at=snapshot.fetched_at,
            source_published_at=snapshot.source_published_at,
            original_mime_type=snapshot.original_mime_type,
            extracted_fields=deepcopy(snapshot.extracted_fields),
            fetch_metadata={"publication_approval": manifest.approval_reference},
            parser_version=snapshot.parser_version,
        )
        public_snapshot.object_key = f"jobs/{public.id}/{public_snapshot.id}/published-snapshot"
        if not validate_only:
            files.put(
                public_snapshot.object_key,
                files.get(snapshot.object_key),
                public_snapshot.original_mime_type,
            )
        db.add(public_snapshot)
        db.flush()
        public.current_snapshot_id = public_snapshot.id
        for evidence in db.scalars(
            select(JobEvidence).where(
                JobEvidence.job_id == job.id,
                JobEvidence.snapshot_id == snapshot.id,
                JobEvidence.review_status != "rejected",
            )
        ):
            db.add(
                JobEvidence(
                    job_id=public.id,
                    snapshot_id=public_snapshot.id,
                    **{
                        field: getattr(evidence, field)
                        for field in (
                            "field_name",
                            "source_excerpt",
                            "char_start",
                            "char_end",
                            "source_url",
                            "extraction_method",
                            "confidence",
                            "review_status",
                        )
                    },
                )
            )
        db.add(
            AdminAudit(
                actor_user_id=actor.id,
                action="job.published",
                target_type="job",
                target_id=public.id,
                reason=manifest.approval_reference,
                before_summary={"visibility": "private", "owner_user_id": str(actor.id)},
                after_summary={
                    "visibility": "public",
                    "snapshot_id": str(public_snapshot.id),
                    "reviewed_job_id": str(job.id),
                    "reviewed_snapshot_id": str(snapshot.id),
                    "source_id": str(source.id),
                },
                request_id=str(uuid4()),
            )
        )
        published += 1
    db.flush()
    return published
