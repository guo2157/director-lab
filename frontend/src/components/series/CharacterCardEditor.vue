<script setup lang="ts">
import { computed } from 'vue'
import { NButton, NCollapse, NCollapseItem, NInput, NSelect, NTag } from 'naive-ui'
import type { BibleCharacter } from '@/types/series'

const props = defineProps<{
  characters: BibleCharacter[]
  editable: boolean
}>()

const emit = defineEmits<{
  'update:characters': [characters: BibleCharacter[]]
}>()

const ROLE_OPTIONS = [
  { label: '主角', value: 'protagonist' },
  { label: '对手', value: 'antagonist' },
  { label: '配角', value: 'supporting' },
]

const list = computed(() => props.characters ?? [])

function update(index: number, key: keyof BibleCharacter, value: string | null) {
  const next = list.value.map((item, i) => (i === index ? { ...item, [key]: value } : item))
  emit('update:characters', next)
}

function addCharacter() {
  const next = [
    ...list.value,
    {
      key: `c_${String(list.value.length + 1).padStart(2, '0')}`,
      name: '',
      identity: '',
      age: null,
      appearance: null,
      personality: null,
      relations: [],
      role: 'protagonist' as const,
      origin: 'user' as const,
      locked: true,
    },
  ]
  emit('update:characters', next)
}

function removeCharacter(index: number) {
  emit(
    'update:characters',
    list.value.filter((_, i) => i !== index),
  )
}

function originLabel(char: BibleCharacter): string {
  if (char.origin === 'user') return '你写的'
  if (char.origin === 'ai') return 'AI 建议'
  return '缺失'
}

function originType(char: BibleCharacter): 'default' | 'warning' | 'error' {
  if (char.origin === 'user') return 'default'
  if (char.origin === 'ai') return 'warning'
  return 'error'
}
</script>

<template>
  <div class="character-list">
    <div v-for="(char, index) in list" :key="char.key || index" class="character-item">
      <div class="character-head">
        <n-tag size="tiny" :type="originType(char)">{{ originLabel(char) }}</n-tag>
        <span class="character-index">{{ char.role === 'protagonist' ? '主角' : char.role === 'antagonist' ? '对手' : '配角' }}</span>
        <n-button v-if="editable" text size="tiny" type="error" @click="removeCharacter(index)">删除</n-button>
      </div>
      <div v-if="editable" class="character-fields">
        <n-input
          :value="char.name ?? ''"
          placeholder="姓名"
          size="small"
          @update:value="(v: string) => update(index, 'name', v)"
        />
        <n-input
          :value="char.identity ?? ''"
          placeholder="身份（如：落魄调香师）"
          size="small"
          @update:value="(v: string) => update(index, 'identity', v)"
        />
        <n-select
          :value="char.role ?? 'supporting'"
          :options="ROLE_OPTIONS"
          size="small"
          @update:value="(v: string) => update(index, 'role', v)"
        />
      </div>
      <div v-else class="character-fields readonly">
        <span class="character-name">{{ char.name || '未命名' }}</span>
        <span class="character-identity">{{ char.identity || '身份缺失' }}</span>
      </div>
      <n-collapse v-if="editable" class="character-extra">
        <n-collapse-item title="更多人物信息（可选）" name="extra">
          <div class="extra-grid">
            <n-input
              :value="char.age ?? ''"
              placeholder="年龄"
              size="small"
              @update:value="(v: string) => update(index, 'age', v)"
            />
            <n-input
              :value="char.appearance ?? ''"
              placeholder="外貌"
              size="small"
              @update:value="(v: string) => update(index, 'appearance', v)"
            />
            <n-input
              :value="char.personality ?? ''"
              placeholder="性格"
              size="small"
              @update:value="(v: string) => update(index, 'personality', v)"
            />
          </div>
        </n-collapse-item>
      </n-collapse>
    </div>
    <n-button v-if="editable" dashed size="small" block @click="addCharacter">+ 添加角色</n-button>
  </div>
</template>

<style scoped>
.character-list {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.character-item {
  padding: var(--sp-2) var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-left: 2px solid var(--border-strong);
  border-radius: var(--radius);
  background: var(--bg-panel);
}
.character-head {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  margin-bottom: 6px;
}
.character-index {
  font-size: 11px;
  color: var(--text-tertiary);
}
.character-fields {
  display: grid;
  grid-template-columns: 1fr 1.4fr 100px;
  gap: 6px;
}
.character-fields.readonly {
  display: flex;
  align-items: baseline;
  gap: var(--sp-3);
}
.character-name {
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
}
.character-identity {
  font-size: 12px;
  color: var(--text-secondary);
}
.character-extra {
  margin-top: 4px;
}
.extra-grid {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 6px;
}
@media (max-width: 768px) {
  .character-fields {
    grid-template-columns: 1fr;
  }
  .extra-grid {
    grid-template-columns: 1fr;
  }
}
</style>
