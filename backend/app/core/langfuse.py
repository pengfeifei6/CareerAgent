"""Privacy boundary for the optional, independent Langfuse v4 OTLP destination."""

import json
import logging
import re
from collections.abc import Sequence
from uuid import UUID, uuid5

import httpx
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import KeyValue
from opentelemetry.proto.trace.v1.trace_pb2 import Span
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import StatusCode

from app.core.config import Settings

logger = logging.getLogger("careeragent.langfuse")
TYPES = {
    "http.request": "chain",
    "research.enqueue": "span",
    "research.run": "chain",
    "research.task": "chain",
    "research.agent": "agent",
    "research.tool": "tool",
    "research.model_call": "generation",
    "research.feedback": "event",
    "job_chat.turn": "chain",
    "learning_tutor.turn": "chain",
    "evaluation.case": "evaluator",
    "langfuse.check": "span",
}
WORKFLOWS = {
    "research",
    "resume_parse",
    "job_chat",
    "learning_tutor",
    "runtime_check",
    "evaluation",
}
SCORES = {
    "report_helpful",
    "citation_valid",
    "model_adopted",
    "plan_valid",
    "grounded_fields",
    "judge_grounded",
    "judge_relevant",
}
COUNTERS = {
    "model_attempt",
    "delivery_generation",
    "round",
    "step",
    "result_count",
    "rounds",
    "evidence_count",
    "discarded_fields",
    "http_status",
}
LABELS = {
    "workflow",
    "task_id",
    "stage",
    "agent_role",
    "case_id",
    "tool_name",
    "mode",
    "graph_version",
    "prompt_version",
    "run_status",
    "usage_status",
    "outcome",
    "error_code",
    "variant",
}
FLAGS = {"reused", "checkpoint_resumed", "followup"}
OBS = "langfuse.observation."


def field(key: str, value: object) -> KeyValue:
    item = KeyValue(key=key)
    item.value.string_value = str(value)
    return item


def allowed(span: ReadableSpan) -> bool:
    scope = span.instrumentation_scope
    if not scope or scope.name != "careeragent.runtime" or span.name not in TYPES:
        return False
    attrs = span.attributes or {}
    return span.name != "http.request" or attrs.get("careeragent.workflow") in WORKFLOWS


def project(span: ReadableSpan, environment: str) -> Span:
    """Rebuild from primitives. Never copy events, links, resource, status text or baggage."""
    ctx = span.get_span_context()
    source = span.attributes or {}
    attrs = {
        k.removeprefix("careeragent."): v for k, v in source.items() if k.startswith("careeragent.")
    }
    workflow = attrs.get("workflow")
    if workflow not in WORKFLOWS:
        workflow = "research"
    fields = {
        "langfuse.trace.name": f"careeragent.{workflow}",
        "langfuse.environment": environment,
        OBS + "type": TYPES[span.name],
    }
    for key, value in attrs.items():
        if (
            key in LABELS
            and isinstance(value, str)
            and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", value)
        ):
            fields[OBS + "metadata." + key] = value
        elif key in COUNTERS and type(value) is int and value >= 0:
            fields[OBS + "metadata." + key] = str(value)
        elif key in FLAGS and type(value) is bool:
            fields[OBS + "metadata." + key] = str(value).lower()
        elif key in {"run_id", "request_id", "session_id"} and isinstance(value, str):
            if re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", value):
                if key == "session_id":
                    # Keep related turns together without exposing the domain session UUID.
                    pseudonym = uuid5(UUID(value), f"careeragent.{environment}.{workflow}")
                    fields["langfuse.session.id"] = f"{workflow}-{pseudonym}"
                else:
                    fields["langfuse.trace.metadata." + key] = value
    if span.name == "research.model_call":
        model = attrs.get("model_id")
        if isinstance(model, str) and re.fullmatch(r"[\w./:-]{1,120}", model, re.ASCII):
            fields[OBS + "model.name"] = model
        i, o = attrs.get("input_tokens"), attrs.get("output_tokens")
        if all(type(n) is int and 0 <= n <= 10_000_000 for n in (i, o)):
            fields[OBS + "usage_details"] = json.dumps({"input": i, "output": o})
            cost = attrs.get("estimated_cost")
            if isinstance(cost, float) and 0 <= cost <= 2_000_000:
                fields[OBS + "cost_details"] = json.dumps({"total": cost})
    code = fields.get(OBS + "metadata.error_code")
    failed = span.status.status_code == StatusCode.ERROR
    if code:
        fields[OBS + "status_message"] = code
        fields[OBS + "level"] = "ERROR" if failed else "WARNING"
    result = Span(
        name=span.name,
        trace_id=ctx.trace_id.to_bytes(16, "big"),
        span_id=ctx.span_id.to_bytes(8, "big"),
        parent_span_id=span.parent.span_id.to_bytes(8, "big") if span.parent else b"",
        kind=span.kind.value + 1,
        start_time_unix_nano=span.start_time,
        end_time_unix_nano=span.end_time,
        attributes=[field(k, v) for k, v in fields.items()],
    )
    result.status.code = span.status.status_code.value
    return result


class LangfuseBatchProcessor(BatchSpanProcessor):
    def on_end(self, span: ReadableSpan) -> None:
        # Unrelated web traffic must not exhaust the limited Langfuse queue.
        if allowed(span):
            super().on_end(span)


class LangfuseExporter(SpanExporter):
    """Runs on the bounded BatchSpanProcessor thread, independent of the model client."""

    def __init__(
        self, settings: Settings, service: str, *, transport: httpx.BaseTransport | None = None
    ):
        self.service = service
        self.environment = settings.app_env
        self.scores = settings.langfuse_scores_enabled
        assert settings.langfuse_secret_key
        self.client = httpx.Client(
            base_url=settings.langfuse_base_url.rstrip("/") + "/api/public/",
            headers={
                "Authorization": "Bearer " + settings.langfuse_secret_key.get_secret_value(),
                "langfuse-project-id": settings.langfuse_project_id,
            },
            timeout=3,
            trust_env=False,
            follow_redirects=False,
            transport=transport,
        )

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        try:
            batch = ExportTraceServiceRequest()
            resource = batch.resource_spans.add()
            resource.resource.attributes.append(field("service.name", self.service))
            scope = resource.scope_spans.add()
            scope.scope.name = "careeragent.runtime"
            scores = []
            for span in spans:
                if not allowed(span) or (span.name == "research.feedback" and not self.scores):
                    continue
                item = project(span, self.environment)
                scope.spans.append(item)
                if self.scores:
                    for name in SCORES:
                        score = (span.attributes or {}).get("careeragent.score." + name)
                        if type(score) is bool:
                            trace_id = item.trace_id.hex()
                            scores.append(
                                {
                                    "id": str(uuid5(UUID(trace_id), name)),
                                    "traceId": trace_id,
                                    "name": name,
                                    "value": int(score),
                                    "dataType": "BOOLEAN",
                                    "environment": self.environment,
                                }
                            )
            if scope.spans:
                self.client.post(
                    "otel/v1/traces",
                    content=batch.SerializeToString(),
                    headers={
                        "Content-Type": "application/x-protobuf",
                        "x-langfuse-ingestion-version": "4",
                    },
                ).raise_for_status()
                if scores:
                    response = self.client.post("scores", json=scores)
                    response.raise_for_status()
                    if response.status_code == 207:
                        logger.warning("langfuse_score_rejected")
                        return SpanExportResult.FAILURE
            return SpanExportResult.SUCCESS
        except Exception as exc:
            # Never include request objects, response bodies or exception messages.
            logger.warning(
                "langfuse_export_failed error_type=%s status=%s",
                type(exc).__name__,
                getattr(getattr(exc, "response", None), "status_code", 0),
            )
            return SpanExportResult.FAILURE

    def shutdown(self) -> None:
        self.client.close()
