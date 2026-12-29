"""Exercise the actual OTLP bytes sent outside the process, using synthetic data only."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from pydantic import BaseModel, ValidationError

from app.core import telemetry
from app.core.config import Settings
from app.domain.research import ModelFailure
from app.integrations import llm_gateway
from app.services.research import Claim


def settings(**options):
    return Settings(
        _env_file=None,
        app_env="test",
        **{
            "langfuse_enabled": True,
            "langfuse_base_url": "https://lf.example",
            "langfuse_project_id": "testproject",
            "langfuse_secret_key": "synthetic-key",
            "llm_model_id": "test-model",
            "llm_api_base_url": "https://model.example",
            "llm_input_usd_per_million": 2,
            "llm_output_usd_per_million": 8,
            **options,
        },
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"langfuse_base_url": "http://external.example"},
        {"langfuse_base_url": "https://name:password@lf.example"},
        {"langfuse_base_url": "https://lf.example/?token=sensitive"},
        {"langfuse_secret_key": ""},
        {"langfuse_project_id": "bad\nheader"},
    ],
)
def test_refuse_insecure_or_partial_configuration(overrides):
    with pytest.raises(ValidationError):
        settings(**overrides)


@pytest.fixture
def capture(monkeypatch):
    from app.core.langfuse import LangfuseExporter

    requests = []

    def receive(request):
        requests.append(request)
        return httpx.Response(200, json={})

    exporter = LangfuseExporter(
        settings(), "careeragent-api", transport=httpx.MockTransport(receive)
    )
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("careeragent.runtime")
    monkeypatch.setattr(telemetry, "tracer", tracer)
    try:
        yield tracer, requests
    finally:
        provider.shutdown()


def spans(requests):
    return [
        (s, {a.key: a.value.string_value for a in s.attributes})
        for req in requests
        if req.url.path.endswith("/traces")
        for r in ExportTraceServiceRequest.FromString(req.content).resource_spans
        for scope in r.scope_spans
        for s in scope.spans
    ]


def test_export_is_opt_in_and_drops_unrelated_http_events_and_exception_text(capture):
    tracer, requests = capture
    assert not Settings(_env_file=None).langfuse_enabled
    with tracer.start_as_current_span("http.request"):
        pass
    with tracer.start_as_current_span("unrelated"):
        pass
    assert not requests
    with tracer.start_as_current_span("research.task") as span:
        span.set_attribute("careeragent.task_id", "planner")
        span.set_attribute("langfuse.observation.input", "PRIVATE")
        span.set_attribute("careeragent.unknown", "PRIVATE")
        span.add_event("PRIVATE")
        span.record_exception(ValueError("PRIVATE"))
    (req,) = requests
    assert str(req.url) == "https://lf.example/api/public/otel/v1/traces"
    assert req.headers["Authorization"] == "Bearer synthetic-key"
    assert req.headers["langfuse-project-id"] == "testproject"
    assert req.headers["x-langfuse-ingestion-version"] == "4"
    assert b"PRIVATE" not in req.content and b"synthetic-key" not in req.content


class Reply(BaseModel):
    ok: bool


class Session:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        pass


def exercise_gateway(monkeypatch, handler):
    monkeypatch.setattr(llm_gateway.model_budget, "reserve", lambda *args: uuid4())
    monkeypatch.setattr(llm_gateway.model_budget, "settle", lambda *args: False)
    claim = Claim(
        uuid4(),
        uuid4(),
        "req",
        "career-research-v3",
        "research",
        datetime.now(UTC) + timedelta(seconds=20),
        None,
    )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = llm_gateway.ModelGateway(settings(), Session, client)
            return await gateway.structured_output(
                claim, "planner", "plan", system="PRIVATE", context="PRIVATE", output=Reply
            )

    return asyncio.run(run())


def test_retry_tokens_cost_and_status_do_not_expose_text(monkeypatch, capture):
    tracer, requests = capture
    responses = iter(
        [
            httpx.Response(429),
            httpx.Response(
                200,
                json={
                    "usage": {"prompt_tokens": 31, "completion_tokens": 6},
                    "choices": [
                        {"message": {"content": '{"ok":true}', "reasoning_content": "PRIVATE"}}
                    ],
                },
            ),
        ]
    )
    with tracer.start_as_current_span("research.run"):
        assert exercise_gateway(monkeypatch, lambda req: next(responses)).ok
    first, second, root = spans(requests)
    assert first[0].trace_id == second[0].trace_id == root[0].trace_id
    assert first[0].status.code == 2
    assert first[1]["langfuse.observation.status_message"] == "MODEL_RATE_LIMITED"
    assert second[1]["langfuse.observation.type"] == "generation"
    assert second[1]["langfuse.observation.model.name"] == "test-model"
    assert json.loads(second[1]["langfuse.observation.usage_details"]) == {"input": 31, "output": 6}
    assert json.loads(second[1]["langfuse.observation.cost_details"])["total"] == 0.00011
    assert second[1]["langfuse.observation.metadata.model_attempt"] == "2"
    assert all(b"PRIVATE" not in r.content for r in requests)


def test_unknown_usage_is_not_charged_as_zero(monkeypatch, capture):
    def timeout(req):
        raise httpx.ReadTimeout("PRIVATE")

    with pytest.raises(ModelFailure, match="MODEL_TIMEOUT"):
        exercise_gateway(monkeypatch, timeout)
    [(span, attrs)] = spans(capture[1])
    assert span.status.code == 2
    assert attrs["langfuse.observation.status_message"] == "MODEL_TIMEOUT"
    assert "langfuse.observation.usage_details" not in attrs
    assert "langfuse.observation.cost_details" not in attrs
    assert b"PRIVATE" not in span.SerializeToString()


def test_report_score_belongs_to_origin_and_is_idempotent(capture):
    tracer, requests = capture
    with tracer.start_as_current_span("research.run") as root:
        parent = telemetry.current_traceparent()
    for _ in range(2):
        telemetry.report_feedback(parent, True)
    batches = [json.loads(r.content) for r in requests if r.url.path.endswith("/scores")]
    assert all(isinstance(batch, list) for batch in batches)
    scores = [score for batch in batches for score in batch]
    assert len(scores) == 2 and scores[0] == scores[1]
    assert scores[0]["traceId"] == f"{root.get_span_context().trace_id:032x}"
    assert scores[0]["name"] == "report_helpful" and scores[0]["value"] == 1


def test_exporter_does_not_follow_redirects_or_break_business_on_outage():
    from app.core.langfuse import LangfuseExporter

    seen = []

    def outage(req):
        seen.append(req.url.host)
        if len(seen) == 1:
            return httpx.Response(307, headers={"Location": "https://other.example/"})
        raise httpx.ReadTimeout("PRIVATE")

    exporter = LangfuseExporter(
        settings(), "careeragent-api", transport=httpx.MockTransport(outage)
    )
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    try:
        for _ in range(2):
            with provider.get_tracer("careeragent.runtime").start_as_current_span("research.run"):
                pass
        assert seen == ["lf.example", "lf.example"]
    finally:
        provider.shutdown()


@pytest.mark.parametrize("workflow", ["job_chat", "learning_tutor"])
def test_chat_modes_share_safe_usage_and_cost_tracking(capture, monkeypatch, workflow):
    from app.api.learning_contracts import TutorTurn
    from app.services import job_chat, learning_tutor

    async def answer(*args, **kwargs):
        content = (
            {"answer": "PRIVATE", "evidence_ids": []}
            if workflow == "job_chat"
            else {"focus": "practice"}
        )
        return (
            200,
            None,
            json.dumps(
                {
                    "choices": [{"message": {"content": json.dumps(content)}}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 2},
                }
            ).encode(),
        )

    tracer, requests = capture
    session_id = uuid4()
    with tracer.start_as_current_span(workflow + ".turn") as span:
        span.set_attribute("careeragent.workflow", workflow)
        span.set_attribute("careeragent.session_id", str(session_id))
        if workflow == "job_chat":
            monkeypatch.setattr(job_chat, "read_chat_response", answer)
            assert asyncio.run(job_chat._ask_model(settings(), "PRIVATE")).answer == "PRIVATE"
        else:
            monkeypatch.setattr(learning_tutor, "read_chat_response", answer)
            turn = TutorTurn(text="PRIVATE", expected_seq=0)
            assert (
                asyncio.run(learning_tutor.select_focus(settings(), "PRIVATE", turn)) == "practice"
            )
    generation, root = spans(requests)
    assert generation[0].parent_span_id == root[0].span_id
    attrs = generation[1]
    assert attrs["langfuse.session.id"].startswith(workflow + "-")
    assert attrs["langfuse.session.id"] == root[1]["langfuse.session.id"]
    assert all(str(session_id).encode() not in r.content for r in requests)
    assert attrs["langfuse.trace.name"] == "careeragent." + workflow
    assert json.loads(attrs["langfuse.observation.cost_details"]) == {"total": 0.00004}
    assert all(b"PRIVATE" not in r.content for r in requests)


def test_journal_replay_marks_reused_and_does_not_record_result(capture):
    from types import SimpleNamespace

    from app.agent_engine.research_graph import ResearchFlow

    async def replay(*args, **kwargs):
        return {"ok": True}

    async def action():
        raise AssertionError("completed step should not run")

    flow = ResearchFlow(settings(), None, SimpleNamespace(request=None), replay, None)
    assert asyncio.run(
        flow.journal("planner", "plan", Reply, action, "PRIVATE", lambda r: ("", None))
    ).ok
    [(task, attrs)] = spans(capture[1])
    assert attrs["langfuse.observation.metadata.reused"] == "true"
    assert b"PRIVATE" not in task.SerializeToString()


def test_partial_score_rejection_is_observable_without_leaking_server_body(caplog):
    from app.core.langfuse import LangfuseExporter

    def receive(req):
        if req.url.path.endswith("/scores"):
            return httpx.Response(207, json={"rejected": 1, "errors": ["PRIVATE"]})
        return httpx.Response(200)

    provider = TracerProvider(shutdown_on_exit=False)
    exporter = LangfuseExporter(
        settings(), "careeragent-worker", transport=httpx.MockTransport(receive)
    )
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    try:
        with provider.get_tracer("careeragent.runtime").start_as_current_span("research.task"):
            telemetry.score("plan_valid", True)
        assert "langfuse_score_rejected" in caplog.text and "PRIVATE" not in caplog.text
    finally:
        provider.shutdown()


def test_unknown_model_attempt_can_fail_without_aborting_billing(monkeypatch, capture):
    def bad_output(request):
        return httpx.Response(
            200,
            json={
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
                "choices": [{"message": {"content": "PRIVATE"}}],
            },
        )

    with pytest.raises(ModelFailure, match="MODEL_INVALID_OUTPUT"):
        exercise_gateway(monkeypatch, bad_output)
    results = spans(capture[1])
    assert len(results) == 2
    for span, attrs in results:
        assert span.status.code == 2
        assert attrs["langfuse.observation.metadata.usage_status"] == "invalid_output"
        assert json.loads(attrs["langfuse.observation.usage_details"]) == {"input": 12, "output": 3}
        assert b"PRIVATE" not in span.SerializeToString()


def test_scores_disabled_omits_feedback_and_keeps_operational_metrics():
    from app.core.langfuse import LangfuseExporter

    sent = []

    def receive(req):
        sent.append(req)
        return httpx.Response(200)

    provider = TracerProvider(shutdown_on_exit=False)
    exporter = LangfuseExporter(
        settings(langfuse_scores_enabled=False),
        "careeragent-api",
        transport=httpx.MockTransport(receive),
    )
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    try:
        for name in ("research.feedback", "research.run"):
            with provider.get_tracer("careeragent.runtime").start_as_current_span(name):
                telemetry.score("report_helpful", True)
        assert len(sent) == 1 and spans(sent)[0][0].name == "research.run"
    finally:
        provider.shutdown()
