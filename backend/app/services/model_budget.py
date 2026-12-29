from datetime import UTC, datetime
from decimal import ROUND_UP, Decimal
from uuid import UUID, uuid4

from sqlalchemy import case, func, select, text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.research import ModelUsage, ResearchRun
from app.domain.research import ModelFailure, ModelReservationDenied, RunInterrupted
from app.services.research import Claim, require_claim


def cost(settings: Settings, prompt: int, completion: int) -> Decimal:
    assert settings.llm_input_usd_per_million is not None
    assert settings.llm_output_usd_per_million is not None
    amount = (
        prompt * settings.llm_input_usd_per_million
        + completion * settings.llm_output_usd_per_million
    )
    return (amount / 1_000_000).quantize(Decimal("0.00000001"), rounding=ROUND_UP)


def _remaining(
    db: Session, settings: Settings, run: ResearchRun, now: datetime
) -> tuple[int, Decimal]:
    billed_tokens = case(
        (
            ModelUsage.prompt_tokens.is_not(None),
            ModelUsage.prompt_tokens + ModelUsage.completion_tokens,
        ),
        else_=ModelUsage.reserved_tokens,
    )
    billed_cost = func.coalesce(ModelUsage.estimated_cost, ModelUsage.reserved_cost)
    run_tokens, run_cost = db.execute(
        select(
            func.coalesce(func.sum(billed_tokens), 0), func.coalesce(func.sum(billed_cost), 0)
        ).where(ModelUsage.run_id == run.id)
    ).one()
    model_day = now.date()
    daily_user, daily_global = db.execute(
        select(
            func.coalesce(func.sum(billed_tokens).filter(ModelUsage.user_id == run.user_id), 0),
            func.coalesce(func.sum(billed_cost), 0),
        ).where(ModelUsage.quota_day == model_day)
    ).one()
    return (
        min(
            int(settings.research_max_model_tokens - run_tokens),
            int(settings.research_user_daily_model_tokens - daily_user),
        ),
        min(
            settings.research_max_cost_usd - run_cost,
            settings.global_daily_cost_limit_usd - daily_global,
        ),
    )


def remaining(db: Session, settings: Settings, claim: Claim) -> tuple[int, Decimal]:
    with db.begin():
        run = require_claim(db, claim)
        now = datetime.now(UTC)
        if run.cancel_requested_at or run.deadline_at <= now:
            raise RunInterrupted()
        return _remaining(db, settings, run, now)


def reserve(
    db: Session,
    settings: Settings,
    claim: Claim,
    task_id: str,
    key: str,
    prompt: int,
    completion: int,
) -> UUID | None:
    with db.begin():
        run = require_claim(db, claim)
        now = datetime.now(UTC)
        if run.cancel_requested_at or run.deadline_at <= now:
            raise RunInterrupted()
        prior = db.scalar(select(ModelUsage).where(ModelUsage.request_key == key))
        if prior:
            if prior.status in {"rejected", "invalid_output"}:
                return None
            # A call already reached the provider. Its result belongs in the business checkpoint.
            raise ModelFailure("MODEL_CALL_ALREADY_RECORDED")
        db.execute(text("SELECT pg_advisory_xact_lock(7420526016)"))
        now = datetime.now(UTC)
        if run.deadline_at <= now:
            raise RunInterrupted()
        available_tokens, available_cost = _remaining(db, settings, run, now)
        reserved_cost = cost(settings, prompt, completion)
        tokens = prompt + completion
        if task_id.startswith("tm_") and (run.research_input or {}).get("allow_model_synthesis"):
            headroom = min(4500, settings.research_max_model_tokens // 5)
            output_headroom = min(1200, headroom // 3)
            available_tokens -= headroom
            available_cost -= cost(settings, headroom - output_headroom, output_headroom)
        if tokens > available_tokens or reserved_cost > available_cost:
            raise ModelReservationDenied()
        identifier = uuid4()
        db.add(
            ModelUsage(
                id=identifier,
                user_id=run.user_id,
                run_id=run.id,
                task_id=task_id,
                provider="openai_compatible",
                model_id=settings.llm_model_id,
                request_key=key,
                quota_day=now.date(),
                reserved_tokens=tokens,
                reserved_cost=reserved_cost,
                status="pending",
                recorded_at=now,
            )
        )
        return identifier


def settle(
    db: Session,
    settings: Settings,
    identifier: UUID,
    status: str,
    tokens: tuple[int, int] | None = None,
    provider_request_id: str | None = None,
) -> bool:
    with db.begin():
        row = db.get(ModelUsage, identifier, with_for_update=True)
        if not row or row.status not in {"pending", "unknown"}:
            return False
        row.status = status
        row.provider_request_id = provider_request_id
        if tokens is None:
            return False
        prompt, completion = tokens
        row.prompt_tokens, row.completion_tokens = prompt, completion
        row.estimated_cost = cost(settings, prompt, completion)
        return prompt + completion > row.reserved_tokens or row.estimated_cost > row.reserved_cost
