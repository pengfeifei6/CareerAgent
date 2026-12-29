import asyncio
from collections.abc import AsyncIterator
from time import monotonic
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse

from app.api.account_dependencies import (
    Account,
    BoundAccount,
    Database,
    active_principal,
    require_cookie,
    require_origin,
)
from app.api.contracts import ErrorEnvelope, ResponseEnvelope, success
from app.api.research_contracts import (
    CreateResearchRun,
    DeleteJobChat,
    JobChatCreate,
    JobChatHistory,
    JobChatSessionPage,
    JobChatTurn,
    QuickAnswer,
    QuickQuestion,
    ReportFeedback,
    ResearchEvent,
    ResearchReportDocument,
    ResearchRequest,
    ResearchRunAccepted,
    ResearchRuns,
    ResearchRunSummary,
    ResearchRuntimeOptions,
    ResearchSources,
)
from app.core import telemetry
from app.domain.accounts import AccountError
from app.domain.research import TERMINAL_STATES
from app.services import job_chat, research, research_materials
from app.services.accounts import require_rate_limit

router = APIRouter(
    prefix="/api/v1/research",
    tags=["Research runtime"],
    responses={code: {"model": ErrorEnvelope} for code in (401, 403, 404, 409, 422, 429, 503)},
)
same_origin = [Depends(require_origin)]
MAX_CURSOR = 2**63 - 1


@router.get("/options")
def options(request: Request) -> ResponseEnvelope[ResearchRuntimeOptions]:
    return success(
        request,
        ResearchRuntimeOptions(
            runtime_check_enabled=request.app.state.settings.research_runtime_check_enabled,
            model_planning_enabled=bool(request.app.state.settings.llm_api_base_url),
            autonomous_agents_enabled=bool(
                request.app.state.settings.llm_api_base_url
                and request.app.state.settings.llm_model_id
            ),
            web_tools_enabled=bool(request.app.state.settings.mcp_web_url),
            sample_limit=request.app.state.settings.research_max_sample,
        ),
    )


@router.post("/runs", status_code=202, dependencies=same_origin)
def create_run(
    request: Request,
    response: Response,
    body: CreateResearchRun,
    db: Database,
    account: BoundAccount,
    idempotency_key: Annotated[str | None, Header(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")] = None,
) -> ResponseEnvelope[ResearchRunAccepted]:
    require_rate_limit(db, "research_create", str(account.principal.user_id), 30)
    data = research.create(
        db,
        request.app.state.settings,
        account.principal.user_id,
        request.state.request_id,
        idempotency_key,
        traceparent=request.state.traceparent,
        parameters=body if isinstance(body, ResearchRequest) else None,
    )
    response.headers["Location"] = data.status_url
    return success(request, data)


@router.get("/runs")
def list_runs(
    request: Request,
    db: Database,
    account: Account,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
) -> ResponseEnvelope[ResearchRuns]:
    with db.begin():
        return success(
            request, ResearchRuns(items=research.list_runs(db, account.principal.user_id, limit))
        )


@router.get("/runs/{run_id}")
def get_run(
    request: Request, db: Database, account: Account, run_id: UUID
) -> ResponseEnvelope[ResearchRunSummary]:
    with db.begin():
        return success(request, research.detail(db, account.principal.user_id, run_id))


@router.post("/runs/{run_id}/cancel", dependencies=same_origin)
def cancel_run(
    request: Request, db: Database, account: BoundAccount, run_id: UUID
) -> ResponseEnvelope[ResearchRunSummary]:
    return success(request, research.cancel(db, account.principal.user_id, run_id))


@router.post("/runs/{run_id}/retry", status_code=202, dependencies=same_origin)
def retry_run(
    request: Request,
    response: Response,
    db: Database,
    account: BoundAccount,
    run_id: UUID,
    idempotency_key: Annotated[str | None, Header(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")] = None,
) -> ResponseEnvelope[ResearchRunAccepted]:
    require_rate_limit(db, "research_create", str(account.principal.user_id), 30)
    data = research.create(
        db,
        request.app.state.settings,
        account.principal.user_id,
        request.state.request_id,
        idempotency_key,
        traceparent=request.state.traceparent,
        parent_run_id=run_id,
    )
    response.headers["Location"] = data.status_url
    return success(request, data)


@router.get("/runs/{run_id}/report")
def get_report(
    request: Request, db: Database, account: Account, run_id: UUID
) -> ResponseEnvelope[ResearchReportDocument]:
    owner = account.principal.user_id
    with db.begin():
        return success(
            request,
            research_materials.read_report(db, owner, research.require_owned(db, owner, run_id)),
        )


@router.put("/runs/{run_id}/report/feedback", dependencies=same_origin)
def rate_report(
    request: Request, db: Database, account: BoundAccount, run_id: UUID, body: ReportFeedback
) -> ResponseEnvelope[ReportFeedback]:
    owner = account.principal.user_id
    require_rate_limit(db, "report_feedback", str(owner), 30)
    with db.begin():
        run = research.require_owned(db, owner, run_id, lock=True)
        created = research_materials.rate_report(db, owner, run, body.helpful)
        parent = run.traceparent
    if created and parent:
        telemetry.report_feedback(parent, body.helpful)
    return success(request, body)


@router.get("/runs/{run_id}/sources")
def get_sources(
    request: Request, db: Database, account: Account, run_id: UUID
) -> ResponseEnvelope[ResearchSources]:
    owner = account.principal.user_id
    with db.begin():
        run = research.require_owned(db, owner, run_id)
        return success(
            request, ResearchSources(items=research_materials.partial_sources(db, owner, run))
        )


@router.post("/answer", dependencies=same_origin)
def answer(
    request: Request, body: QuickQuestion, db: Database, account: BoundAccount
) -> ResponseEnvelope[QuickAnswer]:
    owner = account.principal.user_id
    require_rate_limit(db, "research_answer", str(owner), 30)
    with db.begin():
        return success(request, research_materials.quick_answer(db, owner, body))


@router.get("/chats")
def list_job_chats(
    request: Request,
    db: Database,
    account: Account,
    job_id: UUID | None = None,
) -> ResponseEnvelope[JobChatSessionPage]:
    owner = account.principal.user_id
    with db.begin():
        return success(request, JobChatSessionPage(items=job_chat.list_sessions(db, owner, job_id)))


@router.post("/chats", status_code=201, dependencies=same_origin)
def create_job_chat(
    request: Request, body: JobChatCreate, db: Database, account: BoundAccount
) -> ResponseEnvelope[JobChatHistory]:
    owner = account.principal.user_id
    require_rate_limit(db, "research_chat_create", str(owner), 30)
    with db.begin():
        return success(request, job_chat.create_session(db, owner, body))


@router.get("/chats/{session_id}")
def get_job_chat(
    request: Request,
    db: Database,
    account: Account,
    session_id: UUID,
    before: Annotated[int | None, Query(ge=1, le=100_000)] = None,
) -> ResponseEnvelope[JobChatHistory]:
    owner = account.principal.user_id
    with db.begin():
        return success(request, job_chat.get_history(db, owner, session_id, before))


@router.post("/chats/{session_id}/turns", dependencies=same_origin)
def send_job_chat_turn(
    request: Request,
    session_id: UUID,
    body: JobChatTurn,
    db: Database,
    account: BoundAccount,
) -> ResponseEnvelope[JobChatHistory]:
    owner = account.principal.user_id
    telemetry.annotate(workflow="job_chat", request_id=request.state.request_id)
    with telemetry.observation("job_chat.turn"):
        return success(
            request, job_chat.send_turn(db, request.app.state.settings, owner, session_id, body)
        )


@router.delete("/chats/{session_id}", dependencies=same_origin)
def delete_job_chat(
    request: Request, session_id: UUID, db: Database, account: BoundAccount
) -> ResponseEnvelope[DeleteJobChat]:
    owner = account.principal.user_id
    with db.begin():
        job_chat.delete_session(db, owner, session_id)
    return success(request, DeleteJobChat())


def _encode(event: ResearchEvent) -> str:
    return f"id: {event.seq}\nevent: {event.type}\ndata: {event.model_dump_json()}\n\n"


@router.get(
    "/runs/{run_id}/events",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}},
    dependencies=same_origin,
)
def run_events(
    request: Request,
    db: Database,
    account: Account,
    run_id: UUID,
    token: Annotated[str, Depends(require_cookie)],
    after: Annotated[int, Query(ge=0, le=MAX_CURSOR)] = 0,
    last_id: Annotated[str | None, Header(alias="Last-Event-ID", pattern=r"^[0-9]{1,19}$")] = None,
) -> StreamingResponse:
    cursor = int(last_id) if last_id is not None else after
    owner = account.principal.user_id
    with db.begin():
        run = research.require_owned(db, owner, run_id)
        if cursor > run.next_event_seq:
            raise AccountError(409, "INVALID_EVENT_CURSOR", "事件位置不存在，请重新读取任务。")

    def read_page(position: int) -> tuple[list[ResearchEvent], bool]:
        with request.app.state.session_factory() as session:
            principal = active_principal(request, session, token)
            if principal is None or principal.user_id != owner:
                return [], True
            with session.begin():
                try:
                    current = research.require_owned(session, owner, run_id)
                except AccountError:
                    return [], True
                items = research.events(session, current, position)
                consumed = items[-1].seq if items else position
                terminal = current.status in TERMINAL_STATES and consumed >= current.next_event_seq
                return items, terminal

    async def stream() -> AsyncIterator[str]:
        position = cursor
        started = last_ping = monotonic()
        yield "retry: 1500\n\n"
        while monotonic() - started < 60:
            items, terminal = await run_in_threadpool(read_page, position)
            for item in items:
                yield _encode(item)
                position = item.seq
            if terminal:
                return
            if items:
                continue
            if monotonic() - last_ping >= 10:
                yield ": keep-alive\n\n"
                last_ping = monotonic()
            await asyncio.sleep(0.5)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )
