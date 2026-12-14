<script setup lang="ts">
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useQuery } from '@tanstack/vue-query'
import { NButton, NSpin } from 'naive-ui'
import { getSeriesKnowledge } from '@/api/seriesV3'
import { relativeTime } from '@/utils/time'

/**
 * 系列资料页：已确认的世界观分组 + 主要人物档案 + 版本历史。
 * 数据全部来自逐集剧本分析后的用户确认结果，不要求用户从空白表单手填。
 */
const route = useRoute()
const router = useRouter()
const seriesId = computed(() => String(route.params.id ?? ''))

const query = useQuery({
  queryKey: ['series-knowledge', seriesId],
  queryFn: () => getSeriesKnowledge(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
})

const data = computed(() => query.data.value)

const DIMENSION_META: Array<{ key: string; label: string; hint: string }> = [
  { key: 'era', label: '故事时代', hint: '古代 / 现代 / 未来 / 架空，以及具体年代与时间线' },
  { key: 'geography', label: '地理环境', hint: '国家、城市、区域与特殊地点' },
  { key: 'world_rules', label: '世界规则', hint: '魔法、异能、科技、感染等客观运行规则' },
  { key: 'social_system', label: '社会体系', hint: '组织、势力、阵营、阶级与制度' },
  { key: 'power_system', label: '力量体系', hint: '等级、来源、边界、代价与升级规则' },
  { key: 'tone', label: '故事基调', hint: '题材、情绪基调与叙事风格' },
]

interface WorldbuildingEntry {
  value: string
  certainty?: string
  confidence_level?: string
  evidence_refs?: Array<{ quote: string; located: boolean }>
}

function dimensionEntries(key: string): Array<{ label: string; entry: WorldbuildingEntry }> {
  const bucket = (data.value?.worldbuilding ?? {})[key]
  if (!bucket || typeof bucket !== 'object') return []
  return Object.entries(bucket as Record<string, unknown>)
    .map(([label, raw]) => {
      if (raw && typeof raw === 'object' && 'value' in (raw as Record<string, unknown>)) {
        return { label, entry: raw as WorldbuildingEntry }
      }
      return { label, entry: { value: String(raw) } as WorldbuildingEntry }
    })
    .filter((x) => x.entry.value)
}

const CERTAINTY_LABEL: Record<string, string> = {
  explicit: '剧本明确',
  inferred: 'AI 推断',
  unknown: '尚未知晓',
}

interface CharacterProfile {
  character_id?: string
  canonical_name?: string
  aliases?: string[]
  identity?: string | null
  role?: string
  appearance_baseline?: string | null
  costume_variants?: string[]
  personality?: string[]
  goals_and_motivation?: string[]
  affiliations?: string[]
  abilities_and_limits?: string[]
  relationships?: Array<{ target: string; relation?: string | null; description?: string | null }>
  certainty?: string
  evidence_refs?: Array<{ quote: string; located: boolean }>
}

const characters = computed<CharacterProfile[]>(
  () => (data.value?.character_profiles ?? []) as CharacterProfile[],
)

const hasWorldbuilding = computed(() =>
  DIMENSION_META.some((d) => dimensionEntries(d.key).length > 0),
)

const ROLE_LABEL: Record<string, string> = {
  protagonist: '主角',
  supporting: '重要配角',
  antagonist: '反派',
  organization_member: '组织成员',
  minor: '次要人物',
  unnamed: '未命名人物',
}
</script>

<template>
  <div class="knowledge-page">
    <n-spin :show="query.isFetching.value">
      <header class="page-head">
        <n-button
          text
          size="tiny"
          class="back-link"
          @click="router.push({ name: 'series-detail', params: { id: seriesId } })"
        >
          ← 返回系列
        </n-button>
        <h1>世界观与人物</h1>
        <p class="sub">
          这些资料由你逐集提交的剧本自动归纳，经你确认后成为正式设定。
          版本 v{{ data?.bible_version ?? 0 }} · 共 {{ characters.length }} 位主要人物
          <span v-if="data?.summary.pending_proposals" class="pending">
            · {{ data.summary.pending_proposals }} 条更新待审核
          </span>
        </p>
      </header>

      <!-- 世界观 -->
      <section class="block">
        <h2 class="block-title">世界观</h2>
        <p v-if="!hasWorldbuilding" class="empty-note">
          尚未从剧本中确认任何世界观条目。提交剧本并分析后，系统会在这里给出候选，由你确认。
        </p>
        <div v-else class="dimension-grid">
          <div v-for="dim in DIMENSION_META" :key="dim.key" class="dimension">
            <div class="dimension-head">
              <span class="dimension-label">{{ dim.label }}</span>
              <span class="dimension-count">{{ dimensionEntries(dim.key).length }}</span>
            </div>
            <p v-if="dimensionEntries(dim.key).length === 0" class="dimension-empty">
              {{ dim.hint }}
            </p>
            <div
              v-for="item in dimensionEntries(dim.key)"
              :key="item.label"
              class="wb-item"
            >
              <div class="wb-head">
                <span class="wb-label">{{ item.label }}</span>
                <span
                  v-if="item.entry.certainty"
                  class="certainty"
                  :class="item.entry.certainty"
                >
                  {{ CERTAINTY_LABEL[item.entry.certainty] ?? item.entry.certainty }}
                </span>
              </div>
              <p class="wb-value">{{ item.entry.value }}</p>
              <blockquote
                v-for="(ev, i) in item.entry.evidence_refs ?? []"
                :key="i"
                class="evidence"
                :class="{ unlocated: !ev.located }"
              >
                “{{ ev.quote }}”
              </blockquote>
            </div>
          </div>
        </div>
      </section>

      <!-- 人物档案 -->
      <section class="block">
        <h2 class="block-title">主要人物档案</h2>
        <p v-if="characters.length === 0" class="empty-note">
          尚未确认任何人物档案。
        </p>
        <div v-else class="char-grid">
          <article v-for="c in characters" :key="c.character_id ?? c.canonical_name" class="char-card">
            <div class="char-head">
              <b class="char-name">{{ c.canonical_name }}</b>
              <span v-if="c.role" class="role">{{ ROLE_LABEL[c.role] ?? c.role }}</span>
              <span v-if="c.certainty" class="certainty" :class="c.certainty">
                {{ CERTAINTY_LABEL[c.certainty] ?? c.certainty }}
              </span>
            </div>
            <dl class="char-fields">
              <template v-if="c.aliases?.length">
                <dt>别名</dt><dd>{{ c.aliases.join('、') }}</dd>
              </template>
              <template v-if="c.identity">
                <dt>身份</dt><dd>{{ c.identity }}</dd>
              </template>
              <template v-if="c.appearance_baseline">
                <dt>稳定外观</dt><dd>{{ c.appearance_baseline }}</dd>
              </template>
              <template v-if="c.personality?.length">
                <dt>性格</dt><dd>{{ c.personality.join('、') }}</dd>
              </template>
              <template v-if="c.goals_and_motivation?.length">
                <dt>目标 / 动机</dt><dd>{{ c.goals_and_motivation.join('、') }}</dd>
              </template>
              <template v-if="c.affiliations?.length">
                <dt>所属</dt><dd>{{ c.affiliations.join('、') }}</dd>
              </template>
              <template v-if="c.abilities_and_limits?.length">
                <dt>能力与限制</dt><dd>{{ c.abilities_and_limits.join('、') }}</dd>
              </template>
              <template v-if="c.costume_variants?.length">
                <dt>造型变化</dt><dd>{{ c.costume_variants.join('、') }}</dd>
              </template>
              <template v-if="c.relationships?.length">
                <dt>关系</dt>
                <dd>
                  <span v-for="(r, i) in c.relationships" :key="i" class="relation">
                    {{ r.target }}<template v-if="r.relation">（{{ r.relation }}）</template>
                  </span>
                </dd>
              </template>
            </dl>
            <div v-if="c.evidence_refs?.length" class="evidence-list">
              <blockquote
                v-for="(ev, i) in c.evidence_refs.slice(0, 3)"
                :key="i"
                class="evidence"
                :class="{ unlocated: !ev.located }"
              >
                “{{ ev.quote }}”
              </blockquote>
            </div>
          </article>
        </div>
      </section>

      <!-- 待审核提案 -->
      <section v-if="data?.pending_proposals.length" class="block">
        <h2 class="block-title">待审核更新</h2>
        <div class="pending-list">
          <div v-for="p in data.pending_proposals" :key="p.proposal_id" class="pending-row">
            <div>
              <p class="pending-summary">{{ p.summary || '（无摘要）' }}</p>
              <p class="pending-meta">
                世界观 {{ p.counts?.worldbuilding ?? 0 }} 项 · 人物 {{ p.counts?.characters ?? 0 }} 项
                · {{ relativeTime(p.created_at) }}
                <span v-if="p.is_provisional" class="provisional">临时（前序集未确认）</span>
              </p>
            </div>
            <n-button
              size="small"
              type="primary"
              @click="router.push({ name: 'series-episode', params: { id: seriesId, episodeId: p.episode_id }, query: { tab: 'analysis' } })"
            >
              去审核
            </n-button>
          </div>
        </div>
      </section>

      <!-- 版本历史 -->
      <section class="block">
        <h2 class="block-title">版本历史</h2>
        <ul class="version-list">
          <li v-for="v in data?.versions ?? []" :key="v.id" class="version-row">
            <span class="version-no" :class="{ active: v.is_active }">v{{ v.version }}</span>
            <span class="version-summary">{{ v.change_summary || '（无变更说明）' }}</span>
            <span class="version-time">{{ relativeTime(v.created_at) }}</span>
            <span v-if="v.is_active" class="version-current">当前</span>
          </li>
        </ul>
      </section>
    </n-spin>
  </div>
</template>

<style scoped>
.knowledge-page {
  max-width: var(--page-max);
  margin: 0 auto;
  padding: var(--sp-6) var(--sp-8) var(--sp-16);
}
.back-link {
  margin-bottom: var(--sp-2);
  color: var(--text-tertiary);
}
.back-link:hover {
  color: var(--brand-hover);
}
.page-head h1 {
  margin: 0;
  font-family: var(--font-display);
  font-size: 26px;
  font-weight: 600;
  color: var(--text-primary);
}
.sub {
  margin: var(--sp-2) 0 var(--sp-5);
  font-size: 13px;
  line-height: 1.65;
  color: var(--text-secondary);
}
.pending {
  color: var(--state-warning);
}
.block {
  margin-bottom: var(--sp-6);
  padding-top: var(--sp-3);
  border-top: 1px solid var(--border-subtle);
}
.block-title {
  margin: 0 0 var(--sp-3);
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
}
.empty-note {
  margin: 0;
  font-size: 12px;
  line-height: 1.7;
  color: var(--text-tertiary);
}
.dimension-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(300px, 1fr));
  gap: var(--sp-4);
}
.dimension {
  min-width: 0;
}
.dimension-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-2);
  padding-bottom: var(--sp-1);
  border-bottom: 1px solid var(--border-subtle);
}
.dimension-label {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.dimension-count {
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-tertiary);
}
.dimension-empty {
  margin: var(--sp-2) 0 0;
  font-size: 11px;
  line-height: 1.6;
  color: var(--text-disabled);
}
.wb-item {
  margin-top: var(--sp-2);
}
.wb-head {
  display: flex;
  align-items: baseline;
  gap: var(--sp-2);
}
.wb-label {
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-tertiary);
}
.wb-value {
  margin: 2px 0 0;
  font-size: 13px;
  line-height: 1.7;
  color: var(--text-secondary);
}
.certainty {
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 11px;
  color: var(--text-secondary);
  background: var(--neutral-soft);
}
.certainty.explicit {
  color: var(--state-success);
  background: var(--success-soft);
}
.certainty.inferred {
  color: var(--state-warning);
  background: var(--warning-soft);
}
.evidence {
  margin: var(--sp-1) 0 0;
  padding-left: var(--sp-3);
  border-left: 2px solid var(--border-strong);
  font-size: 11px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
.evidence.unlocated {
  border-left-color: var(--state-warning);
}
.char-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(320px, 1fr));
  gap: var(--sp-4);
}
.char-card {
  padding: var(--sp-4);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
}
.char-head {
  display: flex;
  align-items: baseline;
  gap: var(--sp-2);
  flex-wrap: wrap;
  margin-bottom: var(--sp-2);
}
.char-name {
  font-size: 15px;
  color: var(--text-primary);
}
.role {
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-tertiary);
}
.char-fields {
  display: grid;
  grid-template-columns: 76px 1fr;
  gap: 3px var(--sp-3);
  margin: 0;
  font-size: 12px;
}
.char-fields dt {
  color: var(--text-tertiary);
}
.char-fields dd {
  margin: 0;
  color: var(--text-secondary);
  line-height: 1.6;
}
.relation + .relation::before {
  content: '、';
  color: var(--text-tertiary);
}
.evidence-list {
  margin-top: var(--sp-2);
}
.pending-list {
  border-top: 1px solid var(--border-subtle);
}
.pending-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-4);
  padding: var(--sp-3) 0;
  border-bottom: 1px solid var(--border-subtle);
}
.pending-summary {
  margin: 0;
  font-size: 13px;
  color: var(--text-primary);
}
.pending-meta {
  margin: 2px 0 0;
  font-size: 11px;
  color: var(--text-tertiary);
}
.provisional {
  margin-left: var(--sp-2);
  color: var(--state-warning);
}
.version-list {
  list-style: none;
  margin: 0;
  padding: 0;
  border-top: 1px solid var(--border-subtle);
}
.version-row {
  display: flex;
  align-items: baseline;
  gap: var(--sp-3);
  padding: var(--sp-2) 0;
  border-bottom: 1px solid var(--border-subtle);
  font-size: 12px;
}
.version-no {
  flex: 0 0 40px;
  font-family: var(--font-mono);
  color: var(--text-tertiary);
}
.version-no.active {
  color: var(--brand-hover);
}
.version-summary {
  flex: 1 1 auto;
  min-width: 0;
  color: var(--text-secondary);
}
.version-time {
  color: var(--text-tertiary);
}
.version-current {
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 11px;
  color: var(--state-success);
  background: var(--success-soft);
}

@media (max-width: 768px) {
  .knowledge-page {
    padding: var(--sp-4) var(--sp-4) var(--sp-12);
  }
  .char-fields {
    grid-template-columns: 1fr;
  }
  .pending-row {
    flex-direction: column;
    align-items: flex-start;
  }
}
</style>
