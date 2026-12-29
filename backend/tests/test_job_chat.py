import json
import os
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete
from sqlalchemy.orm import Session
from test_job_retrieval import seed_job, seed_snapshot, seed_source

from app.api.research_contracts import JobChatCreate, JobChatTurn
from app.core.config import Settings
from app.db.accounts import AuthRateLimit, Profile, User
from app.db.jobs import Job, JobEvidence, JobSnapshot, JobSource
from app.db.research import JobChatSession
from app.db.resumes import ProfileSkill
from app.domain.accounts import AccountError
from app.services import job_chat
from app.services.accounts import digest


@pytest.fixture
def chat_db():
    url = os.getenv("CAREERAGENT_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Requires a migrated PostgreSQL database")
    engine = create_engine(url)
    created_users: list = []
    created_sources: list = []
    try:
        with Session(engine) as db:
            yield db, created_users, created_sources
    finally:
        with Session(engine) as cleanup:
            with cleanup.begin():
                for uid in created_users:
                    cleanup.execute(
                        delete(AuthRateLimit).where(AuthRateLimit.subject_hash == digest(str(uid)))
                    )
                    row = cleanup.get(User, uid)
                    if row is not None:
                        cleanup.delete(row)
                for sid in created_sources:
                    cleanup.execute(delete(Job).where(Job.source_id == sid))
                    src = cleanup.get(JobSource, sid)
                    if src is not None:
                        cleanup.delete(src)
        engine.dispose()


def _seed_user_and_job(db: Session, created_users: list, created_sources: list):
    now = datetime.now(UTC)
    with db.begin():
        user = User(email=f"chat-{uuid4().hex}@example.com", password_hash="test-only")
        db.add(user)
        db.flush()
        created_users.append(user.id)
        profile = Profile(
            user_id=user.id,
            personalized_matching=True,
            skills_in_matching=True,
            education_level="master",
            graduation_year=2027,
        )
        db.add(profile)
        db.add(
            ProfileSkill(
                user_id=user.id,
                skill_key="python",
                skill_name="Python",
                evidence_type="self_reported",
                allow_matching=True,
            )
        )
        source_id = seed_source(db)
        created_sources.append(source_id)
        job = seed_job(
            db,
            "后端研发工程师",
            source_id=source_id,
            company_name="星云科技",
            location_text="上海",
            skills=["Python", "Redis"],
            degree_requirement="bachelor",
            graduation_year=2027,
            last_verified_at=now,
            verification_status="open_confirmed",
        )
        snap_id = seed_snapshot(db, job)
        snap = db.get(JobSnapshot, snap_id)
        assert snap is not None
        snap.extracted_fields = {
            "description": "负责核心后端服务研发，要求熟悉 Python 和 Redis，2027届本科及以上。",
            "responsibilities": ["负责高并发订单后端服务设计与开发"],
            "requirements": ["2027届本科及以上学历", "熟悉 Python、Redis 后端开发"],
            "skills": ["Python", "Redis"],
        }
        ev_resp = JobEvidence(
            job_id=job.id,
            snapshot_id=snap.id,
            field_name="responsibilities",
            source_excerpt="负责高并发订单后端服务设计与开发",
            extraction_method="quoted_section",
        )
        ev_skill = JobEvidence(
            job_id=job.id,
            snapshot_id=snap.id,
            field_name="skills",
            source_excerpt="熟悉 Python、Redis 后端开发",
            extraction_method="quoted_skill",
        )
        ev_deg = JobEvidence(
            job_id=job.id,
            snapshot_id=snap.id,
            field_name="degree_requirement",
            source_excerpt="2027届本科及以上学历",
            extraction_method="quoted_rule",
        )
        db.add_all([ev_resp, ev_skill, ev_deg])
        db.flush()
        return user.id, job.id, ev_resp.id, ev_skill.id, ev_deg.id


def test_quick_chat_multiturn_persistence_optimistic_lock_and_profile(chat_db):
    db, created_users, created_sources = chat_db
    owner, job_id, _, ev_skill_id, _ = _seed_user_and_job(db, created_users, created_sources)
    settings = Settings(_env_file=None, app_env="test")

    with db.begin():
        created = job_chat.create_session(
            db,
            owner,
            JobChatCreate(job_id=job_id, include_profile=True, allow_external_model=False),
        )
    assert created.last_seq == 0
    assert created.profile_match is not None
    assert "Python" in created.profile_match.matched_skills
    assert "Redis" in created.profile_match.skill_gaps

    # Turn 1: ask about skills & profile gap
    turn1 = job_chat.send_turn(
        db,
        settings,
        owner,
        created.id,
        JobChatTurn(question="结合我的档案，我技能匹配和差距如何？", expected_seq=0),
    )
    assert turn1.last_seq == 2
    assert turn1.title.startswith("结合我的档案")
    assert len(turn1.messages) == 2
    assert turn1.messages[1].mode == "local"
    assert "Python" in turn1.messages[1].content
    assert "Redis" in turn1.messages[1].content
    assert any(c.id == ev_skill_id for c in turn1.messages[1].citations)

    # Stale expected_seq rejected by optimistic lock
    with pytest.raises(AccountError) as exc:
        job_chat.send_turn(
            db,
            settings,
            owner,
            created.id,
            JobChatTurn(question="还有呢", expected_seq=0),
        )
    assert exc.value.status == 409
    assert exc.value.code == "JOB_CHAT_VERSION_CONFLICT"

    # Turn 2: follow-up continues from persisted history
    turn2 = job_chat.send_turn(
        db,
        settings,
        owner,
        created.id,
        JobChatTurn(question="继续说说其他要求", expected_seq=2),
    )
    assert turn2.last_seq == 4
    assert len(turn2.messages) == 4

    # Listing, restoring and deleting session
    with db.begin():
        listed = job_chat.list_sessions(db, owner, job_id)
        assert any(item.id == created.id and item.last_seq == 4 for item in listed)
        restored = job_chat.get_history(db, owner, created.id)
        assert len(restored.messages) == 4
        job_chat.delete_session(db, owner, created.id)
        assert db.get(JobChatSession, created.id) is None


def test_quick_chat_model_grounding_and_hallucinated_citation_fallback(chat_db, monkeypatch):
    db, created_users, created_sources = chat_db
    owner, job_id, ev_resp_id, _, _ = _seed_user_and_job(db, created_users, created_sources)
    settings = Settings(
        _env_file=None,
        app_env="test",
        llm_api_base_url="http://127.0.0.1:19999/v1",
        llm_model_id="test-chat-model",
        llm_input_usd_per_million=Decimal("1"),
        llm_output_usd_per_million=Decimal("2"),
    )

    with db.begin():
        created = job_chat.create_session(
            db,
            owner,
            JobChatCreate(job_id=job_id, include_profile=False, allow_external_model=True),
        )

    captured_contexts: list[dict] = []

    async def fake_read_ok(_settings, _http, body: bytes, *, timeout_seconds=None):
        payload = json.loads(body)
        captured_contexts.append(json.loads(payload["messages"][1]["content"]))
        content = json.dumps(
            {
                "answer": "该岗位核心职责是高并发订单后端服务设计与开发。",
                "evidence_ids": [str(ev_resp_id)],
            },
            ensure_ascii=False,
        )
        return 200, "req-1", json.dumps({"choices": [{"message": {"content": content}}]}).encode()

    monkeypatch.setattr(job_chat, "read_chat_response", fake_read_ok)
    turn1 = job_chat.send_turn(
        db,
        settings,
        owner,
        created.id,
        JobChatTurn(question="联系邮箱 a@b.com，请问这个岗位主要做什么？", expected_seq=0),
    )
    assert turn1.messages[-1].mode == "model"
    assert turn1.messages[-1].model_id == "test-chat-model"
    assert [c.id for c in turn1.messages[-1].citations] == [ev_resp_id]
    assert "[邮箱已省略]" in captured_contexts[0]["question"]
    assert "a@b.com" not in captured_contexts[0]["question"]

    # Turn 2: model cites a hallucinated evidence ID -> must fall back safely!
    async def fake_read_hallucinated(_settings, _http, body: bytes, *, timeout_seconds=None):
        payload = json.loads(body)
        captured_contexts.append(json.loads(payload["messages"][1]["content"]))
        content = json.dumps(
            {
                "answer": "编造的回答",
                "evidence_ids": [str(uuid4())],
            },
            ensure_ascii=False,
        )
        return 200, "req-2", json.dumps({"choices": [{"message": {"content": content}}]}).encode()

    monkeypatch.setattr(job_chat, "read_chat_response", fake_read_hallucinated)
    turn2 = job_chat.send_turn(
        db,
        settings,
        owner,
        created.id,
        JobChatTurn(question="它要求什么学历？", expected_seq=2),
    )
    assert len(captured_contexts[1]["history"]) == 2
    assert turn2.messages[-1].mode == "fallback"
    assert any("切换为本地" in note for note in turn2.messages[-1].limitations)
