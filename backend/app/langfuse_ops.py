"""Run with python -m app.langfuse_ops. No setup or evaluation runs during app startup."""

import argparse
import asyncio
import json
import time
from uuid import uuid4

import httpx
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor

from app.agent_engine import research_team_prompts as team
from app.agent_engine.research_plan import PLAN_SYSTEM
from app.agent_engine.research_synthesis import SYNTHESIS_SYSTEM
from app.core import telemetry
from app.core.config import Settings
from app.core.langfuse import LangfuseExporter
from app.domain.research import RESEARCH_PROMPT_VERSION
from app.research_eval import CASES, DATASET, benchmark
from app.services.job_chat import QUICK_CHAT_SYSTEM
from app.services.learning_tutor import TUTOR_SYSTEM
from app.services.resume_ai import PROMPT

SYNTHESIS = "careeragent-synthesis"
PROMPTS = {
    "careeragent-plan": PLAN_SYSTEM,
    SYNTHESIS: SYNTHESIS_SYSTEM,
    "careeragent-supervisor": team.SUPERVISOR,
    **{
        f"careeragent-{role}": f"{team.VERSION}\n{text}\n{team.COMMON}"
        for role, text in team.ROLE_INSTRUCTIONS.items()
    },
    "careeragent-resume": PROMPT,
    "careeragent-quick-chat": QUICK_CHAT_SYSTEM,
    "careeragent-tutor": TUTOR_SYSTEM,
}
DASHBOARD = "CareerAgent · AI v1"
WIDGETS = [
    ("模型费用 USD", "observations", "totalCost", "sum", "providedModelName"),
    ("模型 Token", "observations", "totalTokens", "sum", "providedModelName"),
    ("步骤耗时 P95", "observations", "latency", "p95", "name"),
    ("布尔评分通过率", "scores-boolean", "value", "avg", "name"),
]


def check(settings: Settings, *, transport: httpx.BaseTransport | None = None) -> str:
    exporter = LangfuseExporter(settings, "careeragent-check", transport=transport)
    exporter.client.timeout = httpx.Timeout(25, connect=15)
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    try:
        with provider.get_tracer("careeragent.runtime").start_as_current_span(
            "langfuse.check", attributes={"careeragent.workflow": "evaluation"}
        ) as span:
            identifier = f"{span.get_span_context().trace_id:032x}"
        for delay in (0, 1, 2, 4, 8):
            time.sleep(delay)
            response = exporter.client.get(
                "v2/observations", params={"traceId": identifier, "limit": 1}
            )
            rows = response.raise_for_status().json()["data"]
            if any(
                item["traceId"] == identifier and item["name"] == "langfuse.check" for item in rows
            ):
                return identifier
        raise RuntimeError("No matching observation returned")
    finally:
        provider.shutdown()


def inventory(client: httpx.Client, path: str) -> dict:
    items = {}
    page = 1
    while True:
        result = client.get(path, params={"page": page, "limit": 50}).raise_for_status().json()
        items.update({item["name"]: item for item in result["data"]})
        if page >= result["meta"]["totalPages"]:
            return items
        page += 1


def setup(client: httpx.Client) -> None:
    # Never change a production label or replace an operator-edited dashboard.
    for name, text in PROMPTS.items():
        latest = client.get(
            "v2/prompts/" + name, params={"label": "careeragent-git", "resolve": "false"}
        )
        if latest.status_code != 404 and latest.raise_for_status().json()["prompt"] == text:
            continue
        client.post(
            "v2/prompts",
            json={
                "name": name,
                "type": "text",
                "prompt": text,
                "labels": ["careeragent-git"],
                "tags": ["careeragent"],
            },
        ).raise_for_status()
    dataset = client.get("v2/datasets/" + DATASET)
    if dataset.status_code == 404:
        client.post(
            "v2/datasets", json={"name": DATASET, "description": "Synthetic fixtures only"}
        ).raise_for_status()
    else:
        dataset.raise_for_status()
    for case in CASES:
        client.post("dataset-items", json=case).raise_for_status()
    if DASHBOARD in inventory(client, "unstable/dashboards"):
        return
    path = "unstable/dashboard-widgets"
    widgets = inventory(client, path)
    placements = []
    for i, (label, view, measure, agg, dimension) in enumerate(WIDGETS):
        name = DASHBOARD + " · " + label
        if name not in widgets:
            widget = {
                "name": name,
                "view": view,
                "dimensions": [{"field": dimension}],
                "metrics": [{"measure": measure, "agg": agg}],
                "filters": [],
                "chartType": "HORIZONTAL_BAR",
            }
            widgets[name] = client.post(path, json=widget).raise_for_status().json()
        placements.append(
            {
                "type": "widget",
                "id": str(uuid4()),
                "widgetId": widgets[name]["id"],
                "x": 6 * (i % 2),
                "y": 6 * (i // 2),
                "width": 6,
                "height": 6,
            }
        )
    client.post(
        "unstable/dashboards", json={"name": DASHBOARD, "definition": {"widgets": placements}}
    ).raise_for_status()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("check", help="Write and read back one synthetic diagnostic span")
    init = sub.add_parser("setup", help="Preview Git prompts, synthetic dataset and dashboard")
    init.add_argument("--apply", action="store_true")
    experiment = sub.add_parser("evaluate", help="Run bounded paid experiments on synthetic cases")
    experiment.add_argument("--allow-paid-model", action="store_true", required=True)
    experiment.add_argument("--budget-usd", type=float, required=True)
    experiment.add_argument("--judge", action="store_true")
    experiment.add_argument("--compare-version", type=int)
    args = parser.parse_args()
    if args.action == "setup" and not args.apply:
        print(
            json.dumps(
                {
                    "prompts": sorted(PROMPTS),
                    "dataset": DATASET,
                    "cases": len(CASES),
                    "dashboard": DASHBOARD,
                    "widgets": len(WIDGETS),
                },
                ensure_ascii=False,
            )
        )
        return
    try:
        settings = Settings(langfuse_enabled=True)
        if args.action == "check":
            print("verified trace_id=" + check(settings))
            return
        exporter = LangfuseExporter(settings, "careeragent-ops")
        exporter.client.timeout = httpx.Timeout(25, connect=15)
        try:
            if args.action == "setup":
                setup(exporter.client)
                print("setup complete")
                return
            variants = {RESEARCH_PROMPT_VERSION: SYNTHESIS_SYSTEM}
            if args.compare_version is not None:
                version = args.compare_version
                candidate = (
                    exporter.client.get(
                        "v2/prompts/" + SYNTHESIS, params={"version": version, "resolve": "false"}
                    )
                    .raise_for_status()
                    .json()
                )
                if candidate["type"] != "text" or candidate["version"] != version:
                    raise ValueError("Unexpected candidate")
                variants[f"langfuse-v{version}"] = candidate["prompt"]
        finally:
            exporter.shutdown()
        telemetry.configure(
            settings.model_copy(
                update={"app_env": "test", "otel_exporter_otlp_traces_endpoint": None}
            ),
            "careeragent-eval",
        )
        print(
            json.dumps(
                asyncio.run(benchmark(settings, variants, judge=args.judge, limit=args.budget_usd)),
                indent=2,
            )
        )
    except Exception as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        raise SystemExit(
            f"Langfuse {args.action} failed ({type(exc).__name__}, HTTP {status}). "
            "Check configuration, permissions and limits."
        ) from None


if __name__ == "__main__":
    main()
