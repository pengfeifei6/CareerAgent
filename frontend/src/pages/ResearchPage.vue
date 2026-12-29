<script setup lang="ts">
import { NSelect } from 'naive-ui'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ApiError } from '../api/client'
import { deployedPath } from '../deployment'
import { getJob, getJobs, type JobSummary } from '../api/jobs'
import {
  cancelResearchRun, createJobChat, createResearchRun, deleteJobChat, getJobChat,
  getResearchReport, getResearchRun, getResearchSources, listJobChats, listResearchRuns,
  rateReport, researchOptions, retryResearchRun, sendJobChatTurn,
  type JobChatHistory, type JobChatThread, type QuickAnswer, type ResearchEvent,
  type ResearchReport, type ResearchRequest, type ResearchRun, type ResearchSource,
} from '../api/research'
import { formatJobDate } from '../components/jobPresentation'
import JobQuickChat from '../components/JobQuickChat.vue'
import ResearchReportView from '../components/ResearchReportView.vue'
import ResearchRoute from '../components/ResearchRoute.vue'
import { account } from '../stores/session'

const route = useRoute()
const router = useRouter()
const diagnostic = ref(false)
const modelAvailable = ref(false)
const autonomousAvailable = ref(false)
const webAvailable = ref(false)
const sampleLimit = ref(20)
const current = ref<ResearchRun>()
const runs = ref<ResearchRun[]>([])
const events = ref<ResearchEvent[]>([])
const report = ref<ResearchReport>()
const partial = ref<ResearchSource[]>([])
const answer = ref<QuickAnswer>()
const quickChats = ref<JobChatThread[]>([])
const activeChat = ref<JobChatHistory>()
const chatLoading = ref(false)
const chatSending = ref(false)
const chatError = ref('')
const quickIncludeProfile = ref(false)
const quickAllowModel = ref(false)
const jobs = ref<JobSummary[]>([])
const question = ref('')
const employerNames = ref('')
const keyword = ref('')
const city = ref('')
const jobIds = ref<string[]>([])
const quickId = ref('')
const includeProfile = ref(false)
const allowModel = ref(false)
const allowAgents = ref(false)
const allowWeb = ref(false)
const requestedOutput = ref<NonNullable<ResearchRequest['requested_output']>>('career_report')
const scope = ref<NonNullable<ResearchRequest['scope']>>('all')
const mode = ref<'deep' | 'quick'>('deep')
const loading = ref(false)
const submitting = ref(false)
const resultLoading = ref(false)
const reconnecting = ref(false)
const error = ref('')
const apiError = ref('')
let source: EventSource | undefined
let pendingKey: { fingerprint: string; key: string } | undefined
let revision = 0
let resultRevision = 0

const statuses: Record<ResearchRun['status'], string> = {
  queued: '排队中', running: '运行中', awaiting_input: '等待输入', recovery_pending: '等待恢复',
  succeeded: '已完成', failed: '已失败', cancelled: '已取消', budget_exceeded: '预算已用完',
}
const resultErrors: Record<string, string> = {
  RUN_TIMEOUT: '运行超时，可以缩小岗位范围后重试。',
  RESEARCH_NO_EVIDENCE: '当前条件下没有可引用的岗位原文。',
  RESEARCH_SOURCE_UNAVAILABLE: '部分岗位来源已不可访问。',
  RESEARCH_EVIDENCE_UNAVAILABLE: '部分引用已不可访问。',
  RESEARCH_TOOL_TIMEOUT: '岗位工具响应超时。',
  RESEARCH_TOOL_BUDGET_EXCEEDED: '本次已达到工具调用上限。',
  MODEL_BUDGET_EXCEEDED: '本次已达到模型预算。',
}
const terminal = new Set<ResearchRun['status']>(['succeeded', 'failed', 'cancelled', 'budget_exceeded'])
const eventNames = [
  'run_queued', 'run_started', 'run_resumed', 'run_recovery_pending', 'run_cancel_requested',
  'task_started', 'task_completed', 'task_failed', 'task_cancelled',
  'run_succeeded', 'run_failed', 'run_cancelled', 'run_budget_exceeded',
]
const canCancel = computed(() => current.value && !terminal.has(current.value.status) && !current.value.cancel_requested_at)
const companyInput = computed(() => [...new Set(employerNames.value.split(/[、，,\n]+/).map(item => item.trim()).filter(Boolean))])
const jobOptions = computed(() => jobs.value.map(item => ({ value: item.id, label: `${item.company_name || '企业未注明'} · ${item.title}` })))
const validInput = computed(() => mode.value === 'quick'
  ? !!quickId.value
  : question.value.trim().length >= 5
    && jobIds.value.length <= sampleLimit.value
    && (jobIds.value.length > 0 || companyInput.value.length <= 8))

function message(cause: unknown) {
  return cause instanceof Error ? cause.message : '连接失败，请重试。'
}

function updateRun(run: ResearchRun) {
  const existing = runs.value.some(item => item.run_id === run.run_id)
  runs.value = existing ? runs.value.map(item => item.run_id === run.run_id ? run : item) : [run, ...runs.value]
  if (current.value?.run_id === run.run_id) current.value = run
}

function close() {
  source?.close()
  source = undefined
  reconnecting.value = false
}

async function loadResult(run: ResearchRun) {
  if (run.kind !== 'research') return
  const version = ++resultRevision
  resultLoading.value = true
  apiError.value = ''
  try {
    const sample = await getResearchSources(run.run_id)
    if (version !== resultRevision) return
    partial.value = sample.items
    if (run.report_id || run.status === 'succeeded') {
      const document = await getResearchReport(run.run_id)
      if (version === resultRevision) report.value = document
    }
  } catch (cause) {
    if (version === resultRevision) apiError.value = message(cause)
  } finally {
    if (version === resultRevision) resultLoading.value = false
  }
}

const ratingPending = ref(false)
const ratingError = ref('')
watch(() => report.value?.id, () => { ratingError.value = '' })

async function submitRating(helpful: boolean) {
  const csrf = account.value?.csrf_token
  const document = report.value
  if (!document || !csrf || ratingPending.value || document.helpful != null) return
  ratingPending.value = true
  ratingError.value = ''
  try {
    const result = await rateReport(document.run_id, csrf, helpful)
    if (report.value?.id === document.id) report.value.helpful = result.helpful
  } catch (cause) {
    if (report.value?.id === document.id) ratingError.value = message(cause)
  } finally {
    ratingPending.value = false
  }
}

function connect() {
  close()
  const run = current.value
  if (!run) return
  const id = run.run_id
  const position = events.value.at(-1)?.seq ?? 0
  if (terminal.has(run.status) && position >= run.last_event_id) return
  const connection = new EventSource(`${deployedPath(run.events_url)}?after=${position}`)
  source = connection
  connection.onopen = () => { if (source === connection) reconnecting.value = false }
  connection.onerror = () => {
    if (source !== connection) return
    reconnecting.value = true
    if (connection.readyState === EventSource.CLOSED) {
      error.value = '事件连接已关闭。'
      close()
    }
  }
  for (const type of eventNames) connection.addEventListener(type, (entry: MessageEvent<string>) => {
    if (source !== connection || current.value?.run_id !== id) return
    const event = JSON.parse(entry.data) as ResearchEvent
    if (event.run_id !== id || event.seq <= (events.value.at(-1)?.seq ?? 0)) return
    events.value.push(event)
    if (event.seq >= current.value.last_event_id) {
      updateRun({ ...current.value, status: event.status, last_event_id: event.seq, error_code: event.error_code ?? null })
    }
    if (event.stage === 'discovery' && type === 'task_completed' && !report.value && !answer.value) {
      void loadResult(current.value)
    }
    if (!terminal.has(event.status) || type !== `run_${event.status}`) return
    close()
    const version = revision
    void getResearchRun(id).then(latest => {
      if (revision !== version) return
      updateRun(latest)
      if (current.value?.run_id === id && !answer.value) void loadResult(latest)
    }).catch(() => {
      if (revision === version && current.value?.run_id === id) void loadResult(current.value)
    })
  })
}

function selectRun(run: ResearchRun) {
  current.value = run
  events.value = []
  report.value = undefined
  answer.value = undefined
  partial.value = []
  apiError.value = ''
  resultRevision++
  connect()
  void loadResult(run)
  if (route.query.run !== run.run_id) void router.replace({ query: { ...route.query, run: run.run_id } })
}

function chooseRun(event: Event) {
  const run = runs.value.find(item => item.run_id === (event.target as HTMLSelectElement).value)
  if (run) selectRun(run)
}

function upsertChatThread(history: JobChatHistory) {
  const thread: JobChatThread = {
    id: history.id,
    job_id: history.job_id,
    snapshot_id: history.snapshot_id,
    title: history.title,
    job_title: history.job_title,
    company_name: history.company_name,
    include_profile: history.include_profile,
    allow_external_model: history.allow_external_model,
    last_seq: history.last_seq,
    created_at: history.created_at,
    updated_at: history.updated_at,
  }
  quickChats.value = [thread, ...quickChats.value.filter(item => item.id !== thread.id)]
}

async function openChatSession(sessionId: string) {
  const version = revision
  chatLoading.value = true
  chatError.value = ''
  try {
    const history = await getJobChat(sessionId)
    if (version !== revision) return
    activeChat.value = history
    quickId.value = history.job_id
    quickIncludeProfile.value = history.include_profile
    quickAllowModel.value = history.allow_external_model
    upsertChatThread(history)
    if (route.query.chat !== history.id || route.query.mode !== 'quick') {
      const nextQuery = { ...route.query }
      delete nextQuery.run
      nextQuery.mode = 'quick'
      nextQuery.chat = history.id
      void router.replace({ query: nextQuery })
    }
  } catch (cause) {
    if (version === revision) chatError.value = message(cause)
  } finally {
    if (version === revision) chatLoading.value = false
  }
}

async function startNewQuickChat(jobId = quickId.value) {
  const csrf = account.value?.csrf_token
  if (!csrf || !jobId || chatSending.value || chatLoading.value) return
  const version = revision
  chatLoading.value = true
  chatError.value = ''
  try {
    const history = await createJobChat(csrf, {
      job_id: jobId,
      include_profile: quickIncludeProfile.value,
      allow_external_model: modelAvailable.value && quickAllowModel.value,
    })
    if (version !== revision) return
    activeChat.value = history
    quickId.value = history.job_id
    upsertChatThread(history)
    const nextQuery = { ...route.query }
    delete nextQuery.run
    nextQuery.mode = 'quick'
    nextQuery.chat = history.id
    void router.replace({ query: nextQuery })
  } catch (cause) {
    if (version === revision) chatError.value = message(cause)
  } finally {
    if (version === revision) chatLoading.value = false
  }
}

async function sendQuickTurn(text: string) {
  const csrf = account.value?.csrf_token
  const session = activeChat.value
  if (!csrf || !session || chatSending.value) return
  const version = revision
  chatSending.value = true
  chatError.value = ''
  try {
    const updated = await sendJobChatTurn(session.id, csrf, {
      question: text,
      expected_seq: session.last_seq,
      include_profile: quickIncludeProfile.value,
      allow_external_model: modelAvailable.value && quickAllowModel.value,
    })
    if (version !== revision) return
    activeChat.value = updated
    upsertChatThread(updated)
  } catch (cause) {
    if (version !== revision) return
    if (cause instanceof ApiError && cause.status === 409) {
      chatError.value = '会话在其他标签页有更新，已自动刷新最新消息，请重试发送。'
      void openChatSession(session.id)
      return
    }
    chatError.value = message(cause)
  } finally {
    if (version === revision) chatSending.value = false
  }
}

async function removeQuickChat(sessionId: string) {
  const csrf = account.value?.csrf_token
  if (!csrf) return
  const version = revision
  chatError.value = ''
  try {
    await deleteJobChat(sessionId, csrf)
    if (version !== revision) return
    quickChats.value = quickChats.value.filter(item => item.id !== sessionId)
    if (activeChat.value?.id === sessionId) {
      activeChat.value = undefined
      const next = quickChats.value[0]
      if (next) void openChatSession(next.id)
      else {
        const nextQuery = { ...route.query }
        delete nextQuery.chat
        void router.replace({ query: nextQuery })
      }
    }
  } catch (cause) {
    if (version === revision) chatError.value = message(cause)
  }
}

async function loadCatalogue(token: string, version: number) {
  try {
    // A deep link can point at a visible job outside the first page.
    const preferred = typeof route.query.job === 'string' ? route.query.job : ''
    const payload = await getJobs({ q: '', view: 'all', sort: 'verified', scope: 'all', page: 1, page_size: 50 }, token)
    if (version !== revision) return
    jobs.value = payload.items
    if (preferred && !jobs.value.some(item => item.id === preferred)) {
      const item = await getJob(preferred, token)
      if (version === revision) jobs.value = [item, ...jobs.value]
    }
    if (version === revision && preferred) {
      jobIds.value = [preferred]
      quickId.value = preferred
      if (route.query.mode === 'quick') mode.value = 'quick'
    }
  } catch {
    // Typed company and keyword filtering remains available without the job picker.
  }
}

async function load() {
  const version = ++revision
  resultRevision++
  close()
  current.value = undefined
  runs.value = []
  events.value = []
  report.value = undefined
  partial.value = []
  answer.value = undefined
  quickChats.value = []
  activeChat.value = undefined
  chatLoading.value = false
  chatSending.value = false
  chatError.value = ''
  quickIncludeProfile.value = false
  quickAllowModel.value = false
  jobs.value = []
  jobIds.value = []
  quickId.value = ''
  question.value = ''
  employerNames.value = ''
  keyword.value = ''
  city.value = ''
  includeProfile.value = false
  allowModel.value = false
  allowAgents.value = false
  allowWeb.value = false
  error.value = apiError.value = ''
  pendingKey = undefined
  submitting.value = false
  resultLoading.value = false
  loading.value = true
  const token = account.value?.csrf_token
  if (token) void loadCatalogue(token, version)
  try {
    const [options, result, chatsResult] = await Promise.all([
      researchOptions(),
      listResearchRuns(),
      listJobChats().catch(() => ({ items: [] as JobChatThread[] })),
    ])
    if (version !== revision) return
    diagnostic.value = options.runtime_check_enabled
    modelAvailable.value = options.model_planning_enabled ?? false
    autonomousAvailable.value = options.autonomous_agents_enabled ?? false
    webAvailable.value = options.web_tools_enabled ?? false
    sampleLimit.value = options.sample_limit ?? 20
    quickAllowModel.value = modelAvailable.value
    runs.value = result.items
    quickChats.value = chatsResult.items
    const linkedRun = typeof route.query.run === 'string' ? route.query.run : ''
    const linkedChat = typeof route.query.chat === 'string' ? route.query.chat : ''
    const linkedJob = typeof route.query.job === 'string' ? route.query.job : ''
    if (route.query.mode === 'quick' || linkedChat) {
      mode.value = 'quick'
      if (linkedChat) {
        void openChatSession(linkedChat)
      } else if (linkedJob) {
        const existingForJob = quickChats.value.find(item => item.job_id === linkedJob)
        if (existingForJob) void openChatSession(existingForJob.id)
        else void startNewQuickChat(linkedJob)
      } else if (quickChats.value[0]) {
        void openChatSession(quickChats.value[0].id)
      }
    }
    const saved = runs.value.find(item => item.run_id === linkedRun) ?? (linkedRun ? await getResearchRun(linkedRun) : runs.value[0])
    if (version === revision && saved && (linkedRun || (!linkedJob && !linkedChat && mode.value === 'deep'))) selectRun(saved)
  } catch (cause) {
    if (version === revision) error.value = message(cause)
  } finally {
    if (version === revision) loading.value = false
  }
}

async function submit(options: { check?: boolean; retry?: string } = {}) {
  const csrf = account.value?.csrf_token
  if (!csrf || submitting.value) return
  const version = revision
  submitting.value = true
  error.value = ''
  try {
    if (!options.check && !options.retry && mode.value === 'quick') {
      await startNewQuickChat(quickId.value)
      return
    }
    const input: ResearchRequest | { kind: 'runtime_check' } = options.check ? { kind: 'runtime_check' } : {
      kind: 'research', question: question.value.trim(), job_ids: jobIds.value,
      companies: jobIds.value.length ? [] : companyInput.value, keyword: jobIds.value.length ? null : keyword.value.trim() || null,
      city: jobIds.value.length ? null : city.value.trim() || null, scope: scope.value,
      include_profile: includeProfile.value, allow_external_model: allowModel.value, allow_model_synthesis: allowModel.value, requested_output: requestedOutput.value,
      allow_agent_reasoning: allowModel.value && allowAgents.value,
      allow_web_access: allowWeb.value,
    }
    const fingerprint = options.retry ? `retry:${options.retry}` : JSON.stringify(input)
    if (pendingKey?.fingerprint !== fingerprint) pendingKey = { fingerprint, key: crypto.randomUUID() }
    const accepted = options.retry ? await retryResearchRun(options.retry, csrf, pendingKey.key) : await createResearchRun(csrf, pendingKey.key, input)
    const run = await getResearchRun(accepted.run_id)
    if (version !== revision) return
    pendingKey = undefined
    updateRun(run)
    selectRun(run)
  } catch (cause) {
    if (revision !== version) return
    if (cause instanceof ApiError && [403, 404, 409, 422, 429].includes(cause.status)) pendingKey = undefined
    error.value = message(cause)
  } finally {
    if (revision === version) submitting.value = false
  }
}

async function cancel() {
  const csrf = account.value?.csrf_token
  const id = current.value?.run_id
  if (!id || !csrf || submitting.value) return
  const version = revision
  submitting.value = true
  error.value = ''
  try {
    const run = await cancelResearchRun(id, csrf)
    if (version === revision) updateRun(run)
  } catch (cause) {
    if (version === revision) error.value = message(cause)
  } finally {
    if (version === revision) submitting.value = false
  }
}

watch(() => account.value?.id, () => { void load() }, { immediate: true })
watch(allowModel, value => { if (!value) allowAgents.value = false })
watch(mode, next => {
  if (next === 'quick' && !activeChat.value && quickChats.value[0]) {
    void openChatSession(quickChats.value[0].id)
  }
})
onBeforeUnmount(() => { revision++; resultRevision++; close() })
</script>

<template>
  <div class="research-page">
    <ResearchRoute :events="events" :run="current" :collaboration-mode="report?.agent_collaboration?.mode" />
    <div class="research-workspace">
      <aside class="console-panel" aria-label="发起研究">
        <h1 class="panel-header">AI 求职研究</h1>
        <div class="research-controls">
          <div class="research-tabs" aria-label="研究方式">
            <button class="job-control" :aria-pressed="mode === 'deep'" type="button" @click="mode = 'deep'">深度研究</button>
            <button class="job-control" :aria-pressed="mode === 'quick'" type="button" @click="mode = 'quick'">岗位快答</button>
          </div>
          <form class="research-form" @submit.prevent="submit()">
            <template v-if="mode === 'deep'">
              <label>研究问题
                <textarea v-model="question" required minlength="5" maxlength="4000" rows="4"
                  placeholder="例：对比腾讯和字节跳动的岗位条件和技能共性" />
              </label>
              <div class="input-label">指定岗位
                <NSelect v-model:value="jobIds" aria-label="指定岗位" :options="jobOptions" multiple filterable clearable placeholder="可选，指定后只分析这些岗位" />
              </div>
              <template v-if="!jobIds.length">
                <label>企业<input v-model="employerNames" maxlength="400" placeholder="多个企业用顿号隔开" /></label>
                <div class="form-pair">
                  <label>检索词<input v-model="keyword" maxlength="100" placeholder="如 Python" /></label>
                  <label>城市<input v-model="city" maxlength="100" placeholder="可选" /></label>
                </div>
              </template>
              <div class="form-pair">
                <label>数据范围<select v-model="scope"><option value="all">公开及已收录岗位</option><option value="public">仅公开</option></select></label>
                <label>报告侧重点<select v-model="requestedOutput"><option value="career_report">投递决策与准备</option><option value="job_comparison">岗位对比与取舍</option><option value="skill_gap">证据缺口与行动</option></select></label>
              </div>
              <label class="check"><input v-model="includeProfile" type="checkbox" />结合我的档案，生成个人投递建议与证据缺口</label>
              <label v-if="modelAvailable" class="check"><input v-model="allowModel" type="checkbox" />允许 AI 分析本次问题与岗位原文证据</label>
              <label v-if="autonomousAvailable" class="check"><input v-model="allowAgents" :disabled="!allowModel" type="checkbox" />允许专业 Agent 自主协作</label>
              <p v-if="autonomousAvailable" class="form-help">专业 Agent 可将本次问题、岗位原文与证据发送给外部模型，交流分析结论并动态分工；个人档案匹配结果仅在本站处理。</p>
              <label v-if="webAvailable" class="check"><input v-model="allowWeb" type="checkbox" />允许在线检索公开资料</label>
              <p v-if="webAvailable" class="form-help">公开检索词与网页 URL 会发送给检索服务；在线资料单独标注来源和获取时间，需核实后使用。</p>
              <p class="form-help">档案在本站参与匹配，简历原文不发送给研究模型。未勾选档案时，只对比岗位；未授权 AI 时，提供本地对照与行动清单。</p>
              <p v-if="!validInput && (jobIds.length > sampleLimit || companyInput.length > 8)" role="alert">单次最多指定 {{ sampleLimit }} 个岗位或 8 家企业。</p>
              <button class="job-control primary-control" type="submit" :disabled="!validInput || submitting || loading">发起研究</button>
            </template>
            <template v-else>
              <div class="input-label">选择岗位
                <NSelect v-model:value="quickId" aria-label="选择岗位" :options="jobOptions" filterable clearable placeholder="搜索并选择要解读的岗位" />
              </div>
              <label class="check"><input v-model="quickIncludeProfile" type="checkbox" />结合我的档案，回答人岗匹配与技能差距</label>
              <label v-if="modelAvailable" class="check"><input v-model="quickAllowModel" type="checkbox" />允许 AI 结合岗位原文多轮解答</label>
              <p class="form-help">围绕所选岗位快照持续追问，对话记录自动持久化保存；个人档案仅在本站计算匹配摘要，不外发简历原文。</p>
              <button class="job-control primary-control" type="submit" :disabled="!validInput || chatLoading || chatSending || loading">
                {{ chatLoading ? '正在创建…' : '开启新对话' }}
              </button>
            </template>
          </form>
          <div v-if="mode === 'quick'" class="chat-history-list">
            <p class="history-heading">历史快答会话（{{ quickChats.length }}）</p>
            <ul v-if="quickChats.length">
              <li v-for="item in quickChats" :key="item.id" :class="{ active: activeChat?.id === item.id }">
                <button type="button" class="history-select" @click="openChatSession(item.id)">
                  <strong>{{ item.title || `${item.company_name || '岗位'} · ${item.job_title}` }}</strong>
                  <span>{{ item.company_name || '企业未注明' }} · {{ Math.floor(item.last_seq / 2) }} 轮 · {{ formatJobDate(item.updated_at, true) }}</span>
                </button>
                <button type="button" class="history-delete" :aria-label="`删除会话 ${item.title || item.job_title}`" @click="removeQuickChat(item.id)">×</button>
              </li>
            </ul>
            <p v-else class="form-help">暂无历史对话，选择岗位即可开始。</p>
          </div>
          <div v-else class="run-picker">
            <label v-if="runs.length">运行记录
              <select :value="current?.run_id || ''" @change="chooseRun">
                <option value="" disabled>选择一条记录</option>
                <option v-for="run in runs" :key="run.run_id" :value="run.run_id">
                  {{ (run.question || '运行检查').slice(0, 24) }} · {{ statuses[run.status] }} · {{ formatJobDate(run.created_at, true) }}
                </option>
              </select>
            </label>
            <button v-if="diagnostic" class="job-link" :disabled="submitting || loading" type="button" @click="submit({ check: true })">启动运行检查</button>
          </div>
        </div>
      </aside>
      <section class="console-panel result-panel" aria-label="报告工作区">
        <h2 class="panel-header">{{ mode === 'quick' ? '岗位快答对话' : '研究报告' }}</h2>
        <div class="research-controls">
          <JobQuickChat
            v-if="mode === 'quick'"
            v-model:include-profile="quickIncludeProfile"
            v-model:allow-model="quickAllowModel"
            :chat="activeChat"
            :loading="loading || chatLoading"
            :sending="chatSending"
            :error="chatError"
            :model-available="modelAvailable"
            @send="sendQuickTurn"
            @reload="activeChat && openChatSession(activeChat.id)"
          />
          <template v-else>
            <p v-if="loading" role="status">正在读取运行记录…</p>
            <p v-if="error" class="account-error" role="alert">{{ error }}</p>
            <div v-if="current" class="run-toolbar">
              <p aria-live="polite"><strong>{{ statuses[current.status] }}</strong>
                <span v-if="current.error_code">{{ resultErrors[current.error_code] || current.error_code }}</span>
                <span v-if="reconnecting">正在重连事件流…</span>
              </p>
              <button v-if="canCancel" class="job-control" :disabled="submitting" type="button" @click="cancel">取消任务</button>
              <button v-else-if="current.kind === 'research' && terminal.has(current.status)" class="job-control" :disabled="submitting" type="button" @click="submit({ retry: current.run_id })">重新发起</button>
            </div>
            <p v-if="apiError" class="account-error" role="alert">{{ apiError }}</p>
            <p v-if="resultLoading && !report" role="status">正在读取研究材料…</p>
            <ResearchReportView :report="report" :answer="answer" :partial="partial" />
            <div v-if="report && !answer" class="report-rating" aria-live="polite">
              <template v-if="report.helpful == null">
                <span>这份报告对你有帮助吗？</span>
                <button type="button" class="job-control" :disabled="ratingPending" @click="submitRating(true)">有帮助</button>
                <button type="button" class="job-control" :disabled="ratingPending" @click="submitRating(false)">没有帮助</button>
                <span v-if="ratingError" class="account-error" role="alert">{{ ratingError }}</span>
              </template>
              <span v-else>{{ report.helpful ? '已评价为有帮助' : '已评价为没有帮助' }}</span>
            </div>
            <ol v-if="current?.kind === 'runtime_check'" class="run-events" aria-label="运行事件">
              <li v-for="event in events" :key="event.seq"><time :datetime="event.timestamp">{{ formatJobDate(event.timestamp, true) }}</time> {{ event.message }}</li>
            </ol>
            <p v-if="!current && !answer && !loading" class="report-empty">发起研究后，在这里查看样本、报告和引用。</p>
          </template>
        </div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.report-rating { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-top: 16px; font-size: 14px; color: var(--secondary); }
.research-page { display: grid; grid-template-columns: minmax(0, 1fr); min-width: 0; gap: 14px; }
.research-workspace { display: grid; align-items: start; grid-template-columns: minmax(235px, 320px) minmax(0, 1fr); gap: 14px; }
.research-workspace > * { min-width: 0; }
.research-controls, .research-form, .run-picker { display: grid; gap: 12px; }
.research-controls { padding: 14px; grid-template-columns: minmax(0, 1fr); }
.research-form label, .run-picker label, .input-label { display: grid; gap: 4px; font-size: 13px; }
.research-form input:not([type='checkbox']), .research-form textarea, .research-form select, .run-picker select {
  min-width: 0; width: 100%; border: 1px solid var(--border); border-radius: 4px; padding: 6px 8px; background: var(--surface); color: var(--ink);
}
.research-form textarea { resize: vertical; }
.research-form .check, .research-tabs, .run-toolbar { display: flex; align-items: center; gap: 8px; }
.research-tabs button[aria-pressed='true'] { border-color: var(--brand); color: var(--brand); }
.form-pair { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 7px; }
.run-toolbar { flex-wrap: wrap; justify-content: space-between; }
.run-toolbar p { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.run-toolbar strong { color: var(--brand); }
.run-toolbar span, .run-events time, .report-empty { color: var(--secondary); }
.run-events li { padding: 8px 0; border-top: 1px solid var(--border); }
.run-picker { border-top: 1px solid var(--border); padding-top: 10px; }
.run-picker > button { justify-self: start; }
.chat-history-list { display: grid; gap: 8px; border-top: 1px solid var(--border); padding-top: 10px; }
.history-heading { margin: 0; font-size: 12px; font-weight: 600; color: var(--secondary); }
.chat-history-list ul { list-style: none; margin: 0; padding: 0; display: grid; gap: 6px; max-height: 260px; overflow-y: auto; }
.chat-history-list li {
  display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 4px;
  border: 1px solid var(--border); border-radius: 6px; background: var(--surface); padding: 4px 6px;
}
.chat-history-list li.active { border-color: var(--brand); background: var(--blue-light); }
.history-select {
  display: grid; gap: 2px; text-align: left; background: transparent; border: 0; padding: 2px 4px;
  cursor: pointer; min-width: 0;
}
.history-select strong {
  font-size: 12px; color: var(--ink); overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.history-select span { font-size: 11px; color: var(--secondary); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.history-delete {
  border: 0; background: transparent; color: var(--secondary); cursor: pointer; font-size: 14px; padding: 2px 6px;
}
.history-delete:hover { color: var(--danger); }
.research-workspace { grid-template-columns: minmax(270px, .7fr) minmax(0, 1.7fr); gap: 12px; }
.research-controls { padding: 16px; gap: 12px; }
.research-form { gap: 12px; }
.research-form textarea { border-radius: 12px; min-height: 100px; line-height: 1.6; }
.research-form input:not([type='checkbox']), .research-form select, .run-picker select { padding: 6px 9px; border-radius: 10px; }
.research-form > button { min-height: 34px; border-radius: 12px; }
.result-panel > .research-controls { padding: 18px; }
.result-panel { min-height: 500px; }
.run-toolbar { padding-bottom: 12px; border-bottom: 1px solid var(--border); }
@media (max-width: 850px) { .research-workspace { grid-template-columns: minmax(0, 1fr); } }
</style>
