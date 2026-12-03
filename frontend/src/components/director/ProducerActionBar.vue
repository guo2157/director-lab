<script setup lang="ts">
/**
 * 导演台快捷生成操作条：资产图 / 分镜图 / 分镜视频 / 合成 / 导出。
 *
 * 全部复用项目既有 API，生成结果由后端回写到当前会话气泡；
 * 组件只负责触发与提示，不判断业务门禁（门禁错误按后端返回原样提示）。
 */
import { ref } from 'vue'
import { NButton, useMessage } from 'naive-ui'
import { generateFromPlans, type PlanType } from '@/api/assetPlans'
import { composeProject, exportProject, listCompositions } from '@/api/compose'

const props = defineProps<{ projectId: string; sessionId?: string | null }>()
const emit = defineEmits<{ (e: 'started'): void; (e: 'refresh'): void }>()

const message = useMessage()
type ActionKey = 'asset' | 'keyframe' | 'clip' | 'compose' | 'export'
const busy = ref<ActionKey | ''>('')

function errorText(e: unknown): string {
  const err = e as { message?: string; detail?: unknown }
  if (typeof err?.detail === 'string' && err.detail) return err.detail
  return err?.message || '提交失败，请稍后重试'
}

async function run(key: ActionKey, task: () => Promise<number>): Promise<void> {
  if (busy.value) return
  busy.value = key
  try {
    const count = await task()
    if (count > 0) {
      message.success(`已提交 ${count} 个任务，完成后会出现在对话里`)
      emit('started')
    }
  } catch (e) {
    message.error(errorText(e))
  } finally {
    busy.value = ''
  }
}

/** 资产图：角色 / 场景 / 道具三类定义分别触发生成（单类无待生成定义时跳过） */
function generateAssets(): Promise<void> {
  return run('asset', async () => {
    const types: PlanType[] = ['character', 'scene', 'prop']
    const results = await Promise.allSettled(
      types.map((t) =>
        generateFromPlans(props.projectId, {
          plan_type: t,
          session_id: props.sessionId ?? undefined,
        }),
      ),
    )
    const jobs = results.reduce(
      (n, r) => n + (r.status === 'fulfilled' ? r.value.jobs.length : 0),
      0,
    )
    if (jobs === 0) {
      // 三类都没活可干：有真实错误就抛出错误，否则明确提示无需生成
      const failed = results.find((r) => r.status === 'rejected') as
        | PromiseRejectedResult
        | undefined
      throw failed?.reason ?? new Error('没有待生成的定义')
    }
    return jobs
  })
}

function generateKeyframes(): Promise<void> {
  return run('keyframe', async () => {
    const r = await generateFromPlans(props.projectId, {
      plan_type: 'keyframe',
      session_id: props.sessionId ?? undefined,
    })
    return r.jobs.length
  })
}

function generateClips(): Promise<void> {
  return run('clip', async () => {
    const r = await generateFromPlans(props.projectId, {
      plan_type: 'clip',
      session_id: props.sessionId ?? undefined,
    })
    return r.jobs.length
  })
}

function compose(): Promise<void> {
  return run('compose', async () => {
    await composeProject(props.projectId, { session_id: props.sessionId ?? undefined })
    return 1
  })
}

/** 导出最新一版有效合成（无成片时提示先合成） */
function exportLatest(): Promise<void> {
  return run('export', async () => {
    const items = await listCompositions(props.projectId)
    const latest = items.find((c) => c.status === 'done' && !c.stale)
    if (!latest) {
      message.warning('还没有可导出的成片，请先合成')
      return 0
    }
    await exportProject(props.projectId, {
      composition_id: latest.composition_id,
      delivery_profile: 'standard',
      session_id: props.sessionId ?? undefined,
    })
    return 1
  })
}
</script>

<template>
  <div class="producer-bar">
    <span class="producer-title">快捷生成</span>
    <div class="producer-actions">
      <NButton size="tiny" secondary :loading="busy === 'asset'" :disabled="!!busy" @click="generateAssets">
        资产图
      </NButton>
      <NButton size="tiny" secondary :loading="busy === 'keyframe'" :disabled="!!busy" @click="generateKeyframes">
        分镜图
      </NButton>
      <NButton size="tiny" secondary :loading="busy === 'clip'" :disabled="!!busy" @click="generateClips">
        分镜视频
      </NButton>
      <NButton size="tiny" secondary :loading="busy === 'compose'" :disabled="!!busy" @click="compose">
        合成
      </NButton>
      <NButton size="tiny" secondary :loading="busy === 'export'" :disabled="!!busy" @click="exportLatest">
        导出最新成片
      </NButton>
      <NButton size="tiny" quaternary :disabled="!!busy" @click="emit('refresh')">刷新</NButton>
    </div>
  </div>
</template>

<style scoped>
.producer-bar {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  padding: var(--sp-2) var(--sp-4);
  border-top: 1px solid var(--border-subtle);
  background: var(--bg-panel);
  overflow-x: auto;
}

.producer-title {
  flex-shrink: 0;
  font-size: 11px;
  color: var(--text-tertiary);
}

.producer-actions {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: nowrap;
}
</style>
