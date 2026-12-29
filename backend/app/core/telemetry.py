from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from app.core.config import Settings
from app.domain.research import ModelFailure, RunInterrupted

tracer = trace.get_tracer("careeragent.runtime")
propagator = TraceContextTextMapPropagator()


def configure(settings: Settings, service: str) -> None:
    provider = TracerProvider(resource=Resource.create({"service.name": service}))
    if endpoint := settings.otel_exporter_otlp_traces_endpoint:
        provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, timeout=3))
        )
    if settings.langfuse_enabled:
        from app.core.langfuse import LangfuseBatchProcessor, LangfuseExporter

        provider.add_span_processor(
            LangfuseBatchProcessor(
                LangfuseExporter(settings, service),
                max_queue_size=1024,
                max_export_batch_size=64,
                schedule_delay_millis=2000,
            )
        )
    trace.set_tracer_provider(provider)


def current_traceparent() -> str | None:
    carrier: dict[str, str] = {}
    propagator.inject(carrier)
    return carrier.get("traceparent")


def trace_context(parent: str | None) -> Context:
    return propagator.extract({"traceparent": parent}) if parent else Context()


def annotate(**metadata: str | int | float | UUID | None) -> None:
    span = trace.get_current_span()
    for key, value in metadata.items():
        if value is not None:
            span.set_attribute(
                "careeragent." + key, str(value) if isinstance(value, UUID) else value
            )


def score(name: str, value: bool) -> None:
    annotate(**{"score." + name: value})


def failure(code: str) -> None:
    annotate(error_code=code, outcome="error")
    trace.get_current_span().set_status(trace.StatusCode.ERROR)


@contextmanager
def observation(name: str, **metadata: str | int | UUID | None) -> Iterator[trace.Span]:
    # Child spans inherit only controlled grouping labels from this process.
    current = getattr(trace.get_current_span(), "attributes", None) or {}
    inherited = {
        k: current[k]
        for k in (
            "careeragent.workflow",
            "careeragent.run_id",
            "careeragent.request_id",
            "careeragent.agent_role",
            "careeragent.round",
            "careeragent.graph_version",
            "careeragent.session_id",
            "careeragent.variant",
            "careeragent.case_id",
        )
        if k in current
    }
    with tracer.start_as_current_span(
        name, attributes=inherited, record_exception=False, set_status_on_exception=False
    ) as span:
        annotate(**metadata)
        try:
            yield span
        except ModelFailure as exc:
            failure(exc.code)
            raise
        except RunInterrupted:
            failure("RUN_INTERRUPTED")
            raise
        except Exception:
            if span.is_recording() and span.status.status_code != trace.StatusCode.ERROR:
                failure("STEP_FAILED")
            raise


def report_feedback(parent: str | None, helpful: bool) -> None:
    context = trace_context(parent)
    if not trace.get_current_span(context).get_span_context().is_valid:
        return
    with tracer.start_as_current_span(
        "research.feedback", context=context, record_exception=False, set_status_on_exception=False
    ):
        annotate(workflow="research")
        score("report_helpful", helpful)
