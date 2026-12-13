<script setup lang="ts">
import { computed } from 'vue'
import {
  NButton,
  NCollapse,
  NCollapseItem,
  NInput,
  NInputNumber,
  NSelect,
  NSwitch,
  NTag,
} from 'naive-ui'
import CharacterCardEditor from '@/components/series/CharacterCardEditor.vue'
import StyleConfigForm from '@/components/StyleConfigForm.vue'
import type { BibleCharacter, BibleField, BibleV2, EpisodeSpec } from '@/types/series'
import type { StyleConfig, StyleOptions } from '@/types/project'

const props = defineProps<{
  bible: BibleV2
  editable?: boolean
  styleConfig?: StyleConfig | null
  styleOptions?: StyleOptions | null
  episodeSpec?: EpisodeSpec | null
  aspectRatio?: string
  saving?: boolean
}>()

const emit = defineEmits<{
  'update:bible': [bible: BibleV2]
  'update:characters': [characters: BibleCharacter[]]
  'update:styleConfig': [config: StyleConfig]
  'update:episodeSpec': [spec: EpisodeSpec]
  'update:aspectRatio': [value: string]
}>()

const ASPECT_OPTIONS = ['9:16', '16:9', '1:1']

const TEXT_FIELDS: Array<{ key: keyof BibleV2; label: string; placeholder: string; rows: number }> = [
  { key: 'logline', label: '一句话梗概', placeholder: '比如：落魄调香师靠气味追查姐姐失踪真相', rows: 2 },
  { key: 'core_conflict', label: '核心冲突', placeholder: '主角想要什么、被什么挡住', rows: 2 },
  { key: 'arc_direction', label: '主线走向（可选）', placeholder: '整季大致往哪里走', rows: 2 },
  { key: 'synopsis', label: '梗概（可选）', placeholder: '更完整的故事概述', rows: 3 },
]

const characters = computed(() => props.bible.characters ?? [])

const visualStyleOptions = computed(() =>
  (props.styleOptions?.visual_styles ?? []).map((s) => ({ label: s.label, value: s.value })),
)

function patchField(key: keyof BibleV2, value: string) {
  const next = { ...props.bible, [key]: { ...(props.bible[key] as BibleField), value } }
  emit('update:bible', next as BibleV2)
}

function patchNotes(value: string) {
  emit('update:bible', { ...props.bible, notes: value })
}

/** 采纳 AI 建议：值不变，来源转成用户并锁定，AI 之后再也不能改 */
function adoptField(key: keyof BibleV2) {
  const field = props.bible[key] as BibleField
  if (!field?.value) return
  emit('update:bible', {
    ...props.bible,
    [key]: { ...field, origin: 'user', locked: true },
  } as BibleV2)
}

function patchStyle(part: Partial<StyleConfig>) {
  if (!props.styleConfig) return
  emit('update:styleConfig', { ...props.styleConfig, ...part })
}

function patchSpec(part: Partial<EpisodeSpec>) {
  if (!props.episodeSpec) return
  emit('update:episodeSpec', { ...props.episodeSpec, ...part })
}

function sourceLabel(field: BibleField | undefined): string {
  if (!field) return '缺失'
  if (field.origin === 'user') return '你写的'
  if (field.origin === 'ai') return 'AI 建议'
  return '缺失'
}

function sourceType(field: BibleField | undefined): 'default' | 'warning' | 'error' {
  if (!field) return 'error'
  if (field.origin === 'user') return 'default'
  if (field.origin === 'ai') return 'warning'
  return 'error'
}

function valueOf(key: keyof BibleV2): string {
  const field = props.bible[key] as BibleField
  return field?.value ?? ''
}
</script>

<template>
  <div class="bible-card">
    <!-- 故事核心 -->
    <section class="block">
      <div class="block-head">
        <h3>故事核心</h3>
        <span class="block-hint">带锁的字段 AI 不会覆盖</span>
      </div>
      <div v-for="field in TEXT_FIELDS" :key="String(field.key)" class="field">
        <div class="field-head">
          <span class="field-label">{{ field.label }}</span>
          <n-tag size="tiny" :type="sourceType(bible[field.key] as BibleField)">
            {{ sourceLabel(bible[field.key] as BibleField) }}
          </n-tag>
          <n-button
            v-if="editable && (bible[field.key] as BibleField)?.origin === 'ai'"
            text
            size="tiny"
            type="primary"
            @click="adoptField(field.key)"
          >采纳</n-button>
        </div>
        <n-input
          v-if="editable"
          :value="valueOf(field.key)"
          type="textarea"
          :autosize="{ minRows: 1, maxRows: field.rows + 2 }"
          :placeholder="field.placeholder"
          @update:value="(v: string) => patchField(field.key, v)"
        />
        <p v-else class="field-text" :class="{ empty: !valueOf(field.key) }">
          {{ valueOf(field.key) || '未填写' }}
        </p>
      </div>
    </section>

    <!-- 角色 -->
    <section class="block">
      <div class="block-head">
        <h3>角色</h3>
        <span class="block-hint">至少 1 个主角，需有姓名与身份</span>
      </div>
      <CharacterCardEditor
        :characters="characters"
        :editable="Boolean(editable)"
        @update:characters="(v) => emit('update:characters', v)"
      />
    </section>

    <!-- 世界与基调 -->
    <n-collapse class="block">
      <n-collapse-item title="世界与基调" name="world">
        <div class="field">
          <span class="field-label">世界观</span>
          <n-input
            v-if="editable"
            :value="valueOf('world')"
            type="textarea"
            :autosize="{ minRows: 2, maxRows: 5 }"
            placeholder="时代、地点、规则"
            @update:value="(v: string) => patchField('world', v)"
          />
          <p v-else class="field-text" :class="{ empty: !valueOf('world') }">{{ valueOf('world') || '未填写' }}</p>
        </div>
        <div class="field">
          <span class="field-label">整体基调</span>
          <n-input
            v-if="editable"
            :value="valueOf('tone')"
            placeholder="比如：冷峻悬疑，克制温情"
            @update:value="(v: string) => patchField('tone', v)"
          />
          <p v-else class="field-text" :class="{ empty: !valueOf('tone') }">{{ valueOf('tone') || '未填写' }}</p>
        </div>
        <div class="field">
          <span class="field-label">补充笔记</span>
          <n-input
            v-if="editable"
            :value="bible.notes ?? ''"
            type="textarea"
            :autosize="{ minRows: 2, maxRows: 5 }"
            placeholder="其他需要记住的设定"
            @update:value="patchNotes"
          />
          <p v-else class="field-text" :class="{ empty: !bible.notes }">{{ bible.notes || '无' }}</p>
        </div>
      </n-collapse-item>
    </n-collapse>

    <!-- 制作设置 -->
    <n-collapse v-if="editable && styleOptions && styleConfig" class="block">
      <n-collapse-item title="制作设置" name="production">
        <div class="field">
          <span class="field-label">画幅（第 1 集开始制作后锁定）</span>
          <div class="ratio-row">
            <button
              v-for="r in ASPECT_OPTIONS"
              :key="r"
              type="button"
              class="ratio-chip"
              :class="{ active: aspectRatio === r }"
              @click="emit('update:aspectRatio', r)"
            >{{ r }}</button>
          </div>
        </div>
        <div class="field">
          <span class="field-label">主视觉风格（必选）</span>
          <n-select
            :value="styleConfig.visual_style"
            :options="visualStyleOptions"
            placeholder="选择主视觉风格"
            @update:value="(v: string) => patchStyle({ visual_style: v })"
          />
        </div>
        <n-collapse class="more-style">
          <n-collapse-item title="更多风格设置" name="more">
            <StyleConfigForm
              :model-value="styleConfig"
              :options="styleOptions"
              @update:model-value="(v: StyleConfig) => emit('update:styleConfig', v)"
            />
          </n-collapse-item>
        </n-collapse>
        <div class="spec-grid" v-if="episodeSpec">
          <div class="field">
            <span class="field-label">每集最短（秒）</span>
            <n-input-number
              :value="episodeSpec.duration_sec_min"
              :min="15"
              :max="600"
              size="small"
              @update:value="(v: number | null) => patchSpec({ duration_sec_min: v ?? 60 })"
            />
          </div>
          <div class="field">
            <span class="field-label">每集最长（秒）</span>
            <n-input-number
              :value="episodeSpec.duration_sec_max"
              :min="30"
              :max="900"
              size="small"
              @update:value="(v: number | null) => patchSpec({ duration_sec_max: v ?? 120 })"
            />
          </div>
          <div class="field">
            <span class="field-label">规划集数（可空）</span>
            <n-input-number
              :value="episodeSpec.planned_episodes"
              :min="1"
              :max="999"
              size="small"
              clearable
              @update:value="(v: number | null) => patchSpec({ planned_episodes: v })"
            />
          </div>
          <div class="field switch-field">
            <span class="field-label">结尾留钩子</span>
            <n-switch
              :value="episodeSpec.cliffhanger"
              @update:value="(v: boolean) => patchSpec({ cliffhanger: v })"
            />
          </div>
        </div>
      </n-collapse-item>
    </n-collapse>
  </div>
</template>

<style scoped>
.bible-card {
  display: flex;
  flex-direction: column;
  gap: var(--sp-4);
}
.block {
  padding: var(--sp-3) var(--sp-4);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
}
.block-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-2);
  margin-bottom: var(--sp-2);
}
.block-head h3 {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
}
.block-hint {
  font-size: 11px;
  color: var(--text-tertiary);
}
.field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin-bottom: var(--sp-3);
}
.field:last-child {
  margin-bottom: 0;
}
.field-head {
  display: flex;
  align-items: center;
  gap: 6px;
}
.field-label {
  font-size: 12px;
  color: var(--text-secondary);
}
.field-text {
  margin: 0;
  font-size: 13px;
  line-height: 1.65;
  color: var(--text-primary);
  white-space: pre-wrap;
}
.field-text.empty {
  color: var(--text-tertiary);
}
.ratio-row {
  display: flex;
  gap: 6px;
}
.ratio-chip {
  padding: 4px 12px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  background: var(--bg-panel);
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--text-secondary);
  cursor: pointer;
  transition: border-color var(--transition-fast), color var(--transition-fast);
}
.ratio-chip:hover {
  border-color: var(--border-strong);
  color: var(--text-primary);
}
.ratio-chip.active {
  border-color: var(--brand-primary);
  color: var(--brand-hover);
}
.more-style {
  margin: var(--sp-2) 0;
}
.spec-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--sp-2) var(--sp-3);
}
.switch-field {
  flex-direction: row;
  align-items: center;
  justify-content: space-between;
}
@media (max-width: 768px) {
  .spec-grid {
    grid-template-columns: 1fr;
  }
}
</style>
