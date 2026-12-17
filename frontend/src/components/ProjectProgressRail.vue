<script setup lang="ts">
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { NIcon } from 'naive-ui'
import { AlertCircle, Checkmark, LockClosedOutline } from '@vicons/ionicons5'
import { useProjectFlow } from '@/composables/useProjectFlow'
import { STAGE_LABELS } from '@/constants/stages'
import { usePreferencesStore } from '@/stores/preferences'

const props = defineProps<{ projectId: string }>()
const route = useRoute()
const router = useRouter()
const prefs = usePreferencesStore()
const isCyan = computed(() => prefs.theme === 'cyan')

/**
 * 制作流程竖列：6 个独立步骤（剧本 / 解析 / 资产库 / 分镜图 / 分镜看板 / 合成与导出）。
 *
 * 状态口径唯一来源是 useProjectFlow —— 与页内共用同一份 Query 缓存，
 * 刷新页面、直接访问 /parse 都能得到正确状态，不依赖内存里的 store。
 * 「解析」已从剧本阶段的子步骤独立成节点（2026-11-20），因此不再有
 * 「按路由回落到所属父步骤」的逻辑，/parse 高亮 02 解析。
 */
const routeName = computed(() => String(route.name ?? ''))
const { steps: stepMap, activeKey, project } = useProjectFlow(
  computed(() => props.projectId),
  routeName,
)

/** 有序步骤数组：显式排序，避免对象键序被误改 */
const ORDER = ['script', 'parse', 'assets', 'storyboard-images', 'storyboard', 'compose'] as const
const steps = computed(() => ORDER.map((k) => stepMap.value[k]))

const stageText = computed(
  () => STAGE_LABELS[project.value?.current_stage ?? ''] ?? project.value?.current_stage ?? '',
)

function goStep(key: string) {
  void router.push(`/project/${props.projectId}/${key}`)
}

/**
 * 锁定态按钮的可访问名称：真 disabled 元素在很多浏览器里不派发 title 提示，
 * 因此把原因同时写进 aria-label，读屏用户也能知道「为什么点不动」。
 */
function ariaLabel(key: string, label: string, status: string, hint: string) {
  const i = ORDER.indexOf(key as (typeof ORDER)[number]) + 1
  const no = String(i).padStart(2, '0')
  if (status === 'locked') return `第 ${no} 步 ${label}（已锁定：${hint}）`
  const stateText =
    status === 'done' ? '已完成' : status === 'running' ? '进行中' : status === 'failed' ? '有失败待处理' : '未开始'
  return `第 ${no} 步 ${label}（${stateText}）`
}
</script>

<template>
  <aside class="progress-rail" aria-label="制作流程">
    <div class="rail-head">
      <span class="rail-title">制作流程</span>
      <span v-if="stageText" class="rail-stage">
        <span class="rail-stage-key">{{ isCyan ? '进度' : '当前阶段' }}</span>{{ stageText }}
      </span>
    </div>

    <ol class="rail-steps">
      <li
        v-for="(s, i) in steps"
        :key="s.key"
        class="rail-step"
        :class="[`is-${s.status}`, { 'is-active': activeKey === s.key }]"
      >
        <!-- 锁定步骤用真 disabled（不是只改样式），并保留 aria-disabled 供辅助技术识别 -->
        <button
          type="button"
          class="step-hit"
          :disabled="s.status === 'locked'"
          :aria-disabled="s.status === 'locked' || undefined"
          :aria-current="activeKey === s.key ? 'page' : undefined"
          :title="s.status === 'locked' ? s.hint : undefined"
          :aria-label="ariaLabel(s.key, s.label, s.status, s.hint)"
          @click="goStep(s.key)"
        >
          <span class="step-index">{{ String(i + 1).padStart(2, '0') }}</span>
          <span class="step-label">{{ s.label }}</span>
          <!-- 行尾状态标记：形状区分（勾 / 脉冲点 / 警示三角），不只靠颜色 -->
          <n-icon
            v-if="s.status === 'done'"
            class="step-mark is-done"
            :component="Checkmark"
            :size="13"
            aria-hidden="true"
          />
          <span v-else-if="s.status === 'running'" class="step-mark is-running" aria-hidden="true" />
          <n-icon
            v-else-if="s.status === 'failed'"
            class="step-mark is-failed"
            :component="AlertCircle"
            :size="13"
            aria-hidden="true"
          />
          <!-- 锁定：锁图标让「点不动」在形状上可读，不必靠悬停才发现原因 -->
          <n-icon
            v-else-if="s.status === 'locked'"
            class="step-mark is-locked"
            :component="LockClosedOutline"
            :size="12"
            aria-hidden="true"
          />
        </button>
      </li>
    </ol>
  </aside>
</template>

<style scoped>
.progress-rail {
  width: var(--app-rail-width, 220px);
  flex-shrink: 0;
  padding: var(--sp-6) var(--sp-4);
  background: var(--bg-sunken);
  border-right: 1px solid var(--border-subtle);
  display: flex;
  flex-direction: column;
  gap: var(--sp-5);
}

.rail-head {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 0 var(--sp-2);
}

.rail-title {
  display: flex;
  align-items: center;
  gap: 7px;
  font-family: var(--font-display);
  font-size: 13px;
  font-weight: 600;
  letter-spacing: 0.1em;
  color: var(--text-secondary);
}
/* 标题前的钨丝小方块：整列唯一常驻的彩色标记 */
.rail-title::before {
  content: '';
  width: 6px;
  height: 6px;
  border-radius: 1px;
  background: var(--brand-primary);
}

.rail-stage {
  display: inline-flex;
  align-items: baseline;
  gap: 5px;
  font-size: 12px;
  color: var(--text-primary);
}
.rail-stage-key {
  font-size: 11px;
  color: var(--text-tertiary);
}

.rail-steps {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.rail-step {
  position: relative;
}

/* 竖向连接线：从本步序号中心连到下一步，已完成段用暖铜色 */
.rail-step:not(:last-child)::after {
  content: '';
  position: absolute;
  left: calc(var(--sp-2) + 16px);
  top: 32px;
  bottom: -4px;
  width: 1px;
  background: var(--border-subtle);
}

.rail-step.is-done:not(:last-child)::after {
  background: var(--brand-deep);
}

.step-hit {
  appearance: none;
  position: relative;
  width: 100%;
  background: none;
  border: 0;
  font-family: inherit;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 6px var(--sp-2);
  min-height: 34px;
  border-radius: var(--radius);
  cursor: pointer;
  text-align: left;
  color: var(--text-secondary);
  transition:
    color var(--transition-fast),
    background-color var(--transition-fast),
    box-shadow var(--transition-fast);
}

.step-hit:hover:not(:disabled) {
  color: var(--text-primary);
  background: var(--overlay-hover);
}

.step-hit:focus-visible {
  outline: none;
  box-shadow: var(--focus-ring);
}

/* 序号：不再套方块底，直接走设备读数式的等宽数字，纵向排成时间刻度 */
.step-index {
  flex-shrink: 0;
  width: 32px;
  text-align: center;
  font-family: var(--font-mono);
  font-size: 11.5px;
  line-height: 1;
  font-variant-numeric: tabular-nums;
  color: var(--text-tertiary);
  transition: color var(--transition-fast);
}

.step-label {
  font-size: 13.5px;
  letter-spacing: 0.01em;
  white-space: nowrap;
}

.step-mark {
  margin-left: auto;
  flex-shrink: 0;
}
.step-mark.is-done {
  color: var(--state-success);
}
.step-mark.is-failed {
  color: var(--danger-text);
}
.step-mark.is-locked {
  color: var(--text-disabled);
}
/* 进行中：脉冲点 */
.step-mark.is-running {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--brand-primary);
  animation: step-pulse 1.6s ease-in-out infinite;
}
@keyframes step-pulse {
  0%,
  100% {
    box-shadow: 0 0 0 0 var(--brand-line);
  }
  50% {
    box-shadow: 0 0 0 4px var(--brand-soft);
  }
}
@media (prefers-reduced-motion: reduce) {
  .step-mark.is-running {
    animation: none;
  }
}

.rail-step.is-done .step-index {
  color: var(--state-success);
}
.rail-step.is-done .step-label {
  color: var(--text-secondary);
}

.rail-step.is-running .step-index {
  color: var(--brand-hover);
}
.rail-step.is-running .step-label {
  color: var(--text-primary);
}

.rail-step.is-failed .step-label {
  color: var(--danger-text);
}
.rail-step.is-failed .step-index {
  color: var(--danger-text);
}

.rail-step.is-todo .step-index {
  color: var(--text-disabled);
}
.rail-step.is-todo .step-label {
  color: var(--text-tertiary);
}
.rail-step.is-todo .step-hit:hover .step-label {
  color: var(--text-primary);
}

.rail-step.is-locked .step-hit {
  cursor: not-allowed;
}
.rail-step.is-locked .step-index {
  color: var(--text-disabled);
}
.rail-step.is-locked .step-label {
  color: var(--text-disabled);
}

/* 当前步骤：暖色底 + 左侧钨丝竖条 + 下划线式的等宽编号高亮 */
.rail-step.is-active .step-hit {
  color: var(--text-primary);
  background: var(--brand-soft);
  box-shadow: inset 0 0 0 1px var(--brand-line);
}
.rail-step.is-active .step-hit::before {
  content: '';
  position: absolute;
  left: 0;
  top: 6px;
  bottom: 6px;
  width: 2px;
  border-radius: 1px;
  background: var(--brand-primary);
}
.rail-step.is-active .step-index {
  color: var(--brand-hover);
  font-weight: 600;
}
.rail-step.is-active .step-label {
  font-weight: 600;
}
.rail-step.is-active.is-failed .step-label {
  color: var(--danger-text);
}

/* 桌面收窄：只压窄竖列宽度，保持纵向流程；横向流程条要等 768 断点外层转纵向后再生效 */
@media (max-width: 1100px) {
  .progress-rail {
    width: 188px;
    padding: var(--sp-5) var(--sp-3);
  }
  .step-index {
    width: 26px;
  }
  .step-label {
    font-size: 13px;
  }
}

@media (max-width: 768px) {
  .progress-rail {
    width: 100%;
    flex-direction: row;
    align-items: center;
    gap: var(--sp-3);
    padding: var(--sp-2) var(--sp-3);
    border-right: none;
    border-bottom: 1px solid var(--border-subtle);
    overflow-x: auto;
  }
  .rail-head {
    display: none;
  }
  .rail-stage,
  .rail-step::after {
    display: none;
  }
  .rail-steps {
    flex-direction: row;
    gap: 2px;
  }
  .step-hit {
    padding: 6px 8px;
    min-height: 34px;
    width: auto;
    white-space: nowrap;
  }
  .rail-step.is-active .step-hit::before {
    display: none;
  }
  .step-index {
    display: none;
  }
  .step-label {
    font-size: 12px;
  }
  .step-mark {
    margin-left: 4px;
  }
}

@media (max-width: 480px) {
  .rail-steps {
    flex-wrap: wrap;
    gap: 2px 4px;
  }
  .step-hit {
    padding: 5px 7px;
    min-height: 30px;
  }
  .step-label {
    font-size: 11.5px;
  }
}

/* ============================================================
   主题：电青 · 监看室（旧版流程栏）
   序号回到方块底、标题无钨丝方块、连接线按 24px 序号盒居中。
   ============================================================ */
:root[data-theme='cyan'] .progress-rail {
  padding: var(--sp-6) var(--sp-3);
  gap: var(--sp-5);
}
:root[data-theme='cyan'] .rail-head {
  gap: 4px;
}
:root[data-theme='cyan'] .rail-title {
  display: block;
  font-family: var(--font-ui);
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.1em;
  text-transform: uppercase;
  color: var(--text-secondary);
}
:root[data-theme='cyan'] .rail-title::before {
  display: none;
}
:root[data-theme='cyan'] .rail-stage {
  gap: 4px;
  font-size: 12.5px;
  color: var(--brand-primary);
  letter-spacing: 0.01em;
}
:root[data-theme='cyan'] .rail-stage-key {
  font-size: 10.5px;
  color: var(--text-tertiary);
  letter-spacing: 0.02em;
}
:root[data-theme='cyan'] .rail-steps {
  gap: 2px;
}
:root[data-theme='cyan'] .rail-step:not(:last-child)::after {
  left: calc(var(--sp-2) + 12px);
  top: 32px;
  bottom: -4px;
}
:root[data-theme='cyan'] .step-hit {
  gap: 10px;
  padding: 6px var(--sp-2);
  min-height: 32px;
  border-radius: var(--radius-md);
  color: var(--text-secondary);
  transition:
    color var(--transition-fast),
    background-color var(--transition-fast);
}
:root[data-theme='cyan'] .step-hit:hover:not(:disabled) {
  color: var(--text-primary);
  background: var(--overlay-hover);
}
:root[data-theme='cyan'] .step-index {
  width: 24px;
  height: 24px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  text-align: center;
  font-family: var(--font-mono);
  font-size: 10.5px;
  line-height: 1;
  color: var(--text-tertiary);
  background: var(--bg-panel);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  transition:
    color var(--transition-fast),
    background-color var(--transition-fast),
    border-color var(--transition-fast);
}
:root[data-theme='cyan'] .step-label {
  font-size: 13.5px;
  letter-spacing: 0.01em;
}
:root[data-theme='cyan'] .step-mark.is-done {
  color: var(--brand-primary);
}
:root[data-theme='cyan'] .rail-step.is-done .step-index {
  color: var(--brand-primary);
  border-color: var(--brand-line);
  background: var(--brand-soft);
}
:root[data-theme='cyan'] .rail-step.is-done .step-label {
  color: var(--text-secondary);
}
:root[data-theme='cyan'] .rail-step.is-running .step-index {
  color: var(--brand-hover);
  border-color: var(--brand-line);
  background: var(--brand-soft);
}
:root[data-theme='cyan'] .rail-step.is-running .step-label {
  color: var(--text-primary);
}
:root[data-theme='cyan'] .rail-step.is-failed .step-label {
  color: var(--danger-text);
}
:root[data-theme='cyan'] .rail-step.is-failed .step-index {
  color: var(--danger-text);
  border-color: var(--danger-line);
  background: var(--danger-soft);
}
:root[data-theme='cyan'] .rail-step.is-todo .step-index {
  color: var(--text-disabled);
  background: transparent;
  border-color: var(--border-subtle);
}
:root[data-theme='cyan'] .rail-step.is-todo .step-label {
  color: var(--text-tertiary);
}
:root[data-theme='cyan'] .rail-step.is-todo .step-hit:hover .step-label {
  color: var(--text-primary);
}
:root[data-theme='cyan'] .rail-step.is-locked .step-index {
  color: var(--text-disabled);
  background: transparent;
  border-color: var(--border-subtle);
  border-style: dashed;
}
:root[data-theme='cyan'] .rail-step.is-locked .step-label {
  color: var(--text-disabled);
}
:root[data-theme='cyan'] .rail-step.is-active .step-hit {
  color: var(--text-primary);
  background: var(--brand-soft);
  box-shadow: inset 0 0 0 1px var(--brand-line);
}
:root[data-theme='cyan'] .rail-step.is-active .step-hit::before {
  top: 7px;
  bottom: 7px;
  width: 2px;
  border-radius: var(--radius-pill);
  background: var(--brand-gradient);
}
:root[data-theme='cyan'] .rail-step.is-active .step-index {
  color: var(--text-on-brand);
  background: var(--brand-primary);
  border-color: var(--brand-primary);
  font-weight: 700;
}
:root[data-theme='cyan'] .rail-step.is-active .step-label {
  font-weight: 600;
}
:root[data-theme='cyan'] .rail-step.is-active.is-failed .step-label {
  color: var(--danger-text);
}

@media (max-width: 768px) {
  :root[data-theme='cyan'] .progress-rail {
    padding: var(--sp-2) var(--sp-3);
  }
  :root[data-theme='cyan'] .step-hit {
    min-height: 34px;
    padding: 6px 8px;
  }
  :root[data-theme='cyan'] .rail-step.is-active .step-hit::before {
    display: none;
  }
}
@media (max-width: 480px) {
  :root[data-theme='cyan'] .progress-rail {
    padding: var(--sp-2);
  }
  :root[data-theme='cyan'] .step-hit {
    padding: 5px 6px;
    min-height: 30px;
  }
  :root[data-theme='cyan'] .step-label {
    font-size: 11.5px;
  }
}
</style>
