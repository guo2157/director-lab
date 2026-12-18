<script setup lang="ts">
/**
 * 新建作品弹窗：单集项目 / 系列两种创建类型。
 * 自持表单状态与创建 mutation，对外只暴露 open() 与 created 事件，避免父级堆状态。
 */
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useMutation, useQuery } from '@tanstack/vue-query'
import {
  NButton,
  NForm,
  NFormItem,
  NInput,
  NModal,
  NSelect,
  useMessage,
} from 'naive-ui'
import type { FormInst, FormRules } from 'naive-ui'
import { createProject, getStyleOptions } from '@/api/projects'
import { createSeries } from '@/api/series'
import type { SeriesCreatePayload, SeriesListItem } from '@/types/series'
import type { AspectRatio, CreateProjectPayload, Project } from '@/types/project'
import { NIcon } from 'naive-ui'
import { FilmOutline, LibraryOutline } from '@vicons/ionicons5'
import { useConfirmDialog } from '@/composables/useConfirmDialog'

const emit = defineEmits<{
  created: [project: Project]
  'created-series': [series: SeriesListItem]
}>()

const router = useRouter()
const confirmDialog = useConfirmDialog()
const message = useMessage()

const ASPECT_OPTIONS: AspectRatio[] = ['9:16', '16:9', '1:1']

const show = ref(false)
const createType = ref<'project' | 'series'>('project')
const formRef = ref<FormInst | null>(null)
const seriesFormRef = ref<FormInst | null>(null)
const formModel = ref<{
  name: string
  aspect_ratio: AspectRatio
  genre: string | null
  style: string | null
}>({
  name: '',
  aspect_ratio: '16:9',
  genre: '',
  style: '',
})
const seriesForm = ref<{
  name: string
  aspect_ratio: AspectRatio
  genre: string | null
  style: string | null
}>({
  name: '',
  aspect_ratio: '16:9',
  genre: '',
  style: '',
})

/* ---------- 题材/风格选项（单集项目与连续集共用后端选项，避免口径不一致） ---------- */
const styleOptionsQuery = useQuery({
  queryKey: ['style-options'],
  queryFn: () => getStyleOptions(),
  staleTime: 5 * 60 * 1000,
})
const styleOptions = computed(() => styleOptionsQuery.data.value)
const genreOptions = computed(() =>
  (styleOptions.value?.genre_groups ?? []).map((g) => ({
    type: 'group' as const,
    label: g.group,
    key: g.group,
    children: g.tags.map((t) => ({ label: t, value: t })),
  })),
)
const visualStyleOptions = computed(() =>
  (styleOptions.value?.visual_styles ?? []).map((s) => ({ label: s.label, value: s.label })),
)
/** 整体风格说明提示：按当前选中的展示名取描述 */
function styleHint(label: string | null): string {
  if (!label) return ''
  return (
    (styleOptions.value?.visual_styles ?? []).find((s) => s.label === label)?.description ?? ''
  )
}

const rules: FormRules = {
  name: [
    { required: true, message: '请输入作品名称', trigger: ['blur', 'input'] },
    {
      validator: (_rule, value: string) => value.trim().length >= 1 && value.trim().length <= 100,
      message: '作品名称需为 1-100 个字符',
      trigger: ['blur', 'input'],
    },
  ],
}
const seriesRules: FormRules = {
  name: [
    { required: true, message: '请输入连续集名称', trigger: ['blur', 'input'] },
    {
      validator: (_rule, value: string) => value.trim().length >= 1 && value.trim().length <= 200,
      message: '连续集名称需为 1-200 个字符',
      trigger: ['blur', 'input'],
    },
  ],
}

function open() {
  createType.value = 'project'
  formModel.value = { name: '', aspect_ratio: '16:9', genre: '', style: '' }
  seriesForm.value = { name: '', aspect_ratio: '16:9', genre: '', style: '' }
  show.value = true
}
defineExpose({ open })

function onUpdateShow(v: boolean) {
  if (v) {
    show.value = true
    return
  }
  if (formModel.value.name.trim() !== '') {
    confirmDialog({
      title: '放弃未保存的修改？',
      message: '当前表单已填写内容，关闭后将丢失。',
      confirmText: '放弃修改',
      cancelText: '继续编辑',
      onConfirm: () => {
        show.value = false
      },
    })
  } else {
    show.value = false
  }
}

function errMsg(e: unknown): string {
  return e instanceof Error ? e.message : '操作失败，请稍后重试'
}

const { mutate: mutateCreate, isPending: creating } = useMutation({
  mutationFn: createProject,
  onSuccess: (p) => {
    message.success(`作品「${p.name}」创建成功`)
    show.value = false
    emit('created', p)
  },
  onError: (e) => {
    // 配置未完成：阻断并引导用户前往设置页
    const code = (e as { code?: string })?.code
    if (code === 'llm_not_configured' || code === 'comfyui_not_configured') {
      const isLlm = code === 'llm_not_configured'
      confirmDialog({
        title: isLlm ? '语言模型未配置' : 'ComfyUI 未配置',
        message: isLlm
          ? '创建作品前需要先完成语言模型配置（API URL / API Key / 模型名称）。是否前往设置页面进行配置？'
          : '创建作品前需要先完成 ComfyUI 配置（至少一个启用实例）。是否前往设置页面进行配置？',
        confirmText: '前往设置',
        cancelText: '暂不创建',
        danger: false,
        onConfirm: () => {
          show.value = false
          void router.push('/settings')
        },
      })
      return
    }
    message.error(errMsg(e))
  },
})
const { mutate: mutateCreateSeries, isPending: creatingSeries } = useMutation({
  mutationFn: (payload: SeriesCreatePayload) => createSeries(payload),
  onSuccess: (s) => {
    message.success(`连续集「${s.name}」创建成功`)
    show.value = false
    emit('created-series', s)
  },
  onError: (e) => {
    message.error(errMsg(e))
  },
})

async function handleCreate() {
  try {
    await formRef.value?.validate()
  } catch {
    return
  }
  const payload: CreateProjectPayload = {
    name: formModel.value.name.trim(),
    aspect_ratio: formModel.value.aspect_ratio,
  }
  // 题材/整体风格留空则完全使用后端默认风格基线；填写后与默认值合并提交
  const genre = (formModel.value.genre ?? '').trim()
  const styleLabel = (formModel.value.style ?? '').trim()
  if ((genre || styleLabel) && styleOptions.value) {
    const visualStyle = styleLabel
      ? (styleOptions.value.visual_styles.find((s) => s.label === styleLabel)?.value ?? '')
      : ''
    payload.style_config = {
      ...styleOptions.value.defaults,
      ...(genre ? { genre_tags: [genre] } : {}),
      ...(visualStyle ? { visual_style: visualStyle } : {}),
    }
  }
  mutateCreate(payload)
}
async function handleCreateSeries() {
  try {
    await seriesFormRef.value?.validate()
  } catch {
    return
  }
  const payload: SeriesCreatePayload = {
    name: seriesForm.value.name.trim(),
    aspect_ratio: seriesForm.value.aspect_ratio,
    genre: (seriesForm.value.genre ?? '').trim() || null,
    style: (seriesForm.value.style ?? '').trim() || null,
  }
  mutateCreateSeries(payload)
}
</script>

<template>
  <n-modal
    :show="show"
    :on-update:show="onUpdateShow"
    preset="card"
    title="短剧创作"
    class="create-modal"
    :style="{ width: '520px' }"
    :mask-closable="false"
  >
    <!-- ===== 创建类型选择 ===== -->
    <div class="create-type-cards">
      <button
        type="button"
        class="create-type-card"
        :class="{ active: createType === 'project' }"
        :aria-pressed="createType === 'project'"
        @click="createType = 'project'"
      >
        <span class="ct-icon" aria-hidden="true"><n-icon :component="FilmOutline" :size="22" /></span>
        <span class="ct-name">单集项目</span>
        <span class="ct-desc">独立的单集漫剧，快速从剧本到成片</span>
      </button>
      <button
        type="button"
        class="create-type-card"
        :class="{ active: createType === 'series' }"
        :aria-pressed="createType === 'series'"
        @click="createType = 'series'"
      >
        <span class="ct-icon" aria-hidden="true"><n-icon :component="LibraryOutline" :size="22" /></span>
        <span class="ct-name">连续集</span>
        <span class="ct-desc">多集长篇创作，统一世界观与角色资产</span>
      </button>
    </div>

    <!-- ===== 单集项目表单 ===== -->
    <n-form
      v-if="createType === 'project'"
      ref="formRef"
      :model="formModel"
      :rules="rules"
      label-placement="top"
      :show-require-mark="false"
    >
      <n-form-item label="作品名称" path="name">
        <n-input
          v-model:value="formModel.name"
          placeholder="请输入作品名称（1-100 字符）"
          maxlength="100"
        />
      </n-form-item>
      <n-form-item label="画幅比" path="aspect_ratio">
        <div class="ratio-cards">
          <button
            v-for="r in ASPECT_OPTIONS"
            :key="r"
            type="button"
            class="ratio-card"
            :class="{ active: formModel.aspect_ratio === r }"
            :aria-pressed="formModel.aspect_ratio === r"
            @click="formModel.aspect_ratio = r"
          >
            <span class="ratio-shape" :class="`shape-${r.replace(':', '-')}`" aria-hidden="true"></span>
            <span class="ratio-label">{{ r }}</span>
          </button>
        </div>
      </n-form-item>
      <div class="form-row">
        <n-form-item label="题材类型" path="genre" class="form-row-item">
          <n-select
            v-model:value="formModel.genre"
            :options="genreOptions"
            placeholder="选择题材类型"
            filterable
            clearable
          />
        </n-form-item>
        <n-form-item label="整体风格" path="style" class="form-row-item">
          <n-select
            v-model:value="formModel.style"
            :options="visualStyleOptions"
            placeholder="选择整体视觉风格"
            filterable
            clearable
          />
        </n-form-item>
      </div>
      <div v-if="styleHint(formModel.style)" class="style-hint">{{ styleHint(formModel.style) }}</div>
    </n-form>

    <!-- ===== 系列表单 ===== -->
    <n-form
      v-else
      ref="seriesFormRef"
      :model="seriesForm"
      :rules="seriesRules"
      label-placement="top"
      :show-require-mark="false"
    >
      <n-form-item label="连续集名称" path="name">
        <n-input
          v-model:value="seriesForm.name"
          placeholder="例如：小熊成长记"
          maxlength="200"
          show-count
        />
      </n-form-item>
      <n-form-item label="画幅比" path="aspect_ratio">
        <div class="ratio-cards">
          <button
            v-for="r in ASPECT_OPTIONS"
            :key="r"
            type="button"
            class="ratio-card"
            :class="{ active: seriesForm.aspect_ratio === r }"
            :aria-pressed="seriesForm.aspect_ratio === r"
            @click="seriesForm.aspect_ratio = r"
          >
            <span class="ratio-shape" :class="`shape-${r.replace(':', '-')}`" aria-hidden="true"></span>
            <span class="ratio-label">{{ r }}</span>
          </button>
        </div>
      </n-form-item>
      <div class="form-row">
        <n-form-item label="题材类型" path="genre" class="form-row-item">
          <n-select
            v-model:value="seriesForm.genre"
            :options="genreOptions"
            placeholder="选择题材类型"
            filterable
            clearable
          />
        </n-form-item>
        <n-form-item label="整体风格" path="style" class="form-row-item">
          <n-select
            v-model:value="seriesForm.style"
            :options="visualStyleOptions"
            placeholder="选择整体视觉风格"
            filterable
            clearable
          />
        </n-form-item>
      </div>
      <div v-if="styleHint(seriesForm.style)" class="style-hint">{{ styleHint(seriesForm.style) }}</div>
    </n-form>

    <template #footer>
      <div class="modal-footer">
        <n-button @click="onUpdateShow(false)">取消</n-button>
        <n-button
          v-if="createType === 'project'"
          type="primary"
          :loading="creating"
          @click="handleCreate"
        >创建作品</n-button>
        <n-button
          v-else
          type="primary"
          :loading="creatingSeries"
          @click="handleCreateSeries"
        >创建连续集</n-button>
      </div>
    </template>
  </n-modal>
</template>

<style scoped>
/* ===== 创建类型选择卡 ===== */
.create-type-cards {
  display: flex;
  gap: var(--sp-3);
  margin-bottom: var(--sp-4);
}
.create-type-card {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: var(--sp-1);
  padding: 14px;
  text-align: left;
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  cursor: pointer;
  color: var(--text-primary);
  transition:
    border-color 0.2s ease,
    background-color 0.2s ease;
}
.create-type-card:hover {
  border-color: var(--border-strong);
}
.create-type-card.active {
  border-color: var(--brand-primary);
  background: var(--brand-soft);
}
.create-type-card:focus-visible {
  outline: 2px solid var(--brand-hover);
  outline-offset: 2px;
}
.ct-icon {
  font-size: 22px;
  line-height: 1;
}
.ct-name {
  margin-top: 6px;
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
}
.ct-desc {
  font-size: 12px;
  line-height: 18px;
  color: var(--text-secondary);
}
/* ===== 画幅比 ===== */
.ratio-cards {
  display: flex;
  gap: var(--sp-3);
  width: 100%;
}
.ratio-card {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: var(--sp-2);
  padding: var(--sp-3);
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  cursor: pointer;
  color: var(--text-primary);
  transition:
    border-color 0.2s ease,
    background-color 0.2s ease;
}
.ratio-card:hover {
  border-color: var(--border-strong);
}
.ratio-card.active {
  border-color: var(--brand-primary);
  background: var(--brand-soft);
}
.ratio-card:focus-visible {
  outline: 2px solid var(--brand-hover);
  outline-offset: 2px;
}
.ratio-shape {
  display: block;
  border-radius: var(--radius);
  background: var(--brand-primary);
}
.shape-9-16 {
  width: 18px;
  height: 32px;
}
.shape-16-9 {
  width: 32px;
  height: 18px;
}
.shape-1-1 {
  width: 26px;
  height: 26px;
}
.ratio-label {
  font-size: 13px;
  line-height: 20px;
}
/* ===== 题材类型 / 整体风格 两列 ===== */
.form-row {
  display: flex;
  gap: var(--sp-3);
}
.form-row-item {
  flex: 1;
  min-width: 0;
}
.style-hint {
  margin-top: calc(-1 * var(--sp-2));
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
}
.modal-footer {
  display: flex;
  justify-content: flex-end;
  gap: var(--sp-3);
}
</style>
