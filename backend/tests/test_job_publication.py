from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_research_runtime import runtime  # noqa: F401

from app.db.accounts import User
from app.db.admin import AdminAudit
from app.db.jobs import Job
from app.integrations.job_files import JobFiles
from app.services.job_publication import PublicationManifest, publish_reviewed_jobs

API = "/api/v1"


def prepare(context, monkeypatch):
    _, factory, client, headers, _, _, owner = context
    monkeypatch.setattr("app.integrations.job_files.JobFiles.put", lambda *args: None)
    monkeypatch.setattr("app.integrations.job_files.JobFiles.get", lambda *args: b"reviewed source")
    with factory.begin() as db:
        db.get(User, owner).role = "admin"
    payload = {
        "source_url": "https://careers.example.com/" + uuid4().hex,
        "text": "岗位名称：后端实习生\n工作地点：上海\n岗位职责\nPython 服务开发",
    }
    first = client.post(API + "/job-imports", headers=headers, json=payload).json()["data"]
    current = client.post(
        API + "/job-imports",
        headers=headers,
        json={**payload, "text": payload["text"] + "，熟悉 PostgreSQL"},
    ).json()["data"]
    manifest = PublicationManifest(
        actor_user_id=owner,
        approval_reference="Test operator approval for this exact job",
        jobs=[{"job_id": current["id"], "snapshot_id": current["current_snapshot_id"]}],
    )
    return factory, client, headers, payload, first, current, manifest


def test_reviewed_publication_guest_access_history_idempotency_and_future_imports(
    runtime,  # noqa: F811
    monkeypatch,
):
    factory, client, headers, payload, first, current, manifest = prepare(runtime, monkeypatch)
    files = JobFiles(runtime[0])
    path = API + "/jobs/" + current["id"]
    assert client.get(path).status_code == 404
    with factory.begin() as db:
        job = db.get(Job, UUID(current["id"]))
        job.verification_status = "open_confirmed"
        job.last_verified_at = datetime.now(UTC)
        assert publish_reviewed_jobs(db, manifest, files) == 1
        public = db.scalar(select(Job).where(Job.source_job_id == current["id"]))
        public_id = str(public.id)
        public_snapshot_id = str(public.current_snapshot_id)
        assert db.get(Job, UUID(current["id"])).visibility == "private"
    assert client.get(path).status_code == 404
    path = API + "/jobs/" + public_id
    with factory.begin() as db:
        assert publish_reviewed_jobs(db, manifest, files) == 0
        audits = list(db.scalars(select(AdminAudit).where(AdminAudit.target_id == UUID(public_id))))
        assert len([row for row in audits if row.action == "job.published"]) == 1
    detail = client.get(path).json()["data"]
    assert detail["visibility"] == "public"
    assert detail["source_url"] == payload["source_url"]
    for view in ("recommended", "all"):
        result = client.get(API + "/jobs", params={"view": view, "q": "后端实习生"})
        assert public_id in {item["id"] for item in result.json()["data"]["items"]}
    assert client.get(path + "/snapshots/" + first["current_snapshot_id"]).status_code == 404
    history = client.get(path + "/history").json()["data"]
    assert {item["id"] for item in history["versions"]} == {public_snapshot_id}
    imported = client.post(API + "/job-imports", headers=headers, json=payload).json()["data"]
    assert imported["id"] != public_id
    assert imported["visibility"] == "private"
    assert client.get(API + "/jobs/" + imported["id"]).status_code == 404
    with TestClient(client.app) as guest:
        response = guest.put(
            API + "/saved-jobs/" + public_id,
            headers={"Origin": str(runtime[0].public_base_url)},
        )
        assert response.status_code == 401


def test_stale_publication_manifest_rolls_back_the_entire_batch(runtime, monkeypatch):  # noqa: F811
    factory, _, _, _, first, current, manifest = prepare(runtime, monkeypatch)
    stale = manifest.model_copy(
        update={
            "jobs": [manifest.jobs[0], manifest.jobs[0].model_copy(update={"job_id": uuid4()})],
        }
    )
    with pytest.raises(ValueError, match="missing"):
        with factory.begin() as db:
            publish_reviewed_jobs(db, stale, JobFiles(runtime[0]))
    with factory() as db:
        assert db.get(Job, UUID(current["id"])).visibility == "private"
    stale = manifest.model_copy(
        update={
            "jobs": [
                manifest.jobs[0].model_copy(
                    update={"snapshot_id": UUID(first["current_snapshot_id"])}
                )
            ],
        }
    )
    with pytest.raises(ValueError, match="snapshot has changed"):
        with factory.begin() as db:
            publish_reviewed_jobs(db, stale, JobFiles(runtime[0]))


def test_publication_requires_administrator(runtime, monkeypatch):  # noqa: F811
    factory, _, _, _, _, _, manifest = prepare(runtime, monkeypatch)
    with factory.begin() as db:
        db.get(User, manifest.actor_user_id).role = "user"
    with pytest.raises(ValueError, match="active administrator"):
        with factory.begin() as db:
            publish_reviewed_jobs(db, manifest, JobFiles(runtime[0]))
