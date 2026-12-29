<script setup lang="ts">
import { LockKeyhole } from 'lucide-vue-next'
import { computed } from 'vue'
import { RouterLink, useRoute } from 'vue-router'

defineProps<{ page?: boolean }>()
const route = useRoute()
const destination = computed(() => ({ path: '/login', query: { next: route.fullPath } }))
</script>

<template>
  <section class="console-panel login-prompt" :class="{ 'login-page': page }" aria-label="登录引导">
    <LockKeyhole :size="page ? 28 : 20" aria-hidden="true" />
    <div>
      <h1 v-if="page">{{ route.meta.title }}</h1>
      <h2>{{ page ? '登录后使用' + route.meta.title : '先浏览岗位，登录后开启完整求职体验' }}</h2>
      <p>{{ page ? '登录后可使用此功能，登录成功后将返回当前页面。' : '当前可搜索和查看公开岗位；登录后可使用岗位匹配、收藏、订阅、AI 研究与投递管理。' }}</p>
    </div>
    <div class="prompt-actions">
      <RouterLink class="job-control primary-control" :to="destination">立即登录</RouterLink>
      <RouterLink v-if="page" class="job-link" to="/jobs">先逛岗位广场</RouterLink>
    </div>
  </section>
</template>

<style scoped>
.login-prompt { display: flex; flex-wrap: wrap; align-items: center; gap: 14px; padding: 18px; margin-bottom: 16px; }
.login-prompt > svg { flex: none; color: var(--brand); }
.login-prompt > div:first-of-type { flex: 1; min-width: min(240px, 100%); }
h1 { margin-bottom: 12px; font-size: 20px; font-weight: 650; }
h2 { font-weight: 600; }
p { margin-top: 6px; color: var(--secondary); line-height: 1.7; }
.prompt-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 14px; }
.login-page { flex-direction: column; text-align: center; padding: 48px 20px; }
.login-page > div:first-of-type { flex: auto; min-width: 0; }
</style>
