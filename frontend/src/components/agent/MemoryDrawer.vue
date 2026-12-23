<script setup lang="ts">
/**
 * 记忆抽屉（Phase F · F4）
 *
 * 列表 / 筛选 / 编辑 / 删除 / 确认候选，全部走后端管理接口：
 * - GET    /api/agent/memories
 * - PATCH  /api/agent/memories/{id}   （改内容 = supersede；改过期时间）
 * - DELETE /api/agent/memories/{id}   （软删除）
 * - POST   /api/agent/memories/{id}/confirm（candidate → active）
 *
 * 展示口径与后端一致：status 标签、use_count / last_used_at 生命周期观察字段。
 */
import { computed, ref, watch } from 'vue'
import { useMessage } from 'naive-ui'
import { NButton, NIcon, NInput, NSelect, NSpin, NTag } from 'naive-ui'
import { CheckmarkOutline, CloseOutline, CreateOutline, RefreshOutline, TimeOutline } from '@vicons/ionicons5'
import {
  confirmAgentMemory,
  deleteAgentMemory,
  listAgentMemories,
  patchAgentMemory,
} from '@/api/agentGoal'
import type { AgentMemoryItem, MemoryStatus, MemoryType } from '@/api/agentGoal'

const props = defineProps<{
  /** 当前项目上下文（null = 只显示全局记忆，与检索隔离规则一致） */
  projectId: string | null
  /** 抽屉可见性（v-model） */
  modelValue: boolean
}>()

const emit = defineEmits<{ (e: 'update:modelValue', v: boolean): void }>()

const tip = useMessage()
const loading = ref(false)
const items = ref<AgentMemoryItem[]>([])
const error = ref('')

/* ── 筛选（默认 active；含全部状态时一并展示候选与软删除） ── */
const typeFilter = ref<MemoryType | ''>('')
const statusFilter = ref<MemoryStatus | ''>('')

const typeOptions = [
  { label: '全部类型', value: '' },
  { label: '项目记忆', value: 'project' },
  { label: '用户偏好', value: 'preference' },
  { label: '经验规则', value: 'experience' },
]
const statusOptions = [
  { label: '生效中', value: '' },
  { label: '候选（待确认）', value: 'candidate' },
  { label: '已被替代', value: 'superseded' },
  { label: '已删除', value: 'deleted' },
]

async function refresh(): Promise<void> {
  loading.value = true
  error.value = ''
  try {
    const res = await listAgentMemories({
      project_id: props.projectId ?? undefined,
      type: typeFilter.value || undefined,
      status: statusFilter.value || undefined,
      limit: 200,
    })
    items.value = res.items
  } catch (e) {
    error.value = e instanceof Error ? e.message : '加载失败'
  } finally {
    loading.value = false
  }
}

watch(
  () => props.modelValue,
  (v) => {
    if (v) void refresh()
  },
)
watch([typeFilter, statusFilter], () => {
  if (props.modelValue) void refresh()
})

/* ── 展示辅助 ── */
const typeLabel: Record<MemoryType, string> = {
  project: '项目记忆',
  preference: '用户偏好',
  experience: '经验规则',
}
const statusTag: Record<MemoryStatus, { label: string; type: 'success' | 'warning' | 'default' | 'error' }> = {
  active: { label: '生效中', type: 'success' },
  candidate: { label: '候选', type: 'warning' },
  superseded: { label: '已替代', type: 'default' },
  deleted: { label: '已删除', type: 'error' },
}

function fmtTime(iso: string | null): string {
  if (!iso) return '—'
  try {
    return new Date(iso).toLocaleString('zh-CN', { hour12: false })
  } catch {
    return iso
  }
}

const visibleCount = computed(() => items.value.length)

/* ── 编辑（内容修改 = supersede，旧记录保留） ── */
const editingId = ref<string | null>(null)
const editText = ref('')
const editExpires = ref('')
const saving = ref(false)

function startEdit(m: AgentMemoryItem): void {
  editingId.value = m.id
  editText.value = m.content
  editExpires.value = m.expires_at ? m.expires_at.slice(0, 16) : ''
}

function cancelEdit(): void {
  editingId.value = null
  editText.value = ''
  editExpires.value = ''
}

async function saveEdit(): Promise<void> {
  const id = editingId.value
  if (!id) return
  const content = editText.value.trim()
  if (!content) {
    tip.warning('记忆内容不能为空')
    return
  }
  saving.value = true
  try {
    const payload: { content?: string; expires_at?: string; clear_expires_at?: boolean } = {
      content,
    }
    if (editExpires.value) {
      payload.expires_at = new Date(editExpires.value).toISOString()
    } else {
      payload.clear_expires_at = true
    }
    const res = await patchAgentMemory(id, payload)
    tip.success(res.replaced ? '已保存（旧记忆保留替代记录）' : '已保存')
    cancelEdit()
    await refresh()
  } catch (e) {
    tip.error(e instanceof Error ? e.message : '保存失败（疑似敏感内容会被拒绝）')
  } finally {
    saving.value = false
  }
}

/* ── 删除 / 确认 ── */
const busyId = ref<string | null>(null)

async function remove(m: AgentMemoryItem): Promise<void> {
  busyId.value = m.id
  try {
    await deleteAgentMemory(m.id)
    tip.success('已删除（软删除，不再注入）')
    await refresh()
  } catch (e) {
    tip.error(e instanceof Error ? e.message : '删除失败')
  } finally {
    busyId.value = null
  }
}

async function confirmCandidate(m: AgentMemoryItem): Promise<void> {
  busyId.value = m.id
  try {
    await confirmAgentMemory(m.id)
    tip.success('已确认，开始生效')
    await refresh()
  } catch (e) {
    tip.error(e instanceof Error ? e.message : '确认失败')
  } finally {
    busyId.value = null
  }
}

function close(): void {
  emit('update:modelValue', false)
}
</script>

<template>
  <Teleport to="body">
    <div v-if="modelValue" class="memory-drawer-mask" @click.self="close">
      <aside class="memory-drawer" role="dialog" aria-label="长期记忆管理">
        <header class="memory-head">
          <div class="memory-head-title">
            <NIcon :component="TimeOutline" :size="18" aria-hidden="true" />
            <span>长期记忆</span>
            <NTag size="tiny" :bordered="false">{{ visibleCount }} 条</NTag>
          </div>
          <div class="memory-head-actions">
            <NButton size="tiny" quaternary :loading="loading" @click="refresh">
              <template #icon><NIcon :component="RefreshOutline" :size="14" /></template>
              刷新
            </NButton>
            <button type="button" class="memory-icon-btn" aria-label="关闭" @click="close">
              <NIcon :component="CloseOutline" :size="16" />
            </button>
          </div>
        </header>

        <p class="memory-scope">
          {{ projectId ? '当前项目 + 全局偏好' : '全局记忆（未选择项目）' }}
        </p>

        <div class="memory-filters">
          <NSelect v-model:value="typeFilter" size="small" :options="typeOptions" class="memory-filter" />
          <NSelect v-model:value="statusFilter" size="small" :options="statusOptions" class="memory-filter" />
        </div>

        <div class="memory-body">
          <div v-if="loading && !items.length" class="memory-state"><NSpin size="small" /></div>
          <p v-else-if="error" class="memory-error">
            加载失败：{{ error }}
            <a href="#" @click.prevent="refresh">重试</a>
          </p>
          <p v-else-if="!items.length" class="memory-empty">没有符合条件的记忆</p>
          <ul v-else class="memory-list">
            <li v-for="m in items" :key="m.id" class="memory-item" :class="{ deleted: m.status === 'deleted' }">
              <div class="memory-item-head">
                <NTag size="tiny" :bordered="false">{{ typeLabel[m.memory_type] || m.memory_type }}</NTag>
                <NTag size="tiny" :bordered="false" :type="statusTag[m.status]?.type ?? 'default'">
                  {{ statusTag[m.status]?.label ?? m.status }}
                </NTag>
                <NTag v-if="m.source === 'user'" size="tiny" :bordered="false" type="info">用户保存</NTag>
                <span class="memory-meta">
                  使用 {{ m.use_count }} 次 · {{ fmtTime(m.last_used_at) }}
                </span>
              </div>

              <template v-if="editingId === m.id">
                <NInput
                  v-model:value="editText"
                  type="textarea"
                  size="small"
                  :autosize="{ minRows: 2, maxRows: 5 }"
                  maxlength="500"
                  placeholder="修改记忆内容（保存后旧记录保留替代链）"
                />
                <div class="memory-item-actions">
                  <input
                    v-model="editExpires"
                    type="datetime-local"
                    class="memory-expires-input"
                    aria-label="过期时间"
                  />
                  <NButton size="tiny" type="primary" :loading="saving" @click="saveEdit">
                    <template #icon><NIcon :component="CheckmarkOutline" :size="14" /></template>
                    保存
                  </NButton>
                  <NButton size="tiny" quaternary @click="cancelEdit">取消</NButton>
                </div>
              </template>
              <template v-else>
                <p class="memory-content" :title="m.content">{{ m.content }}</p>
                <p v-if="m.expires_at" class="memory-expires">过期时间：{{ fmtTime(m.expires_at) }}</p>
                <div class="memory-item-actions">
                  <template v-if="m.status === 'candidate'">
                    <NButton size="tiny" type="primary" :loading="busyId === m.id" @click="confirmCandidate(m)">
                      确认生效
                    </NButton>
                  </template>
                  <template v-if="m.status !== 'deleted' && m.status !== 'superseded'">
                    <button
                      type="button"
                      class="memory-icon-btn"
                      aria-label="编辑"
                      title="编辑（内容修改会保留替代记录）"
                      @click="startEdit(m)"
                    >
                      <NIcon :component="CreateOutline" :size="15" />
                    </button>
                    <button
                      type="button"
                      class="memory-icon-btn is-danger"
                      aria-label="删除"
                      title="删除（软删除，不再注入）"
                      :disabled="busyId === m.id"
                      @click="remove(m)"
                    >
                      <NIcon :component="CloseOutline" :size="15" />
                    </button>
                  </template>
                </div>
              </template>
            </li>
          </ul>
        </div>
      </aside>
    </div>
  </Teleport>
</template>

<style scoped>
.memory-drawer-mask {
  position: fixed;
  inset: 0;
  z-index: 1200;
  background: rgb(0 0 0 / 0.3);
  display: flex;
  justify-content: flex-end;
}

.memory-drawer {
  display: flex;
  flex-direction: column;
  width: min(420px, 92vw);
  height: 100%;
  background: var(--bg-primary, #fff);
  border-left: 1px solid var(--border-color, #e0e0e0);
  box-shadow: -4px 0 16px rgb(0 0 0 / 0.08);
}

.memory-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: var(--sp-3, 12px) var(--sp-4, 16px);
  border-bottom: 1px solid var(--border-color, #eee);
}

.memory-head-title {
  display: flex;
  align-items: center;
  gap: var(--sp-2, 8px);
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary, #222);
}

.memory-head-actions {
  display: flex;
  align-items: center;
  gap: var(--sp-2, 8px);
}

.memory-scope {
  margin: 0;
  padding: var(--sp-2, 8px) var(--sp-4, 16px);
  font-size: 12px;
  color: var(--text-tertiary, #999);
}

.memory-filters {
  display: flex;
  gap: var(--sp-2, 8px);
  padding: 0 var(--sp-4, 16px) var(--sp-2, 8px);
}

.memory-filter {
  flex: 1;
  min-width: 0;
}

.memory-body {
  flex: 1;
  overflow-y: auto;
  padding: var(--sp-2, 8px) var(--sp-4, 16px) var(--sp-4, 16px);
}

.memory-state {
  display: flex;
  justify-content: center;
  padding: var(--sp-8, 32px) 0;
}

.memory-error {
  color: var(--state-danger, #d03050);
  font-size: 13px;
}

.memory-error a {
  color: var(--brand-primary, #2080f0);
  margin-left: var(--sp-2, 8px);
}

.memory-empty {
  text-align: center;
  color: var(--text-tertiary, #999);
  padding: var(--sp-8, 32px) 0;
  font-size: 13px;
}

.memory-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--sp-2, 8px);
}

.memory-item {
  border: 1px solid var(--border-color, #eee);
  border-radius: var(--radius-md, 6px);
  padding: var(--sp-2, 8px) var(--sp-3, 12px);
}

.memory-item.deleted {
  opacity: 0.55;
}

.memory-item-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-1, 4px);
  margin-bottom: var(--sp-1, 4px);
}

.memory-meta {
  margin-left: auto;
  font-size: 11px;
  color: var(--text-tertiary, #aaa);
}

.memory-content {
  margin: 0;
  font-size: 13px;
  line-height: 1.5;
  color: var(--text-primary, #222);
  white-space: pre-wrap;
  word-break: break-all;
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.memory-expires {
  margin: var(--sp-1, 4px) 0 0;
  font-size: 11px;
  color: var(--state-warning, #f0a020);
}

.memory-item-actions {
  display: flex;
  align-items: center;
  gap: var(--sp-2, 8px);
  margin-top: var(--sp-1, 4px);
}

.memory-expires-input {
  margin-left: auto;
  font-size: 12px;
  padding: 2px 6px;
  border: 1px solid var(--border-color, #ddd);
  border-radius: 4px;
  background: var(--bg-primary, #fff);
  color: var(--text-primary, #222);
}

.memory-icon-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border: none;
  border-radius: var(--radius-sm, 4px);
  background: transparent;
  color: var(--text-secondary, #666);
  cursor: pointer;
}

.memory-icon-btn:hover {
  background: var(--bg-soft, #f5f5f5);
  color: var(--text-primary, #222);
}

.memory-icon-btn.is-danger:hover {
  color: var(--state-danger, #d03050);
}
</style>
