<script setup lang="ts">
/**
 * 音色库页（/voices）：系统默认音色库的浏览、试听与维护。
 *
 * 数据全部来自既有接口：
 * - GET   /api/voices/system              列表（gender / enabled 过滤）
 * - PATCH /api/voices/system/{voice_code} 描述 / 启用状态（speaker_id 不可改）
 * - POST  /api/voices/system/{voice_code}/preview 统一测试句试听（缓存复用）
 */
import { computed, onMounted, ref } from 'vue'
import {
  NButton,
  NEmpty,
  NInput,
  NModal,
  NRadioButton,
  NRadioGroup,
  NSpin,
  NSwitch,
  NTag,
  useMessage,
} from 'naive-ui'
import {
  getAudioAssetUrl,
  listSystemVoices,
  previewSystemVoice,
  updateSystemVoice,
} from '@/api/audio'
import { apiUrl } from '@/api/client'
import { getJob } from '@/api/jobs'
import type { SystemVoice } from '@/types/audio'

type GenderFilter = 'all' | 'male' | 'female'

const message = useMessage()
const voices = ref<SystemVoice[]>([])
const loading = ref(false)
const loadError = ref('')
const gender = ref<GenderFilter>('all')
const counts = ref({ male: 0, female: 0, total: 0 })

async function loadVoices(): Promise<void> {
  loading.value = true
  loadError.value = ''
  try {
    const res = await listSystemVoices(gender.value === 'all' ? {} : { gender: gender.value })
    voices.value = res.items ?? []
    counts.value = { male: res.male_count ?? 0, female: res.female_count ?? 0, total: res.total ?? 0 }
  } catch (e) {
    loadError.value = e instanceof Error ? e.message : '音色库加载失败'
  } finally {
    loading.value = false
  }
}

function onGenderChange(value: GenderFilter): void {
  if (gender.value === value) return
  gender.value = value
  void loadVoices()
}

/* ── 试听 ─────────────────────────────────────────── */
const playingKey = ref<string | null>(null)
const previewingCodes = ref<Set<string>>(new Set())
let currentAudio: HTMLAudioElement | null = null

function stopPreview(): void {
  currentAudio?.pause()
  currentAudio = null
  playingKey.value = null
}

function playPreview(key: string, url: string): void {
  currentAudio?.pause()
  const sourceUrl = url.startsWith('/api/') ? apiUrl(url.slice(4)) : url
  const audio = new Audio(sourceUrl)
  currentAudio = audio
  playingKey.value = key
  audio.onended = () => {
    if (currentAudio === audio) currentAudio = null
    playingKey.value = null
  }
  audio.play().catch(() => {
    if (currentAudio === audio) currentAudio = null
    playingKey.value = null
    message.error('音频播放失败')
  })
}

async function togglePreview(voice: SystemVoice): Promise<void> {
  const code = voice.voice_code
  if (playingKey.value === code && currentAudio) {
    stopPreview()
    return
  }
  previewingCodes.value.add(code)
  try {
    const r = await previewSystemVoice(code)
    if (r.cached && r.audio_url) {
      playPreview(code, r.asset_id ? getAudioAssetUrl(r.asset_id) : apiUrl(r.audio_url))
      return
    }
    if (r.job_id) {
      message.info('试听音频生成中，请稍候…')
      await pollPreviewJob(code, r.job_id, 0)
    }
  } catch (e) {
    message.error(`试听失败：${e instanceof Error ? e.message : '未知错误'}`)
  } finally {
    previewingCodes.value.delete(code)
  }
}

async function pollPreviewJob(code: string, jobId: string, attempt: number): Promise<void> {
  if (attempt > 60) {
    message.warning('试听任务耗时较长，请稍后再试')
    return
  }
  await new Promise((resolve) => setTimeout(resolve, 3000))
  try {
    const job = await getJob(jobId)
    if (job.status === 'succeeded') {
      const assets =
        (job.result as { assets?: Array<{ asset_id?: string; asset_type?: string }> } | null)?.assets ?? []
      const assetId = (assets.find((a) => a.asset_type === 'audio') ?? assets[0])?.asset_id
      if (assetId) {
        playPreview(code, getAudioAssetUrl(assetId))
        return
      }
      message.warning('试听任务完成但未找到音频资产')
      return
    }
    if (job.status === 'failed' || job.status === 'lost' || job.status === 'cancelled') {
      message.error(job.error_msg ? `试听音频生成失败：${job.error_msg}` : '试听音频生成失败，请稍后重试')
      return
    }
    await pollPreviewJob(code, jobId, attempt + 1)
  } catch {
    message.error('试听任务查询失败，请稍后重试')
  }
}

/* ── 启用 / 停用 ───────────────────────────────────── */
const savingCodes = ref<Set<string>>(new Set())

async function toggleEnabled(voice: SystemVoice, enabled: boolean): Promise<void> {
  const code = voice.voice_code
  savingCodes.value.add(code)
  try {
    const updated = await updateSystemVoice(code, { enabled })
    const idx = voices.value.findIndex((v) => v.voice_code === code)
    if (idx >= 0) voices.value[idx] = { ...voices.value[idx], ...updated, enabled }
    message.success(enabled ? `已启用「${voice.name}」` : `已停用「${voice.name}」`)
  } catch (e) {
    message.error(`保存失败：${e instanceof Error ? e.message : '未知错误'}`)
  } finally {
    savingCodes.value.delete(code)
  }
}

/* ── 编辑描述 ─────────────────────────────────────── */
const editVisible = ref(false)
const editTarget = ref<SystemVoice | null>(null)
const editDescription = ref('')
const editSaving = ref(false)

function openEdit(voice: SystemVoice): void {
  editTarget.value = voice
  editDescription.value = voice.description ?? ''
  editVisible.value = true
}

async function saveEdit(): Promise<void> {
  const target = editTarget.value
  if (!target) return
  editSaving.value = true
  try {
    const updated = await updateSystemVoice(target.voice_code, { description: editDescription.value.trim() })
    const idx = voices.value.findIndex((v) => v.voice_code === target.voice_code)
    if (idx >= 0) voices.value[idx] = { ...voices.value[idx], ...updated }
    message.success('已保存音色描述')
    editVisible.value = false
  } catch (e) {
    message.error(`保存失败：${e instanceof Error ? e.message : '未知错误'}`)
  } finally {
    editSaving.value = false
  }
}

const summary = computed(
  () => `共 ${counts.value.total} 个系统音色（男 ${counts.value.male} / 女 ${counts.value.female}）`,
)

onMounted(() => void loadVoices())
</script>

<template>
  <section class="voice-library">
    <header class="voice-head">
      <div>
        <h2 class="voice-title">音色库</h2>
        <p class="voice-sub">{{ summary }}。启停与描述会直接影响角色自动匹配与口播创作。</p>
      </div>
      <div class="voice-head-actions">
        <NRadioGroup :value="gender" size="small" aria-label="性别筛选" @update:value="onGenderChange">
          <NRadioButton value="all">全部</NRadioButton>
          <NRadioButton value="male">男</NRadioButton>
          <NRadioButton value="female">女</NRadioButton>
        </NRadioGroup>
        <NButton size="small" :loading="loading" @click="loadVoices">刷新</NButton>
      </div>
    </header>

    <div v-if="loadError" class="voice-state voice-state--error" role="alert">
      {{ loadError }}
      <NButton size="small" secondary @click="loadVoices">重试</NButton>
    </div>
    <NSpin v-else :show="loading">
      <NEmpty v-if="!loading && !voices.length" description="系统音色库为空或该筛选下没有音色" />
      <div v-else class="voice-grid">
        <article v-for="v in voices" :key="v.id" class="voice-card" :class="{ disabled: !v.enabled }">
          <div class="voice-card-head">
            <div class="voice-card-name">
              <strong>{{ v.name }}</strong>
              <NTag size="tiny" :bordered="false">{{ v.gender_presentation === 'male' ? '男' : '女' }}</NTag>
              <code class="voice-code">{{ v.voice_code }}</code>
            </div>
            <NSwitch
              :value="v.enabled"
              :loading="savingCodes.has(v.voice_code)"
              size="small"
              aria-label="启用音色"
              @update:value="(val: boolean) => toggleEnabled(v, val)"
            />
          </div>
          <p class="voice-desc">{{ v.description || '（暂无描述）' }}</p>
          <div class="voice-tags">
            <NTag v-for="tag in v.timbre ?? []" :key="`t-${tag}`" size="tiny" :bordered="false">{{ tag }}</NTag>
            <NTag v-for="tag in v.personality_tags ?? []" :key="`p-${tag}`" size="tiny" :bordered="false">
              {{ tag }}
            </NTag>
          </div>
          <div class="voice-actions">
            <NButton size="tiny" :loading="previewingCodes.has(v.voice_code)" @click="togglePreview(v)">
              {{ playingKey === v.voice_code ? '停止' : '试听' }}
            </NButton>
            <NButton size="tiny" secondary @click="openEdit(v)">编辑描述</NButton>
          </div>
        </article>
      </div>
    </NSpin>

    <NModal
      v-model:show="editVisible"
      preset="card"
      :title="editTarget ? `编辑描述 · ${editTarget.name}` : '编辑描述'"
      :style="{ width: '520px', maxWidth: '92vw' }"
      :mask-closable="!editSaving"
    >
      <div class="voice-edit-body">
        <NInput
          v-model:value="editDescription"
          type="textarea"
          :autosize="{ minRows: 4, maxRows: 10 }"
          maxlength="500"
          show-count
          placeholder="给该音色的声音特点一句描述（影响角色音色匹配的语义依据）"
        />
      </div>
      <template #footer>
        <div class="voice-edit-footer">
          <NButton size="small" :disabled="editSaving" @click="editVisible = false">取消</NButton>
          <NButton size="small" type="primary" :loading="editSaving" @click="saveEdit">保存</NButton>
        </div>
      </template>
    </NModal>
  </section>
</template>

<style scoped>
.voice-library {
  max-width: 1200px;
  margin: 0 auto;
  padding: var(--sp-4);
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
}

.voice-head {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  justify-content: space-between;
  gap: var(--sp-2);
}

.voice-title {
  margin: 0;
  font-size: 20px;
  color: var(--text-primary);
}

.voice-sub {
  margin: 4px 0 0;
  font-size: 12.5px;
  color: var(--text-tertiary);
}

.voice-head-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--sp-2);
}

.voice-state {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  font-size: 13px;
}

.voice-state--error {
  color: var(--danger-text);
}

.voice-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: var(--sp-3);
}

.voice-card {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  padding: var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-panel);
}

.voice-card.disabled {
  opacity: 0.62;
}

.voice-card-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-2);
}

.voice-card-name {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  color: var(--text-primary);
}

.voice-code {
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: var(--text-tertiary);
}

.voice-desc {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--text-secondary);
}

.voice-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.voice-actions {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
}

.voice-edit-body {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}

.voice-edit-footer {
  display: flex;
  justify-content: flex-end;
  gap: var(--sp-2);
}
</style>
