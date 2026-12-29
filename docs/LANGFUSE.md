# CareerAgent 的 Langfuse 接入与验收

范围包括 FR-02、FR-08、FR-09、FR-13、FR-18、FR-19 和 FR-23。API、Scheduler 和研究 Worker 共用已有 OpenTelemetry 上下文。研究、简历、岗位快聊和学习答疑可以独立于 Langfuse 运行。默认关闭外部导出。前端只访问 CareerAgent。

## 一、准备

先在隔离环境建立专用的 Langfuse v4 项目。选择允许存放运维元数据的区域，确定保存期限、访问人员和删除流程。测试和生产应使用不同项目。下列命令在 `backend` 目录执行。

```sh
uv sync --locked
uv run --locked alembic upgrade head
uv run --locked alembic check
uv run --locked python -m app.langfuse_ops setup
```

最后一条只打印计划同步的资源名与数量，不联网。迁移 `0016_report_helpfulness` 增加一列，依赖本工作区已有的 `0014_job_ranking_indexes` 和 `0015_quick_chat_sessions`。即使关闭导出，报告评价也需要迁移。

把以下变量写到根目录被 Git 忽略的 `.env` 或后端服务的私有环境。照项目所在区域填写源地址，省略路径。项目 ID 与项目密钥是两个不同的值。

```dotenv
LANGFUSE_ENABLED=false
LANGFUSE_BASE_URL=
LANGFUSE_PROJECT_ID=
LANGFUSE_SECRET_KEY=
LANGFUSE_SCORES_ENABLED=true
```

- `LANGFUSE_BASE_URL` 填项目实际 HTTPS 源地址，如欧洲区 `https://cloud.langfuse.com`。本机测试允许回环 HTTP。拒绝 URL 内凭据、查询参数、路径和重定向。
- `LANGFUSE_PROJECT_ID` 取项目 ID。服务端用 `langfuse-project-id` 请求头指明项目，用 Bearer 密钥认证。不要把密钥写入代码、Vite 配置、命令行参数或日志。
- `LANGFUSE_ENABLED` 控制业务进程。显式开启后配置不完整会阻止启动。运行中的网络失败不会使业务请求失败。
- `LANGFUSE_SCORES_ENABLED=false` 停止向 Langfuse 发送评分及报告评价事件，保留普通追踪和站内评价。
- 既有 `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` 用于独立的可信通用采集端，留空即可。请勿把它指向同一 Langfuse 项目，避免重复采集或绕过字段筛选。

## 二、合成联调和初始化

在业务开关关闭时也可以显式运行这两项运维命令。它们只使用 Langfuse 配置，不调用模型。

```sh
uv run --locked python -m app.langfuse_ops check
uv run --locked python -m app.langfuse_ops setup --apply
```

1. `check` 写一条 `langfuse.check` 诊断记录并按 Trace ID 从 Observations API 读回。只有名称和 ID 一致才输出 `verified trace_id`。写入成功但未读回也会失败。遇到 401/403 检查区域、项目、API 密钥和读写权限。若数据延迟，稍后在项目中查看诊断记录。
2. `setup --apply` 会向所选项目写入 10 份代码内的静态系统提示词、1 个带 4 条合成样本的数据集、4 个图表和 1 张看板。请只在目标项目执行。相同提示词跳过，改变时新建版本并移动 `careeragent-git` 标签，保留生产标签。运行时代码仍使用仓库中的提示词。数据集条目使用固定 ID 做幂等更新，重复运行会覆盖这 4 条同 ID 样本。看板和组件按名称复用，已有同名看板不会被覆盖。
3. 在 Langfuse 查看 `CareerAgent · AI v1`。按模型观察 USD 估算费用和 Token，按观察名称查看 P95 毫秒耗时，按评分名称查看布尔均值。看板使用官方 `unstable` 接口，老版本或权限不足时可能无法建立。追踪导出独立运行。看板默认统计整个项目，分析时选择正确的环境与时间窗口。
4. 验证后设置 `LANGFUSE_ENABLED=true`，重启 API、Scheduler 和研究 Worker。Compose 通过锚点向这三个服务注入配置。systemd 读取受保护的 `/etc/careeragent/app.env`。不要给前端和独立 MCP 网页服务传入项目凭据。
5. 用隔离账号运行测试研究。按 `run_id` 在 Langfuse 中核对 API、投递、Worker、任务、专业 Agent、工具和模型调用。投递与 Worker 都从原始请求恢复上下文，因此它们可以是同级记录。原任务恢复沿用 Trace，用户重新发起研究生成新 Trace。评价后核对同一 Trace 下的 `report_helpful`。回滚时关闭开关并重启，保留兼容列避免丢失历史评价。

## 三、数据范围与可靠性

只接受 `careeragent.runtime` 下指定名称的 Span。普通浏览、登录和非业务 HTTP 请求不导出。程序从白名单字段重新构造 OTLP protobuf，保留时间、父子 ID、业务请求及运行 UUID、任务、图版本、角色、工具、模型、提示词版本、次数、用量、费用、模式和标准错误码。快聊及辅导用会话 UUID 派生的假名分组。运行 UUID 和假名仍然属于可关联的运维数据。

禁止发送用户身份、认证会话、问题正文、简历、岗位原文、消息、模型输入输出、思维过程、工具参数与返回值、外部 URL、异常正文、任意 Span 事件及原始资源属性。管理命令只同步源码内静态模板和合成样本。用户授权模型处理不等于同意将正文用于可观测性或训练。

独立批量导出器每批最多 64 条，队列最多 1024 条，正常每 2 秒导出一次。OTLP 和 Scores 使用独立于业务的后台线程，网络超时配置为 3 秒。队列满、进程崩溃、网络故障或服务拒收时记录可能丢失。日志仅给出失败类别和状态码，部分拒收记录 `langfuse_score_rejected`，不盲目重发。外部数据不保证回填。删除报告或账号会清除站内评价，外部追踪按项目保留策略管理。若需逐条删除，在删除本地关联前定位相关 Trace，并按组织的外部删除流程处理。

研究及简历的 `model_usage`、配额和预算预留继续由服务端负责。模型返回有效用量时按本地单价估算，缺失用量不会捏造 Token 或把未知费用写作零。快聊和学习答疑沿用各自限频，记录可用的模型用量，不占用研究账本。Langfuse 可按自身价格推算成本，核账以服务端记录与供应商实际账单为准。

## 四、评价与评测

`PUT /api/v1/research/runs/{run_id}/report/feedback` 仅接收 `{"helpful":true}` 或 `{"helpful":false}`，要求本人会话、同源及 CSRF 令牌。验证报告和来源可读性。首次成功后锁定选择，相同评价重发返回 200，反向修改返回 409。无报告或跨账户返回 404，错误输入 422，限流 429。读取报告时 `helpful` 为空表示未评价。Trace 来源由服务端读取，缺少原始上下文时仅保留站内评价。

| 评分 | 判断范围 |
| --- | --- |
| `plan_valid` | 实际进入计划规则校验的模型计划是否通过 |
| `citation_valid` | 综合分析或快聊提供的引用是否属于本次证据，不能由此推导语义准确率 |
| `model_adopted` | 对应功能是否采用了模型结果，区分成功交付和本地降级 |
| `grounded_fields` | 简历有可用提取结果且没有被丢弃的字段 |
| `report_helpful` | 当前报告的用户评价 |
| `judge_grounded`、`judge_relevant` | 合成实验中评审模型对证据支持和回答相关性的判断 |

运行不收费的回归测试时，请按 README 使用隔离 PostgreSQL 和 Redis。现有后端 CI 的 pytest 会自动发现用例。

```sh
uv run --locked pytest -q tests/test_langfuse.py tests/test_langfuse_ops.py tests/test_career_research.py
```

合成集覆盖岗位取舍、缺失薪资、优先项和恶意指令。以下实验会按配置调用真实模型并产生费用，需专门的评测模型配置和额度。示例版本号应替换为项目内存在且已审核的 `careeragent-synthesis` 文本版本。

```sh
uv run --locked python -m app.langfuse_ops evaluate --allow-paid-model --budget-usd 0.20 --compare-version 2 --judge
```

不指定 `--compare-version` 时只测 Git 中的综合分析模板。去掉 `--judge` 仅校验结构和引用。实验使用本地合成集，不读取用户业务数据。最多对每个版本生成 4 份回答，每份通过校验的回答可再评审一次。评审和生成使用同一配置模型，评分仅作辅助。用 `test` 环境、`variant` 和 `case_id` 在 Langfuse 中筛选，终端提供汇总。CLI 使用单独的预估美元预算，每次请求前检查，未知用量终止，不能替代供应商硬限额。该命令不修改线上模板、用户配额或生产运行记录。

接口依据包括 [OpenTelemetry 映射](https://langfuse.com/integrations/native/opentelemetry)、[公共 API](https://langfuse.com/docs/api-and-data-platform/features/public-api)、[看板接口](https://langfuse.com/changelog/2026-07-17-dashboard-and-widget-operations-in-api) 和 [OpenAPI](https://cloud.langfuse.com/generated/api/openapi.yml)。
