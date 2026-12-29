import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session, sessionmaker

from app.agent_engine.research_team_prompts import VERSION as TEAM_PROMPT_VERSION
from app.core import telemetry
from app.core.config import Settings
from app.domain.research import RESEARCH_PROMPT_VERSION, ModelFailure, RunInterrupted
from app.services import model_budget
from app.services.research import Claim

MAX_RESPONSE_BYTES = 1_048_576
PROMPT_VERSIONS = {
    "plan": "research-plan-v1",
    "decision": RESEARCH_PROMPT_VERSION,
    "delegate": TEAM_PROMPT_VERSION,
    "decide": TEAM_PROMPT_VERSION,
    "extract": "resume-extract-v2",
}


def record_usage(settings: Settings, tokens: tuple[int, int]) -> None:
    telemetry.annotate(input_tokens=tokens[0], output_tokens=tokens[1])
    if (
        settings.llm_input_usd_per_million is not None
        and settings.llm_output_usd_per_million is not None
    ):
        telemetry.annotate(estimated_cost=float(model_budget.cost(settings, *tokens)))


class ModelToolCall(BaseModel):
    id: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,47}$")
    arguments: dict

    def wire(self) -> dict:
        return {
            "id": self.id,
            "type": "function",
            "function": {
                "name": self.name,
                "arguments": json.dumps(self.arguments, ensure_ascii=False),
            },
        }


class ToolTurn(BaseModel):
    calls: list[ModelToolCall] = Field(min_length=1, max_length=4)

    @model_validator(mode="after")
    def validate_calls(self):
        if len({call.id for call in self.calls}) != len(self.calls):
            raise ValueError("Duplicate tool call id")
        if any(len(json.dumps(call.arguments, ensure_ascii=False)) > 4096 for call in self.calls):
            raise ValueError("Invalid function arguments")
        return self


def parse_tool_turn(message: dict) -> ToolTurn:
    raw = message["tool_calls"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= 4:
        raise ValueError("Invalid number of tool calls")
    calls = []
    for item in raw:
        fn = item["function"]
        if item["type"] != "function" or len(fn["arguments"]) > 4096:
            raise ValueError("Invalid function call")
        calls.append(
            ModelToolCall(id=item["id"], name=fn["name"], arguments=json.loads(fn["arguments"]))
        )
    if len({call.id for call in calls}) != len(calls):
        raise ValueError("Duplicate tool call id")
    return ToolTurn(calls=calls)


def structured_body(
    settings: Settings, system: str, context: str, output: type[BaseModel], maximum: int
) -> bytes:
    schema = output.model_json_schema()
    deepseek = urlsplit(settings.llm_api_base_url or "").hostname == "api.deepseek.com"
    body = {
        "model": settings.llm_model_id,
        "messages": [
            {
                "role": "system",
                "content": system
                + "\nReturn JSON matching this schema:\n"
                + json.dumps(schema, ensure_ascii=False),
            },
            {"role": "user", "content": context},
        ],
        "max_tokens" if deepseek else "max_completion_tokens": maximum,
        "response_format": {"type": "json_object"}
        if deepseek
        else {
            "type": "json_schema",
            "json_schema": {
                "name": "careeragent_result",
                "schema": schema,
                "strict": False,
            },
        },
    }
    if deepseek:
        body["thinking"] = {"type": "disabled"}
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()


def reservation_prompt_tokens(body: bytes) -> int:
    # Exclude JSON transport escaping of actual message text while retaining a UTF-8
    # byte bound for content, tool/schema metadata and a framing allowance.
    transport_overhead = 0
    for message in json.loads(body).get("messages", []):
        content = message.get("content")
        if isinstance(content, str):
            transport_overhead += len(json.dumps(content, ensure_ascii=False).encode()) - len(
                content.encode()
            )
    return len(body) - transport_overhead + 256


class ModelGateway:
    def __init__(self, settings: Settings, factory: sessionmaker[Session], http: httpx.AsyncClient):
        self.settings = settings
        self.factory = factory
        self.http = http

    async def structured_output[T: BaseModel](
        self,
        claim: Claim,
        task_id: str,
        call_id: str,
        *,
        system: str,
        context: str,
        output: type[T],
        max_output_tokens: int = 512,
        timeout_seconds: float | None = None,
    ) -> T:
        body = structured_body(self.settings, system, context, output, max_output_tokens)
        return await self._complete(
            claim,
            task_id,
            call_id,
            body,
            lambda msg: output.model_validate_json(msg["content"], strict=True),
            max_output_tokens,
            timeout_seconds,
        )

    async def tool_turn(
        self,
        claim: Claim,
        task_id: str,
        call_id: str,
        *,
        messages: list[dict],
        tools: list[dict],
        max_output_tokens: int = 960,
    ) -> ToolTurn:
        deepseek = urlsplit(self.settings.llm_api_base_url or "").hostname == "api.deepseek.com"
        payload = {
            "model": self.settings.llm_model_id,
            "messages": messages,
            "tools": tools,
            "tool_choice": "required",
            "max_tokens" if deepseek else "max_completion_tokens": max_output_tokens,
        }
        if deepseek:
            payload["thinking"] = {"type": "disabled"}
        # DeepSeek may return prose or incomplete native function calls despite tool_choice.
        # The existing retry slot uses a structured plan and exactly the same downstream checks.
        correction = structured_body(
            self.settings,
            "根据给定角色指令、已经收到的工具结果与工具 Schema，选择下一步工具。"
            "只输出 ToolTurn JSON；每个 call 包含唯一 id、name 和 arguments 对象。"
            "只能使用提供的工具名和合法参数，不猜测证据 ID，不输出内部推理。",
            json.dumps({"messages": messages, "tools": tools}, ensure_ascii=False),
            ToolTurn,
            max_output_tokens,
        )
        return await self._complete(
            claim,
            task_id,
            call_id,
            json.dumps(payload, ensure_ascii=False).encode(),
            parse_tool_turn,
            max_output_tokens,
            None,
            retry_body=correction,
            retry_parse=lambda msg: ToolTurn.model_validate_json(msg["content"], strict=True),
        )

    async def _complete[T: BaseModel](
        self,
        claim: Claim,
        task_id: str,
        call_id: str,
        body: bytes,
        parse: Callable[[dict], T],
        max_output_tokens: int,
        timeout_seconds: float | None,
        *,
        retry_body: bytes | None = None,
        retry_parse: Callable[[dict], T] | None = None,
    ) -> T:
        settings = self.settings
        if not settings.llm_api_base_url or not settings.llm_model_id:
            raise ModelFailure("MODEL_NOT_CONFIGURED")
        if not all(re.fullmatch(r"[\w-]{1,40}", key, re.ASCII) for key in (task_id, call_id)):
            raise ValueError("Model task and call IDs must be fixed ASCII identifiers.")
        if not 1 <= max_output_tokens <= 8192:
            raise ValueError("Invalid model output token bound.")
        if timeout_seconds is not None and not 1 <= timeout_seconds <= 120:
            raise ValueError("Invalid model timeout bound.")

        code = "MODEL_RETRY_LIMIT"
        for attempt in range(1, settings.llm_max_attempts + 1):
            if attempt > 1 and retry_body is not None and retry_parse is not None:
                body, parse = retry_body, retry_parse
            prompt_limit = reservation_prompt_tokens(body)
            key = f"{claim.run_id}:{task_id}:{call_id}:{attempt}"

            def reserve(request_key: str, prompt_limit=prompt_limit) -> UUID | None:
                with self.factory() as db:
                    return model_budget.reserve(
                        db, settings, claim, task_id, request_key, prompt_limit, max_output_tokens
                    )

            identifier = await asyncio.to_thread(reserve, key)
            if identifier is None:
                continue
            with telemetry.observation(
                "research.model_call",
                run_id=claim.run_id,
                task_id=task_id,
                model_attempt=attempt,
                model_id=settings.llm_model_id,
                prompt_version=PROMPT_VERSIONS.get(call_id),
                mode="structured_tool_retry" if attempt > 1 and retry_body is not None else None,
            ):
                result, code = await self._attempt(claim, identifier, body, parse, timeout_seconds)
                if code:
                    telemetry.failure(code)
                else:
                    telemetry.annotate(outcome="completed")
            if result is not None:
                return result
            if attempt < settings.llm_max_attempts:
                await asyncio.sleep(min(0.25 * attempt, 1))
        raise ModelFailure(code)

    async def _settle(
        self,
        identifier: UUID,
        status: str,
        tokens: tuple[int, int] | None = None,
        provider_id: str | None = None,
    ) -> None:
        def commit() -> bool:
            with self.factory() as db:
                return model_budget.settle(
                    db, self.settings, identifier, status, tokens, provider_id
                )

        telemetry.annotate(usage_status=status)
        if tokens is not None:
            record_usage(self.settings, tokens)
        if await asyncio.to_thread(commit):
            raise ModelFailure("MODEL_BUDGET_EXCEEDED")

    async def _attempt[T: BaseModel](
        self,
        claim: Claim,
        identifier: UUID,
        body: bytes,
        parse: Callable[[dict], T],
        timeout_seconds: float | None = None,
    ) -> tuple[T | None, str]:
        settings = self.settings
        deadline = (claim.deadline - datetime.now(UTC)).total_seconds()
        if deadline <= 0:
            await self._settle(identifier, "rejected", (0, 0))
            raise RunInterrupted()
        try:
            async with asyncio.timeout(
                min(deadline, timeout_seconds or settings.llm_timeout_seconds)
            ):
                status, provider_id, payload = await read_chat_response(
                    settings, self.http, body, timeout_seconds=timeout_seconds
                )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            await self._settle(identifier, "rejected", (0, 0))
            return None, "MODEL_UNAVAILABLE"
        except (TimeoutError, httpx.TimeoutException) as exc:
            await self._settle(identifier, "unknown")
            raise ModelFailure("MODEL_TIMEOUT") from exc
        except (httpx.HTTPError, ValueError) as exc:
            await self._settle(identifier, "unknown")
            raise ModelFailure("MODEL_RESPONSE_UNAVAILABLE") from exc

        telemetry.annotate(http_status=status)
        if status == 429:
            await self._settle(identifier, "rejected", (0, 0), provider_id)
            return None, "MODEL_RATE_LIMITED"
        if not 200 <= status < 300:
            if status in (400, 401, 403, 404, 422):
                await self._settle(identifier, "rejected", (0, 0), provider_id)
            else:
                await self._settle(identifier, "unknown", provider_id=provider_id)
            raise ModelFailure("MODEL_PROVIDER_ERROR")

        try:
            data = json.loads(payload)
            usage = data["usage"]
            counts = (usage["prompt_tokens"], usage["completion_tokens"])
            if any(type(count) is not int or not 0 <= count <= 10_000_000 for count in counts):
                raise ValueError("Invalid provider token usage")
        except (ValueError, KeyError, TypeError) as exc:
            await self._settle(identifier, "unknown", provider_id=provider_id)
            raise ModelFailure("MODEL_USAGE_UNAVAILABLE") from exc
        try:
            message = data["choices"][0]["message"]
            if message.get("refusal"):
                await self._settle(identifier, "refused", counts, provider_id)
                raise ModelFailure("MODEL_REFUSED")
            result = parse(message)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            await self._settle(identifier, "invalid_output", counts, provider_id)
            return None, "MODEL_INVALID_OUTPUT"
        await self._settle(identifier, "completed", counts, provider_id)
        return result, ""


async def observe_turn[T: BaseModel](
    settings: Settings,
    prompt_version: str,
    output: type[T],
    request: Awaitable[tuple[int, str | None, bytes]],
    timeout: float,
) -> T:
    """Measure synchronous chat features without fabricating a research run or billing record."""
    with telemetry.observation(
        "research.model_call",
        model_id=settings.llm_model_id,
        model_attempt=1,
        prompt_version=prompt_version,
    ):
        try:
            async with asyncio.timeout(timeout):
                status, _, payload = await request
        except (httpx.TimeoutException, TimeoutError):
            telemetry.failure("MODEL_TIMEOUT")
            raise
        except (httpx.HTTPError, ValueError):
            telemetry.failure("MODEL_RESPONSE_UNAVAILABLE")
            raise
        telemetry.annotate(http_status=status)
        if status != 200:
            telemetry.failure("MODEL_RATE_LIMITED" if status == 429 else "MODEL_PROVIDER_ERROR")
            raise ValueError("Chat provider unavailable")
        try:
            data = json.loads(payload)
            usage = data.get("usage") if isinstance(data, dict) else None
            if isinstance(usage, dict):
                counts = (usage.get("prompt_tokens"), usage.get("completion_tokens"))
                if all(type(n) is int and 0 <= n <= 10_000_000 for n in counts):
                    record_usage(settings, counts)
            result = output.model_validate_json(
                data["choices"][0]["message"]["content"], strict=True
            )
        except (KeyError, IndexError, ValueError, TypeError):
            telemetry.failure("MODEL_INVALID_OUTPUT")
            raise
        telemetry.annotate(outcome="completed")
        return result


async def read_chat_response(
    settings: Settings,
    http: httpx.AsyncClient,
    body: bytes,
    *,
    timeout_seconds: float | None = None,
) -> tuple[int, str | None, bytes]:
    assert settings.llm_api_base_url is not None
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if settings.llm_api_key:
        headers["Authorization"] = f"Bearer {settings.llm_api_key.get_secret_value()}"
    url = settings.llm_api_base_url.rstrip("/") + "/chat/completions"
    async with http.stream(
        "POST",
        url,
        content=body,
        headers=headers,
        follow_redirects=False,
        timeout=timeout_seconds or settings.llm_timeout_seconds,
    ) as response:
        request_id = response.headers.get("x-request-id", "")
        provider_id = request_id if re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", request_id) else None
        if not response.is_success:
            return response.status_code, provider_id, b""
        payload = bytearray()
        async for chunk in response.aiter_bytes():
            if len(payload) + len(chunk) > MAX_RESPONSE_BYTES:
                raise ValueError("Provider response exceeds byte limit")
            payload.extend(chunk)
        return response.status_code, provider_id, bytes(payload)
