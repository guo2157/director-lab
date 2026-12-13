<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  NAlert,
  NButton,
  NCard,
  NEmpty,
  NInput,
  NModal,
  NSelect,
  NSpin,
  NTag,
} from 'naive-ui'
import type { ContinuityIssue, SeriesScript } from '@/types/series'

type ScriptEvent = Record<string, any>

const props = defineProps<{
  script: SeriesScript | null
  scripts: SeriesScript[]
  episodeNumber: number
  issues: ContinuityIssue[]
  issuesStatus: string
  stateVersion: number
  saving: boolean
  extracting: boolean
  confirming: boolean
  checking: boolean
  regenerating: boolean
}>()

const emit = defineEmits<{
  'select-version': [id: string]
  save: [content: string]
  regenerate: [idea: string]
  extract: []
  'update-facts': [events: ScriptEvent[]]
  confirm: [payload: { allowEmptyFacts: boolean; riskOverrideReason: string | null }]
  expand: []
  check: []
}>()

const content = ref('')
const events = ref<ScriptEvent[]>([])
const regenerateIdea = ref('')
const showRegenerate = ref(false)
const showRisk = ref(false)
const showEmpty = ref(false)
const riskReason = ref('')

watch(
  () => props.script?.id,
  () => {
    content.value = props.script?.content ?? ''
    events.value = JSON.parse(
      JSON.stringify((props.script?.validation_result?.events as ScriptEvent[] | undefined) ?? []),
    )
  },
  { immediate: true },
)

watch(
  () => props.script?.validation_result,
  (value) => {
    events.value = JSON.parse(JSON.stringify((value?.events as ScriptEvent[] | undefined) ?? []))
  },
)

const versionOptions = computed(() =>
  props.scripts.map((s) => ({
    label: `v${s.version} · ${statusLabel(s.status)}${s.is_outline ? ' · 大纲' : ''}`,
    value: s.id,
  })),
)

const isOutline = computed(() => Boolean(props.script?.is_outline))
const dirty = computed(() => (props.script?.content ?? '') !== content.value)
const factsDirty = computed(() => {
  const origin = JSON.stringify((props.script?.validation_result?.events as ScriptEvent[] | undefined) ?? [])
  return origin !== JSON.stringify(events.value)
})
const errorIssues = computed(() => props.issues.filter((i) => String(i.severity) === 'error'))
const warningIssues = computed(() => props.issues.filter((i) => String(i.severity) === 'warning'))
const factsStatus = computed(() => props.script?.facts_status ?? 'pending')
const canConfirm = computed(() => {
  if (!props.script) return false
  if (isOutline.value) return false
  return factsStatus.value !== 'pending'
})
const unknownCharacters = computed(
  () => ((props.script?.validation_result?.unknown_characters as string[] | undefined) ?? []),
)
const threadUpdates = computed(
  () => ((props.script?.validation_result?.plot_thread_updates as ScriptEvent[] | undefined) ?? []),
)
const statePatch = computed(
  () => ((props.script?.validation_result?.state_patch as Record<string, any> | undefined) ?? {}),
)

function statusLabel(status: string): string {
  const map: Record<string, string> = {
    draft: '草稿',
    analyzing: '生成中',
    awaiting_review: '待审核',
    confirmed: '已确认',
    superseded: '旧版本',
    rejected: '已退回',
    needs_review: '需复核',
  }
  return map[status] ?? status
}

function severityType(severity: string): 'error' | 'warning' | 'info' {
  if (severity === 'error') return 'error'
  if (severity === 'warning') return 'warning'
  return 'info'
}

function patchEvent(index: number, key: string, value: unknown) {
  events.value = events.value.map((item, i) => (i === index ? { ...item, [key]: value } : item))
}

function removeEvent(index: number) {
  events.value = events.value.filter((_, i) => i !== index)
}

function addEvent() {
  events.value = [
    ...events.value,
    {
      event_key: `ev_user_${Date.now()}`,
      event_type: 'other',
      title: '新事件',
      description: '',
      importance: 3,
      fact_status: 'proposed',
    },
  ]
}

function saveFacts() {
  emit('update-facts', events.value)
}

function requestConfirm() {
  if (!canConfirm.value) return
  if (events.value.length === 0) {
    showEmpty.value = true
    return
  }
  if (errorIssues.value.length) {
    showRisk.value = true
    return
  }
  emit('confirm', { allowEmptyFacts: false, riskOverrideReason: null })
}

function confirmEmpty() {
  showEmpty.value = false
  emit('confirm', { allowEmptyFacts: true, riskOverrideReason: null })
}

function confirmRisk() {
  showRisk.value = false
  emit('confirm', {
    allowEmptyFacts: events.value.length === 0,
    riskOverrideReason: riskReason.value.trim() || null,
  })
  riskReason.value = ''
}

function regenerate() {
  emit('regenerate', regenerateIdea.value.trim())
  showRegenerate.value = false
}
</script>

<template>
  <div class="review-panel">
    <div v-if="!props.script" class="state-box">
      <n-empty description="还没有剧本版本，请先回到构思生成剧本" />
    </div>

    <template v-else>
      <div class="review-head">
        <div class="version-picker">
          <span class="field-label">版本</span>
          <n-select
            :value="props.script.id"
            :options="versionOptions"
            size="small"
            style="width: 220px"
            @update:value="(v: string) => emit('select-version', v)"
          />
          <n-tag size="tiny" :type="factsStatus === 'pending' ? 'warning' : 'success'">
            事实：{{ factsStatus === 'pending' ? '待抽取' : factsStatus === 'reviewed' ? '已核对' : '已抽取' }}
          </n-tag>
        </div>
        <div class="head-actions">
          <n-button size="small" :loading="props.checking" @click="emit('check')">重新检查连续性</n-button>
          <n-button size="small" quaternary @click="showRegenerate = true">重新生成</n-button>
        </div>
      </div>

      <n-alert v-if="isOutline" type="info" :bordered="false">
        当前是大纲版本：先确认大纲，再生成完整剧本。
      </n-alert>

      <div class="split">
        <section class="editor-column">
          <div class="section-head">
            <span class="field-label">剧本正文（可直接编辑）</span>
            <n-button size="small" :loading="props.saving" :disabled="!dirty" @click="emit('save', content)">
              保存为新版本
            </n-button>
          </div>
          <n-input
            v-model:value="content"
            type="textarea"
            :autosize="{ minRows: 16, maxRows: 28 }"
            placeholder="剧本正文"
          />
          <div v-if="isOutline" class="outline-actions">
            <n-button type="primary" :loading="props.regenerating" @click="emit('expand')">
              按大纲生成完整剧本
            </n-button>
            <span class="hint">大纲会被保留，生成结果作为新版本</span>
          </div>
        </section>

        <section class="facts-column">
          <div class="section-head">
            <span class="field-label">确认后将写入的剧情事实</span>
            <div class="facts-actions">
              <n-button size="tiny" :loading="props.extracting" @click="emit('extract')">重新抽取</n-button>
              <n-button size="tiny" :disabled="!factsDirty" @click="saveFacts">保存事实</n-button>
            </div>
          </div>

          <div v-if="!events.length" class="facts-empty">
            <n-empty description="还没有剧情事实，可先抽取或手动添加" />
            <n-button size="small" @click="addEvent">手动添加事件</n-button>
          </div>
          <div v-else class="event-list">
            <div v-for="(event, index) in events" :key="event.event_key || index" class="event-item">
              <div class="event-head">
                <n-tag size="tiny">{{ String(event.event_type || 'other') }}</n-tag>
                <n-button text size="tiny" type="error" @click="removeEvent(index)">删除</n-button>
              </div>
              <n-input
                :value="String(event.title ?? '')"
                size="small"
                placeholder="事件标题"
                @update:value="(v: string) => patchEvent(index, 'title', v)"
              />
              <n-input
                :value="String(event.description ?? '')"
                size="small"
                placeholder="发生了什么（可空）"
                @update:value="(v: string) => patchEvent(index, 'description', v)"
              />
            </div>
            <n-button dashed size="small" block @click="addEvent">+ 添加事件</n-button>
          </div>

          <div v-if="Object.keys(statePatch).length" class="sub-block">
            <span class="field-label">状态变化</span>
            <pre class="json-block">{{ JSON.stringify(statePatch, null, 2) }}</pre>
          </div>
          <div v-if="threadUpdates.length" class="sub-block">
            <span class="field-label">伏笔推进</span>
            <div v-for="(item, index) in threadUpdates" :key="index" class="thread-line">
              {{ item.title }} · {{ item.action }}<span v-if="item.note">：{{ item.note }}</span>
            </div>
          </div>
          <div v-if="unknownCharacters.length" class="sub-block">
            <span class="field-label">新角色候选（需补进设定）</span>
            <div class="thread-tags">
              <n-tag v-for="name in unknownCharacters" :key="name" size="tiny" type="warning">{{ name }}</n-tag>
            </div>
          </div>

          <n-card v-if="props.issues.length" size="small" class="issue-card" title="连续性问题">
            <p class="hint">检查状态：{{ props.issuesStatus || '未检查' }}</p>
            <div v-for="(issue, index) in props.issues" :key="index" class="issue-item">
              <n-tag size="tiny" :type="severityType(String(issue.severity))">{{ issue.severity }}</n-tag>
              <span class="issue-message">{{ issue.message }}</span>
            </div>
          </n-card>

          <div class="confirm-zone">
            <p v-if="warningIssues.length" class="warn-line">
              有 {{ warningIssues.length }} 条警告，会写入下一集上下文
            </p>
            <p v-if="factsStatus === 'pending'" class="warn-line">
              先抽取或保存事实，才能确认本集
            </p>
            <n-button
              type="primary"
              size="large"
              block
              :loading="props.confirming"
              :disabled="!canConfirm"
              @click="requestConfirm"
            >
              确认第 {{ props.episodeNumber }} 集
            </n-button>
            <p class="hint">确认后写入正式剧情事实与连续性快照，后续集会据此续写。</p>
          </div>
        </section>
      </div>
    </template>

    <n-modal v-model:show="showRegenerate" preset="card" title="重新生成本集剧本" style="width: 520px">
      <n-input
        v-model:value="regenerateIdea"
        type="textarea"
        :autosize="{ minRows: 3, maxRows: 6 }"
        placeholder="补充要求（可空），例如：节奏更快，结尾更狠"
      />
      <template #footer>
        <div class="modal-footer">
          <n-button @click="showRegenerate = false">取消</n-button>
          <n-button type="primary" :loading="props.regenerating" @click="regenerate">重新生成</n-button>
        </div>
      </template>
    </n-modal>

    <n-modal v-model:show="showRisk" preset="card" title="存在阻断级连续性问题" style="width: 560px">
      <p class="risk-intro">以下问题会与已确认剧情冲突。你可以先修改剧本，或了解风险后仍确认。</p>
      <ul class="risk-list">
        <li v-for="issue in errorIssues" :key="issue.type + issue.message">{{ issue.message }}</li>
      </ul>
      <n-input
        v-model:value="riskReason"
        placeholder="仍继续的理由（可选，会记录）"
        maxlength="1000"
      />
      <template #footer>
        <div class="modal-footer">
          <n-button @click="showRisk = false">先改剧本</n-button>
          <n-button type="warning" :loading="props.confirming" @click="confirmRisk">
            了解风险，仍确认
          </n-button>
        </div>
      </template>
    </n-modal>

    <n-modal v-model:show="showEmpty" preset="card" title="本集没有剧情事实" style="width: 480px">
      <p>确认后本集不会写入任何剧情事件，后续集也无法引用本集事实。确定继续？</p>
      <template #footer>
        <div class="modal-footer">
          <n-button @click="showEmpty = false">再看看</n-button>
          <n-button type="warning" :loading="props.confirming" @click="confirmEmpty">
            仍然确认
          </n-button>
        </div>
      </template>
    </n-modal>
  </div>
</template>

<style scoped>
.review-panel {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
}
.review-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  flex-wrap: wrap;
}
.version-picker {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
}
.head-actions {
  display: flex;
  gap: 6px;
}
.field-label {
  font-size: 12px;
  color: var(--text-secondary);
}
.hint {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
.split {
  display: grid;
  grid-template-columns: minmax(0, 3fr) minmax(340px, 2fr);
  gap: var(--sp-4);
  align-items: start;
}
.editor-column,
.facts-column {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  min-width: 0;
}
.section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
}
.facts-actions {
  display: flex;
  gap: 6px;
}
.outline-actions {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
}
.event-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 360px;
  overflow: auto;
  padding-right: 2px;
}
.event-item {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: var(--sp-2);
  border: 1px solid var(--border-subtle);
  border-left: 2px solid var(--border-strong);
  border-radius: var(--radius);
  background: var(--bg-panel);
}
.event-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.facts-empty {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  align-items: flex-start;
}
.sub-block {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: var(--sp-2);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  background: var(--bg-sunken);
}
.thread-line {
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
}
.thread-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.issue-card {
  max-height: 280px;
  overflow: auto;
}
.issue-item {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  padding: 4px 0;
  border-bottom: 1px solid var(--border-subtle);
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
}
.issue-item:last-child {
  border-bottom: 0;
}
.issue-message {
  flex: 1;
}
.confirm-zone {
  margin-top: var(--sp-2);
  padding-top: var(--sp-3);
  border-top: 1px solid var(--border-subtle);
}
.warn-line {
  margin: 0 0 6px;
  font-size: 12px;
  color: var(--accent-amber);
}
.json-block {
  margin: 0;
  padding: var(--sp-2);
  border-radius: var(--radius);
  background: var(--bg-panel);
  font-family: var(--font-mono);
  font-size: 11px;
  line-height: 1.6;
  color: var(--text-secondary);
  max-height: 160px;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-all;
}
.modal-footer {
  display: flex;
  justify-content: flex-end;
  gap: var(--sp-2);
}
.risk-intro {
  margin: 0 0 var(--sp-2);
  font-size: 13px;
  line-height: 1.7;
  color: var(--text-secondary);
}
.risk-list {
  margin: 0 0 var(--sp-3);
  padding-left: 18px;
  font-size: 12px;
  line-height: 1.7;
  color: var(--text-primary);
}
.state-box {
  padding: var(--sp-10);
}
@media (max-width: 900px) {
  .split {
    grid-template-columns: 1fr;
  }
}
</style>
