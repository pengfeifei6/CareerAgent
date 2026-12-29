<script setup lang="ts">
import { nextTick, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import type { JobChatHistory, JobChatLine } from '../api/research'
import { formatJobDate, statusLabels } from './jobPresentation'

const props = defineProps<{
  chat?: JobChatHistory
  loading: boolean
  sending: boolean
  error: string
  modelAvailable: boolean
  includeProfile: boolean
  allowModel: boolean
}>()

const emit = defineEmits<{
  send: [question: string]
  reload: []
  'update:includeProfile': [value: boolean]
  'update:allowModel': [value: boolean]
}>()

const draft = ref('')
const listRef = ref<HTMLElement>()
const inputRef = ref<HTMLTextAreaElement>()

const modeLabels: Record<JobChatLine['mode'], string> = {
  user: '你',
  model: 'AI 原文解读',
  fallback: '已降级本地摘录',
  local: '本地原文摘录',
}

const eligibilityLabels = {
  eligible: '符合已识别条件',
  ineligible: '存在已识别资格差距',
  unknown: '部分条件信息不足',
} as const

const starters = [
  '这个岗位核心职责和必备技术栈是什么？',
  '学历、届别和工作经验有哪些硬性要求？',
  '结合我的档案，我有哪些匹配项和技能差距？',
  '针对这个岗位面试应该重点准备什么？',
]

function submit(text?: string) {
  const value = (text ?? draft.value).trim()
  if (!value || props.sending || !props.chat) return
  if (text) draft.value = text
  emit('send', value)
}

function handleKeydown(event: KeyboardEvent) {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault()
    submit()
  }
}

async function scrollToBottom() {
  await nextTick()
  if (listRef.value) listRef.value.scrollTop = listRef.value.scrollHeight
}

watch(
  () => props.chat?.last_seq,
  (next, prev) => {
    if (next !== undefined && prev !== undefined && next > prev) {
      draft.value = ''
    }
    void scrollToBottom()
  },
)

watch(
  () => props.chat?.id,
  () => {
    draft.value = ''
    void scrollToBottom().then(() => inputRef.value?.focus({ preventScroll: true }))
  },
)

watch(
  () => props.sending,
  value => {
    if (value) void scrollToBottom()
  },
)
</script>

<template>
  <div class="quick-chat">
    <p v-if="loading && !chat" class="chat-empty" role="status">正在加载对话记录…</p>
    <div v-else-if="!chat" class="chat-empty">
      <p>在左侧选择一个岗位并点击「开启新对话」，或选择一条历史会话继续追问。</p>
    </div>
    <template v-else>
      <header class="chat-header">
        <div class="chat-job-title">
          <h3>{{ chat.company_name || '企业未注明' }} · {{ chat.job_title }}</h3>
          <div class="chat-badges">
            <span v-if="chat.source" class="job-status" :data-status="chat.source.verification_status">
              {{ statusLabels[chat.source.verification_status] }}
            </span>
            <span v-if="chat.include_profile" class="chat-chip">已结合档案</span>
            <span class="chat-chip">{{ chat.allow_external_model && modelAvailable ? 'AI 多轮解读' : '本地原文摘录' }}</span>
          </div>
        </div>
        <RouterLink
          v-if="chat.source"
          class="job-link"
          :to="{ path: '/jobs', query: { job: chat.source.job_id, snapshot: chat.source.snapshot_id } }"
        >
          查看锁定快照 ↗
        </RouterLink>
      </header>

      <details v-if="chat.profile_match" class="profile-summary">
        <summary>
          本地档案匹配摘要：<strong>{{ eligibilityLabels[chat.profile_match.eligibility] }}</strong>
          <span v-if="chat.profile_match.matched_skills?.length"> · 已匹配 {{ chat.profile_match.matched_skills.length }} 项技能</span>
          <span v-if="chat.profile_match.skill_gaps?.length"> · 待补齐 {{ chat.profile_match.skill_gaps.length }} 项</span>
        </summary>
        <div class="profile-summary-body">
          <p v-if="chat.profile_match.matched_skills?.length">
            <strong>已匹配技能：</strong>{{ chat.profile_match.matched_skills.join('、') }}
          </p>
          <p v-if="chat.profile_match.skill_gaps?.length">
            <strong>技能差距：</strong>{{ chat.profile_match.skill_gaps.join('、') }}
          </p>
          <ul v-if="chat.profile_match.conditions?.length">
            <li v-for="(cond, idx) in chat.profile_match.conditions" :key="idx">
              {{ cond.label }}（{{ eligibilityLabels[cond.status] }}）：{{ cond.detail }}
            </li>
          </ul>
        </div>
      </details>

      <p v-if="error" class="account-error" role="alert">
        {{ error }}
        <button type="button" class="job-link" @click="emit('reload')">刷新会话</button>
      </p>

      <div ref="listRef" class="chat-messages" aria-label="岗位快答对话记录" aria-live="polite">
        <div v-if="!(chat.messages?.length) && !sending" class="chat-starters">
          <p>已锁定当前岗位快照，可以直接提问或点击下方常见问题开始多轮对话：</p>
          <div class="starter-list">
            <button
              v-for="item in starters"
              :key="item"
              type="button"
              class="starter-chip"
              :disabled="sending"
              @click="submit(item)"
            >
              {{ item }}
            </button>
          </div>
        </div>

        <article
          v-for="msg in chat.messages ?? []"
          :key="msg.seq"
          class="chat-bubble"
          :class="msg.role === 'user' ? 'is-user' : 'is-assistant'"
        >
          <div class="bubble-meta">
            <strong>{{ msg.role === 'user' ? '你' : modeLabels[msg.mode] }}</strong>
            <span v-if="msg.model_id" class="bubble-model">{{ msg.model_id }}</span>
            <time :datetime="msg.created_at">{{ formatJobDate(msg.created_at, true) }}</time>
          </div>
          <p class="bubble-content">{{ msg.content }}</p>

          <details v-if="msg.citations?.length" class="bubble-citations">
            <summary>引用岗位原文证据（{{ msg.citations.length }} 条）</summary>
            <ul>
              <li v-for="cite in msg.citations" :key="cite.id">
                <RouterLink
                  class="job-link"
                  :to="{ path: '/jobs', query: { job: cite.job_id, snapshot: cite.snapshot_id } }"
                >
                  查看引用快照 ↗
                </RouterLink>
                <blockquote>{{ cite.excerpt }}</blockquote>
              </li>
            </ul>
          </details>

          <ul v-if="msg.limitations?.length" class="bubble-notes">
            <li v-for="(note, idx) in msg.limitations" :key="idx">{{ note }}</li>
          </ul>
        </article>

        <article v-if="sending" class="chat-bubble is-assistant is-pending" role="status">
          <div class="bubble-meta"><strong>正在整理回复…</strong></div>
          <p class="bubble-content">正在结合岗位原文证据生成回答，请稍候。</p>
        </article>
      </div>

      <form class="chat-composer" @submit.prevent="submit()">
        <div class="composer-toggles">
          <label class="check">
            <input
              type="checkbox"
              :checked="includeProfile"
              :disabled="sending"
              @change="emit('update:includeProfile', ($event.target as HTMLInputElement).checked)"
            />
            结合我的档案
          </label>
          <label v-if="modelAvailable" class="check">
            <input
              type="checkbox"
              :checked="allowModel"
              :disabled="sending"
              @change="emit('update:allowModel', ($event.target as HTMLInputElement).checked)"
            />
            允许 AI 多轮解答
          </label>
        </div>
        <div class="composer-row">
          <textarea
            ref="inputRef"
            v-model="draft"
            rows="2"
            maxlength="2000"
            aria-label="继续追问"
            placeholder="输入你的追问，例如：这个岗位的硬性门槛是什么？Enter 发送，Shift+Enter 换行"
            :disabled="sending"
            @keydown="handleKeydown"
          />
          <button
            class="job-control primary-control"
            type="submit"
            :disabled="sending || !draft.trim()"
          >
            {{ sending ? '发送中…' : '发送' }}
          </button>
        </div>
      </form>
    </template>
  </div>
</template>

<style scoped>
.quick-chat { display: grid; gap: 12px; min-width: 0; }
.chat-empty { padding: 24px 8px; color: var(--secondary); font-size: 13px; }
.chat-header {
  display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between;
  gap: 8px; padding-bottom: 10px; border-bottom: 1px solid var(--border);
}
.chat-job-title { display: grid; gap: 6px; }
.chat-job-title h3 { font-size: 15px; font-weight: 650; margin: 0; }
.chat-badges { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.chat-chip {
  font-size: 11px; padding: 2px 7px; border-radius: 999px;
  background: var(--subtle); border: 1px solid var(--border); color: var(--secondary);
}
.profile-summary {
  padding: 8px 12px; border-radius: 8px; background: #f8faff;
  border: 1px solid #e2eafa; font-size: 12px;
}
.profile-summary summary { cursor: pointer; color: var(--ink); }
.profile-summary-body { display: grid; gap: 6px; margin-top: 8px; color: var(--secondary); }
.profile-summary-body ul { margin: 0; padding-left: 16px; display: grid; gap: 3px; }
.chat-messages {
  display: grid; gap: 10px; align-content: start;
  min-height: 280px; max-height: min(540px, 56dvh); overflow-y: auto;
  padding: 4px 4px 8px 0; scrollbar-width: thin;
}
.chat-starters { display: grid; gap: 10px; padding: 8px 0; color: var(--secondary); font-size: 13px; }
.starter-list { display: flex; flex-wrap: wrap; gap: 8px; }
.starter-chip {
  text-align: left; font-size: 12px; padding: 7px 11px; border-radius: 8px;
  border: 1px solid var(--border); background: var(--subtle); color: var(--ink); cursor: pointer;
}
.starter-chip:hover { border-color: var(--brand); color: var(--brand); background: var(--blue-light); }
.chat-bubble {
  display: grid; gap: 6px; padding: 11px 13px; border-radius: 10px;
  border: 1px solid var(--border); max-width: 92%;
}
.chat-bubble.is-user {
  justify-self: end; background: #f2f7ff; border-color: #cfe0ff;
}
.chat-bubble.is-assistant {
  justify-self: start; background: var(--surface); width: 100%;
}
.chat-bubble.is-pending { opacity: 0.72; }
.bubble-meta {
  display: flex; flex-wrap: wrap; align-items: center; gap: 8px;
  font-size: 11px; color: var(--secondary);
}
.bubble-meta strong { color: var(--ink); font-weight: 600; }
.bubble-model {
  padding: 1px 6px; border-radius: 4px; background: var(--subtle); border: 1px solid var(--border);
}
.bubble-content {
  margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; font-size: 13px; line-height: 1.6;
}
.bubble-citations {
  margin-top: 4px; padding-top: 6px; border-top: 1px dashed var(--border); font-size: 12px;
}
.bubble-citations summary { cursor: pointer; color: var(--brand); }
.bubble-citations ul { list-style: none; padding: 0; margin: 8px 0 0; display: grid; gap: 8px; }
.bubble-citations blockquote {
  margin: 4px 0 0; padding: 6px 10px; border-left: 2px solid var(--border);
  background: var(--subtle); color: var(--secondary); font-size: 12px; white-space: pre-wrap;
}
.bubble-notes {
  margin: 2px 0 0; padding: 6px 10px; list-style: none; border-radius: 6px;
  background: #fff9e9; border: 1px solid #eaddbb; color: #754c02; font-size: 12px;
}
.chat-composer {
  display: grid; gap: 8px; padding-top: 10px; border-top: 1px solid var(--border);
}
.composer-toggles { display: flex; flex-wrap: wrap; gap: 12px; font-size: 12px; color: var(--secondary); }
.composer-toggles .check { display: flex; align-items: center; gap: 6px; }
.composer-row { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 8px; align-items: end; }
.composer-row textarea {
  width: 100%; min-width: 0; resize: vertical; padding: 8px 10px;
  border: 1px solid var(--border); border-radius: 6px; background: var(--surface); color: var(--ink);
  font-size: 13px;
}
</style>
