<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { NButton, NInput, NInputNumber, useMessage } from 'naive-ui'
import SeriesShell from '@/components/series/SeriesShell.vue'
import SeriesProgressRail from '@/components/series/SeriesProgressRail.vue'
import type { FlowStep } from '@/components/series/SeriesProgressRail.vue'
import BatchJobPanel from '@/components/series/BatchJobPanel.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import StatusTag from '@/components/ui/StatusTag.vue'
import { getSeries } from '@/api/series'
import {
  confirmSeriesEntities,
  decideEntityMerges,
  extractSeriesEntities,
  listNovelEpisodes,
  listSeriesEntities,
  undoEntityMerge,
  updateSeriesEntity,
  updateSeriesTargets,
} from '@/api/seriesV3'
import type { SeriesEntityItem, SeriesTargetsPayload } from '@/types/seriesV3'

const props = defineProps<{ seriesId: string }>()
const message = useMessage()
const queryClient = useQueryClient()

const entitiesQuery = useQuery({
  queryKey: ['series-entities', computed(() => props.seriesId)],
  queryFn: () => listSeriesEntities(props.seriesId),
  enabled: computed(() => Boolean(props.seriesId)),
})
const episodesQuery = useQuery({
  queryKey: ['series-novel-episodes', computed(() => props.seriesId)],
  queryFn: () => listNovelEpisodes(props.seriesId, { page_size: 200 }),
  enabled: computed(() => Boolean(props.seriesId)),
})
const seriesQuery = useQuery({
  queryKey: ['series-targets', computed(() => props.seriesId)],
  queryFn: () => getSeries(props.seriesId),
  enabled: computed(() => Boolean(props.seriesId)),
})

const entities = computed(() => entitiesQuery.data.value?.items ?? [])
const pendingMerges = computed(() => entitiesQuery.data.value?.pending_merges ?? [])
const exactMerges = computed(() => entitiesQuery.data.value?.exact_merges ?? [])
const episodes = computed(() => episodesQuery.data.value?.items ?? [])
const withChapters = computed(() => episodes.value.filter((e) => (e.chapter_text || '').trim()))

const groups = computed(() => {
  const types: Array<'character' | 'scene' | 'prop'> = ['character', 'scene', 'prop']
  return types.map((type) => ({
    type,
    label: type === 'character' ? '角色' : type === 'scene' ? '场景' : '道具',
    items: entities.value.filter((e) => e.asset_type === type),
  }))
})

const draftCount = computed(() => entities.value.filter((e) => e.entity_status === 'draft').length)
const confirmedCount = computed(() => entities.value.filter((e) => e.entity_status === 'confirmed').length)
const allConfirmed = computed(() => entities.value.length > 0 && draftCount.value === 0)

const railSteps = computed<FlowStep[]>(() => [
  { key: 'import', no: '01', label: '导入', routeName: 'series-import', count: episodes.value.filter((e) => e.source_kind === 'import').length },
  { key: 'chapters', no: '02', label: '切章', routeName: 'series-chapters', count: episodes.value.length },
  { key: 'entities', no: '03', label: '实体表', routeName: 'series-entities', count: entities.value.length },
  { key: 'scripts', no: '04', label: '剧本', routeName: 'series-scripts' },
  { key: 'analysis', no: '05', label: '分析', routeName: 'series-analysis' },
  { key: 'assets', no: '06', label: '资产', routeName: 'series-assets' },
  { key: 'production', no: '07', label: '单集制作', routeName: 'series-episodes' },
])
const railLocks = computed<Record<string, string>>(() => {
  const locks: Record<string, string> = {}
  if (!episodes.value.length) {
    locks.entities = '请先导入章节'
    locks.scripts = '请先导入章节'
    locks.analysis = '请先导入章节'
    locks.assets = '请先导入章节'
    return locks
  }
  if (!allConfirmed.value) {
    const reason = entities.value.length ? '请先确认实体表' : '请先提取并确认实体表'
    locks.scripts = reason
    locks.analysis = '请先确认实体表并生成确认剧本'
    locks.assets = reason
  }
  const confirmedScripts = episodes.value.filter((e) => e.generation_status === 'confirmed').length
  if (allConfirmed.value && !confirmedScripts) locks.analysis = '请先确认剧本'
  return locks
})

/* ---------------- 提取 / 确认 ---------------- */
const extractJobId = ref<string | null>(null)
const extracting = ref(false)
const confirming = ref(false)

async function onExtract() {
  if (!withChapters.value.length) {
    message.warning('没有可提取的章节（请先导入或手写章节）')
    return
  }
  extracting.value = true
  try {
    const res = await extractSeriesEntities(
      props.seriesId,
      withChapters.value.map((e) => e.id),
    )
    extractJobId.value = res.job_id
    message.info('已开始逐章提取实体')
  } catch (e) {
    message.error(e instanceof Error ? e.message : '启动提取失败')
  } finally {
    extracting.value = false
  }
}

async function onExtractDone() {
  await queryClient.invalidateQueries({ queryKey: ['series-entities'] })
}

async function onConfirm() {
  if (pendingMerges.value.length) {
    message.warning('还有待确认的合并候选，请先处理完')
    return
  }
  confirming.value = true
  try {
    const res = await confirmSeriesEntities(props.seriesId)
    message.success(`已确认 ${res.confirmed} 个实体${res.book_summary ? '，已生成全书梗概' : ''}`)
    await queryClient.invalidateQueries({ queryKey: ['series-entities'] })
  } catch (e) {
    message.error(e instanceof Error ? e.message : '确认失败')
  } finally {
    confirming.value = false
  }
}

/* ---------------- 合并决策 ---------------- */
const decidingId = ref<string | null>(null)

async function decideMerge(
  mergeId: string,
  pair: [string, string],
  decision: 'merge' | 'different',
) {
  decidingId.value = mergeId
  try {
    await decideEntityMerges(props.seriesId, [{ pair, decision }])
    message.success(decision === 'merge' ? '已合并为一个实体' : '已标记为不是同一个')
    await queryClient.invalidateQueries({ queryKey: ['series-entities'] })
  } catch (e) {
    message.error(e instanceof Error ? e.message : '处理失败')
  } finally {
    decidingId.value = null
  }
}

async function onUndoExact(mergeId: string) {
  try {
    await undoEntityMerge(props.seriesId, mergeId)
    message.success('已撤销合并')
    await queryClient.invalidateQueries({ queryKey: ['series-entities'] })
  } catch (e) {
    message.error(e instanceof Error ? e.message : '撤销失败')
  }
}

/* ---------------- 编辑实体 ---------------- */
const editingId = ref<string | null>(null)
const editName = ref('')
const editAppearance = ref('')
const editAliases = ref('')
const savingEdit = ref(false)

function startEdit(entity: SeriesEntityItem) {
  editingId.value = entity.id
  editName.value = entity.canonical_name
  editAppearance.value = entity.appearance ?? ''
  editAliases.value = (entity.aliases ?? []).join('、')
}
function cancelEdit() {
  editingId.value = null
}
async function saveEdit(entity: SeriesEntityItem) {
  savingEdit.value = true
  try {
    const res = await updateSeriesEntity(props.seriesId, entity.id, {
      canonical_name: editName.value.trim() || undefined,
      appearance: editAppearance.value,
      aliases: editAliases.value
        .split(/[、,，]/)
        .map((s) => s.trim())
        .filter(Boolean),
    })
    if (res.stale_affected.length) {
      message.warning(`已保存；相关 ${res.stale_affected.length} 集被标记过期`)
    } else {
      message.success('实体已更新')
    }
    editingId.value = null
    await queryClient.invalidateQueries({ queryKey: ['series-entities'] })
  } catch (e) {
    message.error(e instanceof Error ? e.message : '保存失败')
  } finally {
    savingEdit.value = false
  }
}

/* ---------------- 系列目标值 ---------------- */
const targetSeconds = ref(120)
const targetShotsMin = ref(20)
const targetShotsMax = ref(30)
const targetConcurrency = ref<number | null>(null)
const savingTargets = ref(false)

watch(
  seriesQuery.data,
  (s) => {
    if (!s) return
    targetSeconds.value = s.target_episode_seconds ?? 120
    targetShotsMin.value = s.target_shots_min ?? 20
    targetShotsMax.value = s.target_shots_max ?? 30
    targetConcurrency.value = s.gen_concurrency ?? null
  },
  { immediate: true },
)

async function saveTargets() {
  if (targetShotsMin.value > targetShotsMax.value) {
    message.warning('最少镜头数不能大于最多镜头数')
    return
  }
  savingTargets.value = true
  try {
    const payload: SeriesTargetsPayload = {
      target_episode_seconds: targetSeconds.value,
      target_shots_min: targetShotsMin.value,
      target_shots_max: targetShotsMax.value,
    }
    if (targetConcurrency.value != null) payload.gen_concurrency = targetConcurrency.value
    await updateSeriesTargets(props.seriesId, payload)
    message.success('系列目标值已保存')
    await queryClient.invalidateQueries({ queryKey: ['series-targets'] })
  } catch (e) {
    message.error(e instanceof Error ? e.message : '保存失败')
  } finally {
    savingTargets.value = false
  }
}

function typeLabel(type: string) {
  return type === 'character' ? '角色' : type === 'scene' ? '场景' : '道具'
}
function statusLabel(status: string) {
  if (status === 'confirmed') return '已确认'
  if (status === 'draft') return '待确认'
  if (status === 'merged') return '已合并'
  return '已归档'
}
</script>

<template>
  <SeriesShell :series-id="seriesId" active="entities" :show-stats="false">
    <div class="flow-layout">
      <SeriesProgressRail :series-id="seriesId" active="entities" :steps="railSteps" :locks="railLocks" />
      <main class="flow-main">
        <header class="page-head">
          <div>
            <h2 class="section-title">03 实体表</h2>
            <p class="lead">逐章提取角色 / 场景 / 道具 / 造型与摘要；标准名或别名相同自动合并，名字相近的候选交你确认，不会自动合并。</p>
          </div>
          <div class="head-actions">
            <n-button :loading="extracting" secondary @click="onExtract">
              逐章提取实体（{{ withChapters.length }} 章）
            </n-button>
            <n-button
              type="primary"
              :loading="confirming"
              :disabled="!entities.length || pendingMerges.length > 0"
              :title="pendingMerges.length ? '还有待确认的合并候选' : undefined"
              @click="onConfirm"
            >
              确认实体表
            </n-button>
          </div>
        </header>

        <BatchJobPanel
          v-if="extractJobId"
          :series-id="seriesId"
          :job-id="extractJobId"
          @done="onExtractDone"
          @retried="(j) => (extractJobId = j.id)"
          @close="extractJobId = null"
        />

        <div class="summary-row">
          <span>实体总数 <strong>{{ entities.length }}</strong></span>
          <span>已确认 <strong>{{ confirmedCount }}</strong></span>
          <span>待确认 <strong>{{ draftCount }}</strong></span>
          <span>
            书梗概：
            <span class="muted">{{ seriesQuery.data.value?.description ? '已生成/见实体确认结果' : '确认实体表后生成' }}</span>
          </span>
        </div>

        <EmptyState
          v-if="!entities.length"
          title="还没有实体"
          description="点击「逐章提取实体」，每次只把一章交给 LLM，提取标准名、别名、外形与本章摘要。"
          compact
        />

        <section v-if="pendingMerges.length" class="panel-card merge-card" aria-label="待确认合并组">
          <h3 class="block-title">待确认合并（{{ pendingMerges.length }} 组）</h3>
          <ul class="merge-list">
            <li v-for="m in pendingMerges" :key="m.id" class="merge-item">
              <div class="merge-compare">
                <div class="merge-side">
                  <span class="side-name">{{ m.entity_a.canonical_name }}</span>
                  <span class="muted">{{ typeLabel(m.entity_a.asset_type) }} · 章节 {{ m.entity_a.source_chapters.join('、') || '—' }}</span>
                  <span class="side-desc">{{ m.entity_a.appearance || '（暂无外形描述）' }}</span>
                  <span v-if="m.entity_a.aliases.length" class="muted">别名：{{ m.entity_a.aliases.join('、') }}</span>
                </div>
                <div class="merge-vs" aria-hidden="true">VS</div>
                <div class="merge-side">
                  <span class="side-name">{{ m.entity_b.canonical_name }}</span>
                  <span class="muted">{{ typeLabel(m.entity_b.asset_type) }} · 章节 {{ m.entity_b.source_chapters.join('、') || '—' }}</span>
                  <span class="side-desc">{{ m.entity_b.appearance || '（暂无外形描述）' }}</span>
                  <span v-if="m.entity_b.aliases.length" class="muted">别名：{{ m.entity_b.aliases.join('、') }}</span>
                </div>
              </div>
              <div class="merge-meta">
                <StatusTag
                  :status="m.verdict === 'same' ? 'pending' : 'locked'"
                  :label="m.verdict === 'same' ? 'LLM 判断：可能同一' : 'LLM 判断：不确定'"
                />
                <span class="muted">{{ m.reason }}</span>
              </div>
              <div class="merge-actions">
                <n-button
                  size="small"
                  type="primary"
                  :loading="decidingId === m.id"
                  @click="decideMerge(m.id, [m.entity_a.id, m.entity_b.id], 'merge')"
                >
                  合并
                </n-button>
                <n-button
                  size="small"
                  secondary
                  :disabled="decidingId === m.id"
                  @click="decideMerge(m.id, [m.entity_a.id, m.entity_b.id], 'different')"
                >
                  不是同一个
                </n-button>
              </div>
            </li>
          </ul>
        </section>

        <section v-if="exactMerges.length" class="panel-card exact-card">
          <h3 class="block-title">代码自动合并记录（{{ exactMerges.length }}）</h3>
          <ul class="exact-list">
            <li v-for="m in exactMerges" :key="m.id" class="exact-row">
              <span class="muted">{{ m.reason || '标准名/别名完全相等' }}</span>
              <n-button size="small" quaternary @click="onUndoExact(m.id)">撤销合并</n-button>
            </li>
          </ul>
        </section>

        <section v-for="g in groups" :key="g.type" class="panel-card entity-group">
          <h3 class="block-title">{{ g.label }}（{{ g.items.length }}）</h3>
          <p v-if="!g.items.length" class="muted">暂无{{ g.label }}</p>
          <ul v-else class="entity-list">
            <li v-for="e in g.items" :key="e.id" class="entity-item">
              <div class="entity-head">
                <strong class="entity-name">{{ e.canonical_name }}</strong>
                <StatusTag
                  :status="e.entity_status === 'confirmed' ? 'succeeded' : 'pending'"
                  :label="statusLabel(e.entity_status)"
                />
                <span class="muted">出现章节：{{ e.source_chapters.length ? e.source_chapters.map((n) => `第${n}集`).join('、') : '—' }}</span>
                <n-button
                  v-if="editingId !== e.id"
                  size="small"
                  quaternary
                  @click="startEdit(e)"
                >
                  编辑
                </n-button>
              </div>

              <template v-if="editingId === e.id">
                <div class="edit-grid">
                  <label class="field-label" for="entity-name">标准名</label>
                  <n-input id="entity-name" v-model:value="editName" size="small" />
                  <label class="field-label" for="entity-aliases">别名（顿号/逗号分隔）</label>
                  <n-input id="entity-aliases" v-model:value="editAliases" size="small" />
                  <label class="field-label" for="entity-appearance">外形描述</label>
                  <n-input
                    id="entity-appearance"
                    v-model:value="editAppearance"
                    type="textarea"
                    :autosize="{ minRows: 2, maxRows: 6 }"
                  />
                </div>
                <p class="muted">只有标准名或外形描述变化才会让引用该实体的集过期。</p>
                <div class="entity-actions">
                  <n-button size="small" :disabled="savingEdit" @click="cancelEdit">取消</n-button>
                  <n-button size="small" type="primary" :loading="savingEdit" @click="saveEdit(e)">
                    保存
                  </n-button>
                </div>
              </template>
              <template v-else>
                <p class="entity-row">
                  <span class="field-label">别名：</span>
                  {{ e.aliases.length ? e.aliases.join('、') : '—' }}
                </p>
                <p class="entity-row">
                  <span class="field-label">外形：</span>
                  {{ e.appearance || '—' }}
                </p>
                <p v-if="e.variants.length" class="entity-row">
                  <span class="field-label">造型变体：</span>
                  <span v-for="v in e.variants" :key="v.id" class="variant-chip">{{ v.name }}</span>
                </p>
              </template>
            </li>
          </ul>
        </section>

        <section class="panel-card targets-card">
          <h3 class="block-title">系列目标值</h3>
          <p class="muted">用于预估时长/镜头数检查与生成提示词；默认每集约 120 秒、20–30 个镜头。</p>
          <div class="targets-grid">
            <label class="field-label" for="target-seconds">每集目标时长（秒）</label>
            <n-input-number id="target-seconds" v-model:value="targetSeconds" :min="15" :max="1200" />
            <label class="field-label" for="target-min">最少镜头数</label>
            <n-input-number id="target-min" v-model:value="targetShotsMin" :min="1" :max="500" />
            <label class="field-label" for="target-max">最多镜头数</label>
            <n-input-number id="target-max" v-model:value="targetShotsMax" :min="1" :max="500" />
            <label class="field-label" for="target-conc">文本任务并发（留空用全局）</label>
            <n-input-number id="target-conc" v-model:value="targetConcurrency" :min="1" :max="10" clearable />
          </div>
          <div class="entity-actions">
            <n-button size="small" type="primary" :loading="savingTargets" @click="saveTargets">
              保存目标值
            </n-button>
          </div>
        </section>
      </main>
    </div>
  </SeriesShell>
</template>

<style scoped>
.flow-layout {
  display: grid;
  grid-template-columns: 216px minmax(0, 1fr);
  gap: var(--sp-5);
  align-items: start;
}
.flow-main {
  min-width: 0;
}
.page-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  flex-wrap: wrap;
  gap: var(--sp-3);
  margin-bottom: var(--sp-2);
}
.lead {
  margin: 0;
  max-width: 80ch;
  color: var(--text-secondary);
  font-size: 13px;
}
.head-actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-2);
}
.summary-row {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-5);
  margin: var(--sp-3) 0;
  font-size: 12px;
  color: var(--text-secondary);
}
.summary-row strong {
  font-family: var(--font-mono);
  color: var(--text-primary);
}
.muted {
  font-size: 12px;
  color: var(--text-tertiary);
}
.block-title {
  margin: 0 0 var(--sp-2);
  font-family: var(--font-display);
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
}
.merge-card,
.exact-card,
.entity-group,
.targets-card {
  margin-bottom: var(--sp-4);
}
.merge-list,
.entity-list,
.exact-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.merge-item {
  padding: var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  background: var(--bg-sunken);
}
.merge-compare {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);
  gap: var(--sp-3);
  align-items: stretch;
}
.merge-side {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}
.side-name {
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
}
.side-desc {
  font-size: 12px;
  color: var(--text-secondary);
}
.merge-vs {
  align-self: center;
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-tertiary);
}
.merge-meta,
.merge-actions,
.entity-head,
.entity-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2);
  margin-top: var(--sp-2);
}
.entity-item {
  padding: var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  background: var(--bg-sunken);
}
.entity-head {
  margin-top: 0;
}
.entity-name {
  font-size: 14px;
  color: var(--text-primary);
}
.entity-row {
  margin: var(--sp-1) 0 0;
  font-size: 12px;
  color: var(--text-secondary);
  overflow-wrap: anywhere;
}
.field-label {
  font-size: 12px;
  color: var(--text-tertiary);
}
.variant-chip {
  display: inline-block;
  margin-right: var(--sp-1);
  padding: 1px 8px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-pill);
  font-size: 11px;
  color: var(--text-secondary);
}
.edit-grid,
.targets-grid {
  display: grid;
  grid-template-columns: 180px minmax(0, 1fr);
  gap: var(--sp-2) var(--sp-3);
  align-items: center;
  margin-top: var(--sp-2);
}
.exact-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--sp-2);
  padding: 6px 8px;
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
}
@media (max-width: 1100px) {
  .flow-layout {
    grid-template-columns: minmax(0, 1fr);
  }
}
@media (max-width: 768px) {
  .merge-compare {
    grid-template-columns: minmax(0, 1fr);
  }
  .merge-vs {
    justify-self: start;
  }
  .edit-grid,
  .targets-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
@media (max-width: 480px) {
  .head-actions {
    width: 100%;
  }
  .head-actions .n-button {
    flex: 1 1 auto;
    min-height: 28px;
  }
}
</style>
