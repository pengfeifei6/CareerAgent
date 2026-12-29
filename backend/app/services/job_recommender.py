"""SQL scoring shared by pagination and recommendation explanations."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    Float,
    Integer,
    Numeric,
    case,
    cast,
    column,
    func,
    literal,
    or_,
    select,
    values,
)
from sqlalchemy.orm import Session

from app.api.job_contracts import RecommendationDimension, RecommendationScore
from app.db.jobs import Job
from app.domain.collaborative import ALGORITHM_VERSION
from app.domain.resume import canonical_skill
from app.repositories import accounts, jobs
from app.repositories.collaborative import itemcf_scores
from app.services.matching import experience_skill_proofs, ranking_hard_conflict, skill_proofs


@dataclass
class RecommendationQuery:
    statement: object
    order: tuple
    personalized: bool


def scored_jobs(db: Session, owner: UUID | None, candidates, at: datetime) -> RecommendationQuery:
    profile = accounts.get_profile(db, owner) if owner else None
    personalized = bool(profile and profile.personalized_matching)
    status = jobs.verification(at)
    source = case(
        (
            Job.company_name.is_not(None) & Job.source_url.is_not(None),
            20
            + case((Job.source_kind == "source_page", 30), else_=10)
            + case((status == "open_confirmed", 50), else_=20),
        ),
        else_=None,
    )
    age = func.greatest(0.0, func.extract("epoch", literal(at) - Job.last_verified_at) / 86400)
    freshness = case(
        (
            Job.last_verified_at.is_not(None),
            func.least(
                case((status == "open_confirmed", 100.0), else_=40.0),
                func.greatest(0.0, 100 - age * 100 / 30),
            ),
        ),
        else_=None,
    )
    # Only visible, comparable disclosed salaries contribute. PostgreSQL aggregates
    # this reference set; no unbounded salary list is materialized in the API process.
    peers = (
        jobs.visible_jobs(owner, "all")
        .with_only_columns(
            Job.id.label("job_id"),
            Job.salary_min.label("low"),
            Job.salary_max.label("high"),
            Job.salary_currency.label("currency"),
            Job.salary_period.label("period"),
        )
        .where(Job.is_listed, Job.salary_min > 0, Job.salary_max >= Job.salary_min)
        .cte("salary_reference")
    )
    peer_midpoint = (peers.c.low + peers.c.high) / 2
    partition = (peers.c.currency, peers.c.period)
    # Rank/count windows compute exact ties once for the visible reference set,
    # avoiding one full salary scan for every candidate before pagination.
    count = func.count().over(partition_by=partition)
    below = func.rank().over(partition_by=partition, order_by=peer_midpoint) - 1
    ties = func.count().over(partition_by=(*partition, peer_midpoint))
    salary_stats = select(
        peers.c.job_id,
        count.label("n"),
        (100.0 * (below + 0.5 * ties) / count).label("percentile"),
    ).subquery("salary_distribution")
    candidates = candidates.join_from(
        Job, salary_stats, salary_stats.c.job_id == Job.id, isouter=True
    )
    salary = case(
        (
            (Job.salary_min > 0)
            & (Job.salary_max >= Job.salary_min)
            & Job.salary_currency.is_not(None)
            & Job.salary_period.is_not(None)
            & (salary_stats.c.n >= 5),
            salary_stats.c.percentile,
        ),
        else_=None,
    )
    signals = []
    if personalized:
        if profile.skills_in_matching:
            skills = set(skill_proofs(db, profile)) | {
                canonical_skill(name)[0] for name in experience_skill_proofs(profile)
            }
            if skills:
                terms = (
                    func.jsonb_array_elements_text(Job.skills)
                    .table_valued("value")
                    .alias("job_terms")
                )
                normalized = func.lower(terms.c.value)
                # Compute skill overlap once per candidate via LATERAL instead of
                # repeating a correlated scalar subquery across SELECT and ORDER BY.
                skill_overlap = (
                    select(func.count().label("overlap"))
                    .select_from(terms)
                    .where(normalized.in_(sorted(skills)))
                    .lateral("skill_overlap")
                )
                candidates = candidates.join_from(Job, skill_overlap, literal(True), isouter=True)
                overlap = skill_overlap.c.overlap
                size = func.jsonb_array_length(Job.skills)
                signals.append(
                    case(
                        (
                            size > 0,
                            cast(overlap, Float)
                            * 100
                            / func.nullif(size + len(skills) - overlap, 0),
                        ),
                        else_=None,
                    )
                )
        if profile.preferred_locations:
            signals.append(
                case(
                    (Job.location_text.is_(None), None),
                    (
                        or_(
                            *[
                                jobs.literal_contains(Job.location_text, city)
                                for city in profile.preferred_locations
                            ]
                        ),
                        100.0,
                    ),
                    else_=0.0,
                )
            )
        if profile.target_categories:
            signals.append(
                case(
                    (
                        or_(
                            *[
                                or_(
                                    jobs.literal_contains(Job.job_category, category),
                                    jobs.literal_contains(Job.title, category),
                                )
                                for category in profile.target_categories
                            ]
                        ),
                        100.0,
                    ),
                    else_=0.0,
                )
            )
    parts_cols = [
        source.label("source"),
        salary.label("salary"),
        freshness.label("freshness"),
    ]
    for index, signal in enumerate(signals):
        parts_cols.append(signal.label(f"sig_{index}"))
    single_row = values(column("v", Integer)).data([(1,)]).alias("_row")
    parts = select(*parts_cols).select_from(single_row).lateral("rec_parts")
    candidates = candidates.join_from(Job, parts, literal(True), isouter=True)

    quality_weight = sum(
        case((v.is_not(None), w), else_=0)
        for v, w in ((parts.c.source, 25), (parts.c.salary, 20), (parts.c.freshness, 15))
    )
    quality = (
        func.coalesce(parts.c.source, 0) * 25
        + func.coalesce(parts.c.salary, 0) * 20
        + func.coalesce(parts.c.freshness, 0) * 15
    ) / func.nullif(quality_weight, 0)

    content = cast(literal(None), Float)
    if signals:
        sig_cols = [parts.c[f"sig_{index}"] for index in range(len(signals))]
        content = sum(func.coalesce(s, 0) for s in sig_cols) / func.nullif(
            sum(case((s.is_not(None), 1), else_=0) for s in sig_cols), 0
        )

    collaborative = cast(literal(None), Float)
    if personalized and profile.collaborative_recommendations and owner:
        cf = itemcf_scores(owner, at)
        candidates = candidates.join_from(Job, cf, cf.c.job_id == Job.id, isouter=True)
        collaborative = cf.c.prediction * 100

    dims = (
        select(
            content.label("content"),
            collaborative.label("cf"),
            quality.label("quality"),
        )
        .select_from(single_row)
        .lateral("rec_dims")
    )
    candidates = candidates.join_from(Job, dims, literal(True), isouter=True)

    weight = sum(
        case((s.is_not(None), w), else_=0)
        for s, w in ((dims.c.content, 60), (dims.c.cf, 30), (dims.c.quality, 10))
    )
    total = (
        func.coalesce(dims.c.content, 0) * 60
        + func.coalesce(dims.c.cf, 0) * 30
        + func.coalesce(dims.c.quality, 0) * 10
    ) / func.nullif(weight, 0)
    # Sort the same rounded score that is returned to the user. Hard conflicts
    # remain a distinct primary eligibility constraint and are explained separately.
    summary = (
        select(
            func.round(cast(total, Numeric), 1).label("score"),
            weight.label("weight"),
        )
        .select_from(single_row)
        .lateral("rec_summary")
    )
    candidates = candidates.join_from(Job, summary, literal(True), isouter=True)
    statement = candidates.add_columns(
        summary.c.score.label("rec_score"),
        dims.c.content.label("rec_content"),
        dims.c.cf.label("rec_cf"),
        dims.c.quality.label("rec_quality"),
        summary.c.weight.label("rec_weight"),
    )
    conflict = ranking_hard_conflict(profile) if personalized else None
    order = ((conflict.asc(),) if conflict is not None else ()) + (
        summary.c.score.desc().nulls_last(),
    )
    return RecommendationQuery(statement, order, personalized)


def explanation(row) -> RecommendationScore:
    content, collaborative, quality = (row[f"rec_{key}"] for key in ("content", "cf", "quality"))
    mode = (
        "hybrid"
        if collaborative is not None and content is not None
        else (
            "itemcf"
            if collaborative is not None
            else "content"
            if content is not None
            else "quality"
        )
    )
    dimensions = [
        RecommendationDimension(
            key="content",
            label="技能与求职偏好",
            weight=60,
            score=round(float(content), 1) if content is not None else None,
            explanation="按已授权技能集合相似度、城市与方向偏好计算；缺少依据时不计分。",
        ),
        RecommendationDimension(
            key="itemcf",
            label="协同推荐",
            weight=30,
            score=round(float(collaborative), 1) if collaborative is not None else None,
            explanation="使用授权共享岗位交互的 ItemCF 余弦相似度；无充分共现或未授权时不计分。",
        ),
        RecommendationDimension(
            key="quality",
            label="来源、薪资与时效",
            weight=10,
            score=round(float(quality), 1) if quality is not None else None,
            explanation="按来源可信度、核验时效及同币种同周期薪资百分位计算，缺失因素排除。",
        ),
    ]
    return RecommendationScore(
        score=float(row["rec_score"]) if row["rec_score"] is not None else None,
        available_weight=int(row["rec_weight"]),
        version=ALGORITHM_VERSION,
        dimensions=dimensions,
        mode=mode,
        collaborative_available=collaborative is not None,
        reasons=[
            "明确资格冲突优先级较低，其余岗位按此指数排序。",
            "已使用协同过滤信号。"
            if collaborative is not None
            else "协同信号不可用，按已知内容和质量因素回退。",
        ],
    )
