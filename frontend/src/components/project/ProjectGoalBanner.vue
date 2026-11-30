<script setup lang="ts">
/**
 * 项目目标横幅（Agent Runtime Phase E · E7）
 *
 * 资产库 / 分镜图 / 分镜看板三个项目页共用：展示本项目当前进行中的 Agent 目标摘要，
 * 用户不打开助手面板也能知道 Agent 正在做什么。
 *
 * 硬性约束：
 * - 摘要只来自 GET /api/agent/projects/{project_id}/goal，事件仅作为刷新信号；
 * - 状态文案始终带中文，不只用颜色表达；
 * - 颜色只用 global.css 令牌，不新增色值。
 */
import { computed, onMounted, onUnmounted, ref, watch } from "vue"
import { NButton, NIcon } from "naive-ui"
import { SparklesOutline } from "@vicons/ionicons5"
import { getProjectGoal } from "@/api/agentGoal"
import type { ProjectGoalSummary } from "@/api/agentGoal"
import { useAgentStore } from "@/stores/agent"
import { onWorkspaceEvent } from "@/composables/useWorkspaceEvents"
import { lifecycleView } from "@/components/agent/agentStatus"

const props = defineProps<{ projectId: string }>()

const agent = useAgentStore()

/** 摘要：没有进行中目标时为 null，横幅整体不渲染 */
const summary = ref<ProjectGoalSummary | null>(null)
/** 摘要接口失败：只提示一行可重试的小字，不冒充「没有目标」 */
const failed = ref(false)
const busy = ref(false)
let timer: ReturnType<typeof setTimeout> | null = null

async function refresh(): Promise<void> {
  if (!props.projectId) return
  try {
    const resp = await getProjectGoal(props.projectId)
    summary.value = resp.goal
    failed.value = false
  } catch {
    failed.value = true
  }
}

/** 多条事件合并成一次请求 */
function scheduleRefresh(): void {
  if (timer) return
  timer = setTimeout(() => {
    timer = null
    void refresh()
  }, 300)
}

let offEvent: (() => void) | null = null
onMounted(() => {
  void refresh()
  offEvent = onWorkspaceEvent((ev) => {
    const type = String(ev.event_type ?? "")
    if (!type.startsWith("agent.") && !type.startsWith("review.")) return
    const raw = ev as unknown as Record<string, unknown>
    const pid = raw.project_id
    // 事件带项目时只刷新同项目；不带项目时保守刷新（摘要接口按项目查询，代价低）
    if (typeof pid === "string" && pid && pid !== props.projectId) return
    scheduleRefresh()
  })
})
onUnmounted(() => {
  if (offEvent) offEvent()
  offEvent = null
  if (timer) {
    clearTimeout(timer)
    timer = null
  }
})
watch(() => props.projectId, () => void refresh())

const view = computed(() => lifecycleView(summary.value?.lifecycle_state ?? null))
const waitingCount = computed(() => summary.value?.waiting_count ?? 0)

/** 打开侧边助手并切到该目标所属会话 */
async function openInAssistant(): Promise<void> {
  const sid = summary.value?.session_id
  busy.value = true
  try {
    if (sid) await agent.switchSession(sid)
  } finally {
    busy.value = false
    agent.openPanel()
  }
}
</script>

<template>
  <section v-if="summary" class="project-goal-banner">
    <div class="banner-main">
      <span class="banner-mark" aria-hidden="true">
        <NIcon :component="SparklesOutline" :size="16" />
      </span>
      <div class="banner-body">
        <p class="banner-line">
          <span class="status-tag" :class="view.tagClass">{{ view.label }}</span>
          <span class="banner-desc" :title="summary.description">{{ summary.description }}</span>
          <span v-if="waitingCount > 0" class="banner-wait">待处理 {{ waitingCount }} 项</span>
        </p>
        <p v-if="summary.headline" class="banner-headline">{{ summary.headline }}</p>
      </div>
      <NButton size="tiny" secondary :loading="busy" @click="openInAssistant">
        在助手中查看
      </NButton>
    </div>
  </section>
  <p v-else-if="failed" class="project-goal-offline" @click="refresh">
    目标状态暂不可用，点击重试
  </p>
</template>

<style scoped>
.project-goal-banner {
  border: 1px solid var(--brand-line);
  background: var(--brand-soft);
  border-radius: var(--radius-md);
  padding: var(--sp-3) var(--sp-4);
  margin-bottom: var(--sp-3);
}
.banner-main {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
}
.banner-mark {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border-radius: var(--radius-pill);
  background: var(--brand-soft);
  color: var(--brand-primary);
  flex: none;
}
.banner-body {
  flex: 1;
  min-width: 0;
}
.banner-line {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  margin: 0;
  min-width: 0;
}
.banner-desc {
  font-size: 13px;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.banner-wait {
  flex: none;
  font-size: 12px;
  color: var(--state-warning);
}
.banner-headline {
  margin: 2px 0 0;
  font-size: 12px;
  color: var(--text-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.project-goal-offline {
  margin: 0 0 var(--sp-3);
  font-size: 12px;
  color: var(--text-tertiary);
  cursor: pointer;
}
</style>
