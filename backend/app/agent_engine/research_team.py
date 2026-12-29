"""A bounded supervisor and isolated tool-calling specialists in the research graph."""

import asyncio
import json
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.agent_engine import research_team_prompts as prompts
from app.agent_engine.research_tools import PinnedJobs
from app.api.research_contracts import (
    AgentCollaboration,
    AgentMessage,
    ResearchRequest,
    SnapshotRef,
    WebResearchSource,
)
from app.core import telemetry
from app.core.config import Settings
from app.domain.research import ModelFailure, ModelReservationDenied, ResearchFailure
from app.domain.research_skills import RESEARCH_SKILL_PATTERNS
from app.integrations.llm_gateway import ModelToolCall, ToolTurn
from app.services import research
from app.services import research_materials as materials

if TYPE_CHECKING:
    from app.agent_engine.research_graph import ResearchFlow

type Role = Literal["discovery", "analysis", "matching", "observer"]
type Recipient = Literal["supervisor", "discovery", "analysis", "matching", "observer"]
type Goal = Annotated[str, Field(min_length=1, max_length=250)]
DOMAIN_TOOLS = {
    "discovery": "job_search",
    "analysis": "job_evidence_stats",
    "matching": "match_jobs",
    "observer": "verify_sources",
}
BUDGET_ERRORS = {"MODEL_BUDGET_EXCEEDED", "RESEARCH_TOOL_BUDGET_EXCEEDED"}


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Assignment(Arguments):
    role: Role
    goal: Goal


class Delegation(Arguments):
    assignments: list[Assignment] = Field(max_length=4)


class Publish(Arguments):
    recipient: Recipient
    summary: str = Field(min_length=1, max_length=220)
    evidence_ids: list[Annotated[str, Field(max_length=100)]] = Field(max_length=4)


class Search(Arguments):
    query: str = Field(min_length=1, max_length=200)
    limit: int = Field(default=3, ge=1, le=5)


class Fetch(Arguments):
    url: str = Field(min_length=1, max_length=2048)


class JobSearch(Arguments):
    keyword_index: int = Field(default=0, ge=0, le=2)


class ToolReceipt(BaseModel):
    """The provider sees only observation. Private domain results stay in canonical tasks."""

    observation: dict
    completed: bool = False
    refs: list[SnapshotRef] = Field(default_factory=list)
    message: AgentMessage | None = None
    sources: list[WebResearchSource] = Field(default_factory=list, max_length=5)
    limitation: str | None = None
    sample_index: int | None = None


class TeamResult(BaseModel):
    collaboration: AgentCollaboration = Field(default_factory=AgentCollaboration)
    web_sources: list[WebResearchSource] = Field(default_factory=list)
    sample_index: int = 0


def team_enabled(request: ResearchRequest, settings: Settings) -> bool:
    return bool(
        request.allow_agent_reasoning
        and request.allow_external_model
        and settings.llm_api_base_url
        and settings.llm_model_id
    )


def as_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def tool_specs(
    names: list[str],
    keyword_indices: list[int] | None = None,
    citations: set[str] | None = None,
    recipients: set[str] | None = None,
) -> list[dict]:
    schemas = {
        "send_message": Publish,
        "web_search": Search,
        "web_fetch": Fetch,
        "job_search": JobSearch,
    }
    descriptions = {
        "send_message": "给团队角色发送引用结论或补查请求。",
        "finish_task": "结束本次分配。",
        "job_search": "检索本次授权范围内的岗位并固定快照。",
        "job_evidence_stats": "读取本次固定快照的原文证据。",
        "match_jobs": "在本站比对个人档案，仅返回完成状态。",
        "verify_sources": "核验固定快照和本次证据缺口。",
        "web_search": "选用 public_queries 中的公开检索词。",
        "web_fetch": "抓取本次在线检索实际返回的 URL。",
    }
    specs = [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": descriptions[name],
                "parameters": schemas.get(name, Arguments).model_json_schema(),
            },
        }
        for name in names
    ]
    if keyword_indices is not None:
        for spec in specs:
            function = spec["function"]
            if function["name"] == "job_search":
                function["parameters"]["properties"]["keyword_index"] = {
                    "type": "integer",
                    "enum": keyword_indices,
                    "default": 0,
                }
    for spec in specs:
        function = spec["function"]
        if function["name"] == "send_message":
            properties = function["parameters"]["properties"]
            if citations is not None:
                IDs = properties["evidence_ids"]
                if citations:
                    IDs["items"] = {"type": "string", "enum": sorted(citations)}
                else:
                    IDs["maxItems"] = 0
            if recipients is not None:
                properties["recipient"]["enum"] = sorted(recipients)
    return specs


class ResearchTeam:
    def __init__(self, flow: "ResearchFlow", scope: materials.SearchScope):
        self.flow = flow
        self.scope = scope
        self.completed: set[str] = set()
        self.refs: list[SnapshotRef] = []
        self.sample_index = 0
        self.searched_indices: set[int] = set()
        self.evidence: dict[str, str] = {}
        self.online: dict[str, WebResearchSource] = {}
        self.result = TeamResult()
        self.collaboration = self.result.collaboration
        self.required = {"discovery", "analysis", "observer"}
        if flow.request.include_profile:
            self.required.add("matching")
        self.web = bool(flow.request.allow_web_access and flow.settings.mcp_web_url)
        if flow.request.allow_web_access and not self.web:
            self.collaboration.limitations.append("当前环境未配置 MCP 在线研究服务。")

    async def record(self, key, schema, action, message):
        return await self.flow.journal(
            key,
            "analysis",
            schema,
            action,
            message,
            lambda result: (
                "检索参数超出授权范围，已返回合法索引供 Agent 纠正。"
                if isinstance(result, ToolReceipt)
                and result.observation.get("error") == "TEAM_QUERY_DENIED"
                else "消息引用或接收者无效，已返回允许范围供 Agent 纠正。"
                if isinstance(result, ToolReceipt)
                and result.observation.get("error") == "TEAM_INVALID_MESSAGE"
                else message,
                None,
            ),
        )

    def public_queries(self) -> list[str]:
        # Compose only from known public vocabulary. Never interpolate free-form questions,
        # profile data, model-supplied prose, or extracts from private imports into a query.
        question = self.flow.request.question.casefold()
        topics = [
            word for group in materials.TOPICS for word in group if word.casefold() in question
        ]
        skills = [
            name
            for name, pattern in RESEARCH_SKILL_PATTERNS.items()
            if pattern.search(question) or any(pattern.search(x) for x in self.evidence.values())
        ]
        companies = [
            company for company in materials.EMPLOYER_ALIASES if company in self.scope.companies
        ]
        return list(
            dict.fromkeys(
                [
                    f"{company} {topic} 招聘"
                    for company in companies
                    for topic in (topics[:2] or ["技术"])
                ]
                + [f"{term} 岗位要求" for term in (topics + skills)[:8]]
            )
        ) or ["软件工程师 岗位要求"]

    def ready_roles(self) -> set[str]:
        ready = set()
        if "discovery" not in self.completed or set(self.keyword_indices()) - self.searched_indices:
            ready.add("discovery")
        if "discovery" in self.completed:
            ready |= self.required & {"analysis", "matching"}
        if "analysis" in self.completed:
            ready.add("observer")
        return ready

    def keyword_indices(self) -> list[int]:
        return [
            index
            for index in range(len(self.scope.keywords))
            if index <= self.flow.settings.research_max_replans
            and (not self.flow.request.job_ids or index == 0)
        ]

    def context(self, role: str) -> dict:
        messages = [
            m.model_dump()
            for m in self.collaboration.messages
            if role == "supervisor" or m.recipient in {role, "supervisor"}
        ]
        return {
            "question": self.flow.request.question[:1200],
            "required": sorted(self.required),
            "completed": sorted(self.completed),
            "allowed_roles": sorted(self.ready_roles()),
            "parallelism": self.flow.settings.research_task_parallelism,
            "sample_index": self.sample_index,
            "searched_keyword_indices": sorted(self.searched_indices),
            "pending_roles": sorted(self.required - self.completed),
            "allowed_keyword_indices": [
                {"index": index, "keyword": keyword}
                for index, keyword in enumerate(self.scope.keywords)
                if index in self.keyword_indices()
            ],
            "messages": messages[-4:],
            "evidence": [{"id": key, "excerpt": val[:160]} for key, val in self.evidence.items()][
                :4
            ],
            "web_sources": [
                {"id": s.id, "url": s.url, "excerpt": s.excerpt[:160]}
                for s in list(self.online.values())[-4:]
            ],
        }

    async def delegate(self, round_id: int) -> Delegation:
        key = f"tm_{round_id}_supervisor"

        async def decide() -> Delegation:
            await self.flow.check_team_sources(self.refs)
            return await self.flow.gateway.structured_output(
                self.flow.claim,
                key,
                "delegate",
                system=prompts.SUPERVISOR,
                context=as_json(self.context("supervisor")),
                output=Delegation,
                max_output_tokens=400,
            )

        result = await self.record(key, Delegation, decide, "主管分配本轮研究任务。")
        return self.schedule(result)

    def schedule(self, proposed: Delegation) -> Delegation:
        """Apply dependencies and concurrency limits before any role can execute."""
        if not proposed.assignments:
            return proposed
        if any(assignment.role not in self.required for assignment in proposed.assignments):
            raise ModelFailure("TEAM_INVALID_DELEGATION")
        ready = self.ready_roles()
        pending = ready - self.completed
        chosen = {}
        for assignment in proposed.assignments:
            if assignment.role in ready:
                chosen.setdefault(assignment.role, assignment)
        if "discovery" in chosen or "discovery" in pending:
            # A new sample may invalidate all prior analysis. Run its writer alone.
            batch = [
                chosen.get("discovery") or Assignment(role="discovery", goal="检索授权岗位快照")
            ]
        else:
            # Prefer unfinished work, then fill unused capacity with dependency-ready roles.
            for role in ("analysis", "matching", "observer"):
                if role in pending and role not in chosen:
                    chosen[role] = Assignment(role=role, goal="完成本次授权范围内的职责并汇报结果")
            ordered = sorted(chosen.values(), key=lambda assignment: assignment.role not in pending)
            batch = ordered[: self.flow.settings.research_task_parallelism]
        scheduled = Delegation(assignments=batch)
        if scheduled != proposed:
            telemetry.annotate(outcome="delegation_adjusted")
            note = "主管任务分配已按岗位快照依赖与并行限制安全调整。"
            if note not in self.collaboration.limitations:
                self.collaboration.limitations.append(note)
        return scheduled

    async def domain(self, role: Role, keyword_index: int | None = None) -> ToolReceipt:
        index = self.sample_index if keyword_index is None else keyword_index
        if role == "observer":
            await self.flow.db(
                research.reserve_tool, self.flow.claim, self.flow.settings.research_max_tool_calls
            )
            state = await self.flow.observe({"round": index, "ready": False, "followup": False})
            return ToolReceipt(
                observation={"verified": True, "followup": state["followup"]},
                completed=not state["followup"],
            )
        result = await self.flow.domain_result(role, index, self.scope)
        if isinstance(result, PinnedJobs):
            return ToolReceipt(
                observation={"snapshot_count": len(result.refs)},
                refs=result.refs,
                completed=bool(result.refs),
                sample_index=index,
            )
        if isinstance(result, materials.EvidenceAnalysis):
            rows = [
                {"id": str(e.id), "field": e.field, "excerpt": e.excerpt[:160]}
                for e in result.evidence[:4]
            ]
            return ToolReceipt(observation={"evidence": rows}, completed=bool(rows))
        return ToolReceipt(observation={"local_matching": "completed"}, completed=True)

    async def external(self, name: str, arguments: dict, urls: set[str]) -> ToolReceipt:
        from app.integrations.mcp_web import call_web_tool

        if name == "web_search":
            parsed = Search.model_validate(arguments)
            if parsed.query not in self.public_queries():
                raise ModelFailure("TEAM_QUERY_DENIED")
        else:
            parsed = Fetch.model_validate(arguments)
            if parsed.url not in urls:
                raise ModelFailure("TEAM_URL_DENIED")
        try:
            data = await call_web_tool(self.flow.settings, name, parsed.model_dump())
            sources = [WebResearchSource.model_validate(item) for item in data["sources"]]
        except ResearchFailure as exc:
            if exc.code in BUDGET_ERRORS:
                raise
            return ToolReceipt(
                observation={"error": "web_unavailable"},
                limitation="在线工具不可用，本次查询未产生可引用资料。",
            )
        except (RuntimeError, ValueError, TimeoutError, KeyError) as exc:
            # A failed external lookup is an observation. No peer can invent a replacement source.
            if isinstance(exc, ModelFailure):
                raise
            return ToolReceipt(
                observation={"error": "web_unavailable"},
                limitation="在线工具不可用，本次查询未产生可引用资料。",
            )
        return ToolReceipt(
            observation={
                "sources": [{"id": s.id, "url": s.url, "excerpt": s.excerpt[:500]} for s in sources]
            },
            sources=sources,
        )

    async def dispatch(
        self, role: Role, call: ModelToolCall, names: list[str], citations: set[str], urls: set[str]
    ) -> ToolReceipt:
        if call.name not in names:
            raise ModelFailure("TEAM_TOOL_DENIED")
        if call.name == DOMAIN_TOOLS[role]:
            if role == "discovery":
                query = JobSearch.model_validate(call.arguments)
                if query.keyword_index not in self.keyword_indices():
                    raise ModelFailure("TEAM_QUERY_DENIED")
                return await self.domain(role, query.keyword_index)
            Arguments.model_validate(call.arguments)
            return await self.domain(role)
        await self.flow.db(
            research.reserve_tool, self.flow.claim, self.flow.settings.research_max_tool_calls
        )
        if call.name.startswith("web_"):
            return await self.external(call.name, call.arguments, urls)
        if call.name == "send_message":
            data = Publish.model_validate(call.arguments)
            if (
                data.recipient != "supervisor"
                and data.recipient not in self.required
                or not set(data.evidence_ids) <= citations
            ):
                raise ModelFailure("TEAM_INVALID_MESSAGE")
            message = AgentMessage(sender=role, **data.model_dump())
            return ToolReceipt(observation={"delivered": data.recipient}, message=message)
        Arguments.model_validate(call.arguments)
        return ToolReceipt(observation={"finished": True})

    async def specialist(self, round_id: int, assignment: Assignment) -> list[ToolReceipt]:
        with telemetry.observation("research.agent", agent_role=assignment.role, round=round_id):
            return await self._specialist(round_id, assignment)

    async def _specialist(self, round_id: int, assignment: Assignment) -> list[ToolReceipt]:
        role = assignment.role
        ctx = self.context(role)
        names = [DOMAIN_TOOLS[role], "send_message", "finish_task"]
        if self.web and role in {"discovery", "observer"}:
            names.extend(["web_search", "web_fetch"])
            ctx["public_queries"] = self.public_queries()
        messages = [
            {
                "role": "system",
                "content": (
                    f"{prompts.VERSION}\n{prompts.ROLE_INSTRUCTIONS[role]}\n{prompts.COMMON}"
                ),
            },
            {"role": "user", "content": as_json({"goal": assignment.goal, **ctx})},
        ]
        # Each specialist can cite only records shown to it, including this turn's tool results.
        citations = {row["id"] for row in [*ctx["evidence"], *ctx["web_sources"]]}
        urls = {row["url"] for row in ctx["web_sources"]}
        receipts = []
        denied_calls: dict[str, int] = {}
        for step in range(self.flow.settings.research_agent_max_steps):
            key = f"tm_{round_id}_{role}_{step}"

            async def decide(key=key) -> ToolTurn:
                await self.flow.check_team_sources(self.refs)
                return await self.flow.gateway.tool_turn(
                    self.flow.claim,
                    key,
                    "decide",
                    messages=messages,
                    tools=tool_specs(
                        names, self.keyword_indices(), citations, self.required | {"supervisor"}
                    ),
                )

            turn = await self.record(key, ToolTurn, decide, f"{role} 选择研究工具。")
            messages.append(
                {"role": "assistant", "content": None, "tool_calls": [c.wire() for c in turn.calls]}
            )
            finished = False
            for index, call in enumerate(turn.calls):

                async def execute_call(call=call, step=step) -> ToolReceipt:
                    # Domain tools emit their own span at the point of execution.
                    if call.name == "job_search" and role == "discovery":
                        try:
                            return await self.dispatch(role, call, names, citations, urls)
                        except (ModelFailure, ValidationError) as exc:
                            if isinstance(exc, ModelFailure) and exc.code != "TEAM_QUERY_DENIED":
                                raise
                            # Persist the safe rejection so replay never repeats a rejected call.
                            telemetry.failure("TEAM_QUERY_DENIED")
                            return ToolReceipt(
                                observation={
                                    "error": "TEAM_QUERY_DENIED",
                                    "allowed_keyword_indices": self.keyword_indices(),
                                },
                            )
                    if call.name == DOMAIN_TOOLS[role] and role != "observer":
                        return await self.dispatch(role, call, names, citations, urls)
                    with telemetry.observation(
                        "research.tool",
                        step=step,
                        tool_name=call.name if call.name in names else "denied",
                    ):
                        try:
                            receipt = await self.dispatch(role, call, names, citations, urls)
                        except (ModelFailure, ValidationError) as exc:
                            if call.name != "send_message" or (
                                isinstance(exc, ModelFailure) and exc.code != "TEAM_INVALID_MESSAGE"
                            ):
                                raise
                            telemetry.failure("TEAM_INVALID_MESSAGE")
                            return ToolReceipt(
                                observation={
                                    "error": "TEAM_INVALID_MESSAGE",
                                    "allowed_evidence_ids": sorted(citations),
                                    "allowed_recipients": sorted(self.required | {"supervisor"}),
                                }
                            )
                        if receipt.observation.get("error") == "web_unavailable":
                            telemetry.failure("MCP_UNAVAILABLE")
                        return receipt

                receipt = await self.record(
                    f"{key}_t{index}", ToolReceipt, execute_call, f"{role} 执行受控工具。"
                )
                receipts.append(receipt)
                code = receipt.observation.get("error")
                if code in {"TEAM_QUERY_DENIED", "TEAM_INVALID_MESSAGE"}:
                    denied_calls[code] = denied_calls.get(code, 0) + 1
                    if (
                        denied_calls[code] > 1
                        or step + 1 >= self.flow.settings.research_agent_max_steps
                    ):
                        raise ModelFailure(code)
                citations.update(e["id"] for e in receipt.observation.get("evidence", []))
                citations.update(s.id for s in receipt.sources)
                urls.update(s.url for s in receipt.sources)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": as_json(receipt.observation),
                    }
                )
                finished |= call.name == "finish_task"
            # Give one correction within the existing step budget even if finish_task
            # was submitted in the same turn as a denied query.
            rejected = any(
                r.observation.get("error") in {"TEAM_QUERY_DENIED", "TEAM_INVALID_MESSAGE"}
                for r in receipts[-len(turn.calls) :]
            )
            completed = any(r.completed for r in receipts)
            reported = any(
                r.message
                and (
                    role != "observer"
                    or (r.message.recipient == "supervisor" and r.message.evidence_ids)
                )
                for r in receipts
            )
            if not rejected and (finished or (completed and reported)):
                break
        return receipts

    def absorb(self, role: Role, receipts: list[ToolReceipt]) -> None:
        for receipt in receipts:
            if receipt.sample_index is not None:
                self.searched_indices.add(receipt.sample_index)
            if receipt.sample_index is not None and receipt.sample_index != self.sample_index:
                self.sample_index = receipt.sample_index
                self.result.sample_index = receipt.sample_index
                self.completed.clear()
                self.evidence.clear()
                self.refs = []
            if role == "observer" and receipt.observation.get("followup") is True:
                self.completed.discard(role)
            if receipt.completed:
                self.completed.add(role)
            if receipt.refs:
                self.refs = receipt.refs
            for e in receipt.observation.get("evidence", []):
                self.evidence[e["id"]] = e["excerpt"]
            for source in receipt.sources:
                self.online[source.id] = source
            if receipt.message:
                if len(self.collaboration.messages) >= 100:
                    raise ModelFailure("TEAM_MESSAGE_LIMIT")
                self.collaboration.messages.append(receipt.message)
            if receipt.limitation and receipt.limitation not in self.collaboration.limitations:
                self.collaboration.limitations.append(receipt.limitation)

    async def run(self) -> TeamResult:
        self.collaboration.mode = "fallback"
        try:
            for round_id in range(1, self.flow.settings.research_team_max_rounds + 1):
                self.collaboration.rounds = round_id
                with telemetry.observation(
                    "research.agent", agent_role="supervisor", round=round_id
                ):
                    decision = await self.delegate(round_id)
                if not decision.assignments:
                    break
                batch = await asyncio.gather(
                    *(self.specialist(round_id, a) for a in decision.assignments),
                    return_exceptions=True,
                )
                # A sibling's recoverable failure must not mask loss of lease or a budget error.
                for res in batch:
                    if isinstance(res, BaseException) and (
                        not isinstance(res, (ValidationError, ModelFailure))
                        or isinstance(res, ModelFailure)
                        and res.code in BUDGET_ERRORS
                        and not isinstance(res, ModelReservationDenied)
                    ):
                        raise res
                for assignment, res in zip(decision.assignments, batch, strict=True):
                    if isinstance(res, BaseException):
                        raise res
                    self.absorb(assignment.role, res)
                if self.required <= self.completed and any(
                    m.recipient == "supervisor"
                    and m.evidence_ids
                    and set(m.evidence_ids) <= (self.evidence.keys() | self.online.keys())
                    for m in self.collaboration.messages
                ):
                    # Peer notifications are not unresolved evidence gaps. The observer's
                    # verified followup decision gates completion through self.completed.
                    self.collaboration.mode = "autonomous"
                    break
            if self.collaboration.mode != "autonomous":
                self.collaboration.limitations.append(
                    "团队在调度上限内未完成证据核查或协作结论，已由本地流程完成研究。"
                )
        except (ModelFailure, ValidationError) as exc:
            if (
                isinstance(exc, ModelFailure)
                and exc.code in BUDGET_ERRORS
                and not isinstance(exc, ModelReservationDenied)
            ):
                raise
            if isinstance(exc, ResearchFailure):
                raise
            telemetry.annotate(
                error_code=exc.code if isinstance(exc, ModelFailure) else "TEAM_INVALID_OUTPUT"
            )
            interrupted = isinstance(exc, ModelFailure) and exc.code in {
                "MODEL_CALL_ALREADY_RECORDED",
                "MODEL_RESPONSE_UNAVAILABLE",
                "MODEL_TIMEOUT",
            }
            self.collaboration.limitations.append(
                "自主团队模型预算不足，已保留预算并采用本地研究。"
                if isinstance(exc, ModelReservationDenied)
                else "模型响应中断、无法恢复，已采用本地研究。"
                if interrupted
                else "团队模型不可用或请求未通过权限、参数或引用校验，已采用本地研究。"
            )
        telemetry.annotate(mode=self.collaboration.mode, rounds=self.collaboration.rounds)
        self.result.web_sources = list(self.online.values())
        return self.result
