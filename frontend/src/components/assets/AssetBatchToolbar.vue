<script setup lang="ts">
/**
 * 资产库批量操作卡：工作流选择 / 全选 / 已选计数 / 批量生成。
 *
 * 改造点（2026-11-19 v7）：本卡原先自带一条「本批 X/Y + 进度条」，
 * 与上方进度卡重复表达进度。批量进度属于「执行进度」，已归入第一张卡；
 * 本卡只保留操作与其直接反馈（失败项重试）。
 *
 * 2026-11-21：再删除选择器下方那行「本批 X/Y · 生成中 N」与「收起本批」按钮。
 * 本卡不再渲染 #meta 第二行，批次统计只保留在上方进度卡。
 *
 * 工作流选择器固定 `asset_image` 槽位 + `image_text_to_image` 模型类型：
 * 资产库定妆图只能是文生图模型，模型类型不需要用户选，页面上不展示该下拉，
 * 只在选择器上方以标签提示「文生图模型」。角色/场景/道具共用同一份选择。
 */
import { computed, ref, watch } from 'vue'
import { NButton, NCheckbox } from 'naive-ui'
import StageCard from '@/components/ui/StageCard.vue'
import WorkflowSelector from '@/components/workflow/WorkflowSelector.vue'

const props = withDefaults(
  defineProps<{
    /** 当前标签名（角色/场景/道具），用于「批量生成角色定妆图」这类文案 */
    scopeLabel?: string
    total: number
    selected: number
    batchLoading?: boolean
    inflightCount?: number
    retrying?: boolean
    /** 当前标签下失败项数量 */
    failedCount?: number
    /** 当前选中的资产出图工作流（角色/场景/道具共用一份） */
    workflowId?: string
    /** Phase D：项目开启资产审核时才显示「批量通过」 */
    reviewEnabled?: boolean
    /** 已选资产中仍未审核通过的数量（0 时按钮禁用） */
    reviewableCount?: number
    /** 角色分类才展示「一键匹配音色」 */
    matchVoicesEnabled?: boolean
    matchVoicesLoading?: boolean
    /** 本批次逐项提交结果（排队/失败原因），用于展开明细 */
    batchResults?: Array<{
      id: string
      name: string
      kind: string
      unit: string
      ok: boolean
      error?: string
    }>
    /** ComfyUI 健康摘要（进度接口附带） */
    comfyui?: {
      total: number
      enabled: number
      healthy: number
      circuit_open: number
      queue_load: number | null
    }
  }>(),
  {
    scopeLabel: '',
    batchLoading: false,
    inflightCount: 0,
    retrying: false,
    failedCount: 0,
    workflowId: undefined,
    reviewEnabled: false,
    reviewableCount: 0,
    matchVoicesEnabled: false,
    matchVoicesLoading: false,
    batchResults: () => [],
    comfyui: undefined,
  },
)

const emit = defineEmits<{
  'update:workflowId': [string | undefined]
  'toggle-all': [boolean]
  'batch-generate': []
  'retry-failed': []
  'batch-approve': []
  'match-voices': []
}>()

const okCount = computed(() => props.batchResults.filter((r) => r.ok).length)
const failCount = computed(() => props.batchResults.length - okCount.value)

/** ComfyUI 异常轻量提示：正常时不占位，仅在不可用/熔断/繁忙时提醒 */
const comfyHint = computed<{ level: 'warn' | 'danger'; text: string } | null>(() => {
  const c = props.comfyui
  if (!c || !c.enabled) return null
  if (c.healthy <= 0) {
    return { level: 'danger', text: `生成服务不可用（${c.circuit_open} 个实例熔断）` }
  }
  if (c.circuit_open > 0) {
    return { level: 'warn', text: `部分实例熔断（可用 ${c.healthy}/${c.enabled}）` }
  }
  if ((c.queue_load ?? 0) >= 4) {
    return { level: 'warn', text: `服务繁忙（排队 ${c.queue_load}）` }
  }
  return null
})

const allChecked = computed(() => props.total > 0 && props.selected >= props.total)
const someChecked = computed(() => props.selected > 0 && !allChecked.value)
/** n-checkbox 的 indeterminate 不是响应式绑定，单独用 ref 同步 */
const indeterminate = ref(false)
watch(someChecked, (v) => {
  indeterminate.value = v
}, { immediate: true })
</script>

<template>
  <StageCard label="批量生成">
    <div class="batch-controls">
      <span class="wf-pick">
        <WorkflowSelector
          :model-value="workflowId"
          slot="asset_image"
          fixed-model-type="image_text_to_image"
          size="small"
          placeholder="选择出图工作流"
          @update:model-value="(v: string | undefined) => emit('update:workflowId', v)"
        />
      </span>
      <span class="sel-group">
        <n-checkbox
          :checked="allChecked"
          :indeterminate="indeterminate"
          :disabled="!total"
          @update:checked="(v: boolean) => emit('toggle-all', v)"
        >
          全选
        </n-checkbox>
        <span class="stage-sel">已选 <b>{{ selected }}</b> / {{ total }}</span>
      </span>
    </div>

    <template #actions>
      <span v-if="comfyHint" class="comfy-hint" :class="`is-${comfyHint.level}`">
        <i class="comfy-dot" />{{ comfyHint.text }}
      </span>
      <span v-if="failedCount" class="failed">
        {{ failedCount }} 个生成失败
      </span>
      <n-button
        v-if="failedCount"
        size="small"
        quaternary
        type="warning"
        :loading="retrying"
        @click="emit('retry-failed')"
      >
        重试失败项
      </n-button>
      <n-button
        v-if="reviewEnabled"
        size="small"
        secondary
        type="primary"
        :disabled="!reviewableCount"
        @click="emit('batch-approve')"
      >
        批量通过（{{ reviewableCount }}）
      </n-button>
      <n-button
        v-if="matchVoicesEnabled"
        size="small"
        secondary
        type="primary"
        :loading="matchVoicesLoading"
        :disabled="!total || matchVoicesLoading"
        @click="emit('match-voices')"
      >
        一键匹配音色
      </n-button>
      <n-button
        size="small"
        type="primary"
        :loading="batchLoading"
        :disabled="!selected"
        @click="emit('batch-generate')"
      >
        批量生成{{ scopeLabel }}（{{ selected }}）
      </n-button>
    </template>

  </StageCard>

  <!-- 本批次逐项清单：用户不打开控制台也能知道具体哪一项失败、为什么失败 -->
  <details v-if="batchResults.length" class="batch-list">
    <summary>
      本批次清单（成功 {{ okCount }}<template v-if="failCount"> / 失败 {{ failCount }}</template>）
    </summary>
    <ul>
      <li v-for="r in batchResults" :key="`${r.kind}:${r.id}`" :class="{ 'is-fail': !r.ok }">
        <span class="batch-name">{{ r.name }}</span>
        <span class="batch-unit">{{ r.unit }}</span>
        <span class="batch-state">{{ r.ok ? '已提交' : `失败：${r.error || '未知错误'}` }}</span>
      </li>
    </ul>
  </details>
</template>

<style scoped>
.batch-controls {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2) var(--sp-3);
  flex: 1 1 auto;
  min-width: 0;
}
.wf-pick {
  min-width: 170px;
  max-width: 260px;
  flex: 0 1 210px;
}
/* 「全选 + 已选 X / Y」作为一个不可拆分的整体，已选始终紧跟在全选框右侧。
   「已选 X / Y」用全局 .stage-sel（三页共用一份口径）。 */
.sel-group {
  display: inline-flex;
  align-items: center;
  gap: var(--sp-2);
  flex: 0 0 auto;
  white-space: nowrap;
}
/* 失败项：红色文字 + 「重试失败项」次按钮成组出现，
   与主按钮之间由 StageCard 的 actions gap 隔开。 */
.failed {
  font-size: 13px;
  color: var(--danger-text);
}

.comfy-hint {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12px;
  color: var(--warning-text, #b7791f);
  white-space: nowrap;
}
.comfy-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--warning-text, #d69e2e);
}
.comfy-hint.is-danger {
  color: var(--danger-text);
}
.comfy-hint.is-danger .comfy-dot {
  background: var(--danger-text);
  animation: comfy-blink 1s ease-in-out infinite;
}
@keyframes comfy-blink {
  50% { opacity: 0.25; }
}

/* 批次明细：默认收起，展开后逐项列出名称/类型/结果与失败原因 */
.batch-list {
  margin-top: var(--sp-2);
  padding: var(--sp-2) var(--sp-3);
  font-size: 12px;
  color: var(--text-secondary);
  background: var(--bg-panel);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
}
.batch-list summary {
  cursor: pointer;
  color: var(--text-secondary);
}
.batch-list ul {
  margin: var(--sp-2) 0 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-height: 180px;
  overflow: auto;
}
.batch-list li {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
}
.batch-name {
  min-width: 0;
  flex: 0 1 40%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-primary);
}
.batch-unit {
  flex: none;
  color: var(--text-tertiary);
}
.batch-state {
  flex: 1;
  min-width: 0;
  text-align: right;
  color: var(--success-text, var(--text-secondary));
}
.batch-list li.is-fail .batch-state {
  color: var(--danger-text);
}

/* 窄屏：工作流选择器不再独占整行（独占会把卡片撑到 180px），
   改为与全选/计数同排的弹性项；宽度下限降到 130px 以适配 390 视口。 */
@media (max-width: 768px) {
  .batch-controls {
    flex: 1 1 100%;
  }
  .wf-pick {
    flex: 1 1 130px;
    min-width: 130px;
    max-width: none;
  }
}
</style>
