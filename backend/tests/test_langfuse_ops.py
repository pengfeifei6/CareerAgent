import asyncio
import json
from uuid import UUID

import httpx
import pytest
from test_langfuse import settings


def test_setup_repeats_without_overwriting_existing_resources():
    from app.langfuse_ops import setup

    resources = {}
    dashboards = []
    widgets = []
    prompts = {}
    items = {}

    def handle(request):
        path = request.url.path.removeprefix("/api/public/")
        if request.method == "GET":
            if path.startswith("v2/prompts/"):
                return (
                    httpx.Response(200, json=prompts[path[11:]])
                    if path[11:] in prompts
                    else httpx.Response(404)
                )
            if path.startswith("v2/datasets/"):
                return httpx.Response(200 if "v2/datasets" in resources else 404, json={})
            return httpx.Response(
                200,
                json={
                    "data": widgets if path.endswith("widgets") else dashboards,
                    "meta": {"totalPages": 1},
                },
            )
        data = json.loads(request.content)
        resources[path] = resources.get(path, 0) + 1
        if path == "v2/prompts":
            assert data["labels"] == ["careeragent-git"]
            prompts[data["name"]] = data
        if path == "dataset-items":
            items[data["id"]] = data
        if path == "unstable/dashboard-widgets":
            data["id"] = str(len(widgets))
            widgets.append(data)
        if path == "unstable/dashboards":
            dashboards.append(data)
        return httpx.Response(200, json=data)

    with httpx.Client(
        base_url="https://lf.example/api/public/", transport=httpx.MockTransport(handle)
    ) as client:
        setup(client)
        setup(client)
    assert len(dashboards) == 1
    assert len(dashboards[0]["definition"]["widgets"]) == len(widgets) >= 4
    assert resources["v2/datasets"] == 1
    assert resources["v2/prompts"] == len(prompts) >= 5
    assert len(items) >= 3
    assert all(item["metadata"]["synthetic"] for item in items.values())


def test_smoke_requires_readback_from_the_exported_trace():
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    from app.langfuse_ops import check

    trace_ids = []

    def handle(req):
        if req.url.path.endswith("/otel/v1/traces"):
            batch = ExportTraceServiceRequest.FromString(req.content)
            trace_ids.append(batch.resource_spans[0].scope_spans[0].spans[0].trace_id.hex())
            return httpx.Response(200)
        assert req.url.path.endswith("/v2/observations")
        return httpx.Response(
            200, json={"data": [{"name": "langfuse.check", "traceId": req.url.params["traceId"]}]}
        )

    assert check(settings(), transport=httpx.MockTransport(handle)) == trace_ids[0]


def test_offline_regression_distinguishes_foreign_evidence():
    from app.research_eval import CASES, assess

    sample = CASES[0]
    ids = [sample["input"]["jobs"][0]["evidence"][0]["id"]]
    answer = {"answer": {"text": "只使用本次证据。", "evidence_ids": ids}}
    assert assess(sample, answer)
    answer["answer"]["evidence_ids"] = [str(UUID(int=99))]
    assert not assess(sample, answer)
    assert not assess(sample, {})


def test_benchmark_rejects_excessive_budget_before_request():
    from app.research_eval import benchmark

    with pytest.raises(ValueError, match="budget"):
        asyncio.run(benchmark(settings(), {"git": "prompt"}, judge=False, limit=0))


def test_candidate_and_judge_only_see_synthetic_inputs():
    from app.research_eval import CASES, benchmark

    def reply(request):
        body = json.loads(request.content)
        payload = json.loads(body["messages"][1]["content"])
        if "jobs" in payload:
            answer = {
                "answer": {
                    "text": "根据岗位样本做出建议。",
                    "evidence_ids": [payload["jobs"][0]["evidence"][0]["id"]],
                }
            }
        else:
            assert payload["sample"] in [case["input"] for case in CASES]
            answer = {"grounded": True, "relevant": False}
        return httpx.Response(
            200,
            json={
                "usage": {"prompt_tokens": 123, "completion_tokens": 34},
                "choices": [{"message": {"content": json.dumps(answer)}}],
            },
        )

    result = asyncio.run(
        benchmark(
            settings(),
            {"git": "prompt", "candidate": "new prompt"},
            judge=True,
            limit=2,
            transport=httpx.MockTransport(reply),
        )
    )
    assert set(result) == {"git", "candidate"}
    for row in result.values():
        assert row["cases"] == len(CASES) == row["valid"] == row["grounded"]
        assert row["relevant"] == 0 and row["judged"] == len(CASES)
