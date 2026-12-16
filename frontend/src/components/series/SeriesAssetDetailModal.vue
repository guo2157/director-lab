<script setup lang="ts">
/**
 * 公共资产详情弹窗：与单集资产库同一套操作口径。
 * 左图右文（窄屏回落单列）：左侧固定比例预览，右侧身份信息 + 提示词 + 操作。
 * 替换 / 重新生成由父页面承载（与单集资产库一致），完成后刷新公共资产库。
 */
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { NButton, NImage, NModal, NSpin, useMessage } from 'naive-ui'
import {
  getAssetRegenerateConfig,
  saveAssetRegeneratePrompt,
} from '@/api/assets'
import PromptEditor from '@/components/ui/PromptEditor.vue'
import StatusTag from '@/components/ui/StatusTag.vue'
import type { Asset } from '@/types/asset'
import type { SeriesAssetItem } from '@/types/seriesV3'

const props = defineProps<{
  show: boolean
  seriesId: string
  item: SeriesAssetItem | null
  /** 当前默认视觉资产：替换 / 重新生成都作用在这张图上 */
  asset: Asset | null
}>()

const emit = defineEmits<{
  'update:show': [boolean]
  /** 上传替换：由父页面打开替换弹窗（与单集资产库同一套组件） */
  replace: []
  /** 重新生成：携带弹窗里当前提示词 */
  regenerate: [string]
}>()

const router = useRouter()
const message = useMessage()

const TYPE_LABEL: Record<string, string> = {
  character: '角色',
  scene: '场景',
  prop: '道具',
}
const LIFECYCLE_LABEL: Record<string, string> = {
  active: '使用中',
  archived: '已归档',
  merged: '已合并',
}

const typeLabel = computed(
  () => TYPE_LABEL[props.item?.asset_type ?? ''] ?? props.item?.asset_type ?? '',
)
const lifecycleLabel = computed(
  () => LIFECYCLE_LABEL[props.item?.lifecycle_status ?? ''] ?? props.item?.lifecycle_status ?? '',
)
const canonicalAsset = computed(() => props.asset)
const imgUrl = computed(() => props.item?.canonical_asset?.file_url ?? '')
const hasVisual = computed(() => Boolean(props.item?.canonical_asset?.has_file) && Boolean(imgUrl.value))
const aliasesText = computed(() => (props.item?.aliases.length ? props.item.aliases.join('、') : '无'))

/* ---------------- 提示词：打开即带出，可直接改 ---------------- */
const prompt = ref('')
const promptVersion = ref('')
const promptSource = ref<'edited' | 'template'>('template')
const loadingConfig = ref(false)
const configError = ref('')

async function loadConfig() {
  const asset = canonicalAsset.value
  prompt.value = ''
  promptVersion.value = ''
  promptSource.value = 'template'
  configError.value = ''
  if (!asset) return
  loadingConfig.value = true
  try {
    const cfg = await getAssetRegenerateConfig(asset.id)
    prompt.value = cfg.prompt || ''
    promptVersion.value = cfg.asset_prompt_version || ''
    promptSource.value = cfg.prompt_source === 'edited' ? 'edited' : 'template'
  } catch (e) {
    configError.value = e instanceof Error ? e.message : '读取提示词失败'
  } finally {
    loadingConfig.value = false
  }
}

watch(
  () => [props.show, props.item?.series_asset_id, props.item?.canonical_asset?.asset_id] as const,
  ([show]) => {
    if (show) void loadConfig()
  },
)

async function copyText(text: string) {
  try {
    await navigator.clipboard.writeText(text)
    message.success('已复制到剪贴板')
  } catch {
    message.error('复制失败，请手动选择复制')
  }
}

/* ---------------- 上传替换 / 重新生成：交给父页面承载 ---------------- */
function openReplace() {
  if (!canonicalAsset.value) return
  emit('update:show', false)
  emit('replace')
}

async function openRegenerate() {
  const asset = canonicalAsset.value
  if (!asset) return
  try {
    await saveAssetRegeneratePrompt(asset.id, { prompt: prompt.value })
  } catch {
    // 保存失败不阻断：本次重新生成仍会显式携带这份提示词
  }
  emit('update:show', false)
  emit('regenerate', prompt.value.trim())
}

function openFullDetail() {
  const item = props.item
  if (!item) return
  emit('update:show', false)
  void router.push({
    name: 'series-asset-detail',
    params: { id: props.seriesId, assetId: item.series_asset_id },
  })
}
</script>

<template>
  <n-modal
    :show="show"
    preset="card"
    closable
    :bordered="false"
    :style="{ width: 'min(1000px, 94vw)' }"
    :content-style="{ maxHeight: 'calc(86vh - 56px)', overflowY: 'auto', overflowX: 'hidden' }"
    @update:show="(v: boolean) => emit('update:show', v)"
  >
    <template #header>
      <div class="modal-head">
        <h2 class="modal-title">公共资产详情</h2>
        <span class="modal-sub">确认后的身份可在本系列各集复用</span>
      </div>
    </template>

    <div v-if="item" class="detail">
      <!-- 左：默认视觉预览（固定比例，图不撑破列宽） -->
      <div class="detail-media">
        <div class="preview-frame" :class="`ratio-${item.asset_type}`">
          <n-image
            v-if="hasVisual"
            :src="imgUrl"
            object-fit="contain"
            class="preview-img"
            :alt="item.canonical_name"
          />
          <div v-else class="preview-empty">
            <span class="preview-empty-title">暂无参考图</span>
            <span class="preview-empty-hint">可在右侧重新生成或上传替换</span>
          </div>
        </div>
        <div class="media-caption">
          <span class="caption-strong">
            {{ item.canonical_asset ? `默认视觉 · v${item.canonical_asset.version}` : '默认视觉' }}
          </span>
          <span v-if="hasVisual" class="caption-hint">点击图片可放大</span>
        </div>
      </div>

      <!-- 右：身份信息 + 提示词 + 操作 -->
      <div class="detail-main">
        <div class="title-row">
          <h3 class="name" :title="item.canonical_name">{{ item.canonical_name }}</h3>
          <span class="type-chip">{{ typeLabel }}</span>
          <StatusTag
            :status="hasVisual ? 'succeeded' : 'pending'"
            :label="hasVisual ? '已生成' : '待生成'"
          />
          <StatusTag
            v-if="item.lifecycle_status !== 'active'"
            status="locked"
            :label="lifecycleLabel"
          />
        </div>

        <dl class="facts">
          <div class="fact">
            <dt>出场</dt>
            <dd>{{ item.episode_count }} 集</dd>
          </div>
          <div class="fact">
            <dt>变体</dt>
            <dd>{{ item.variant_count }} 个</dd>
          </div>
          <div class="fact fact-wide">
            <dt>别名</dt>
            <dd :title="aliasesText">{{ aliasesText }}</dd>
          </div>
        </dl>

        <p v-if="item.description" class="desc">{{ item.description }}</p>

        <n-spin v-if="loadingConfig" class="prompt-loading" size="small" />
        <template v-else>
          <PromptEditor
            v-model="prompt"
            :label="promptVersion ? `生成提示词 · v${promptVersion}` : '生成提示词'"
            :placeholder="canonicalAsset ? '可在此修改，重新生成会用这份提示词' : '暂无提示词'"
            :disabled="!canonicalAsset"
            @copy="copyText"
          />
          <p v-if="configError" class="config-error">{{ configError }}</p>
          <p v-else-if="promptSource === 'edited'" class="prompt-source">当前使用你保存过的提示词</p>
        </template>

        <p class="sync-hint">
          替换或重新生成后，会同步更新所有使用了该公共资产的分集资产图；单集自己生成的资产不受影响。
        </p>

        <div class="actions">
          <n-button
            size="small"
            type="primary"
            :disabled="!canonicalAsset || !!configError"
            @click="openRegenerate"
          >
            重新生成
          </n-button>
          <n-button size="small" :disabled="!canonicalAsset" @click="openReplace">
            上传替换
          </n-button>
          <n-button size="small" quaternary class="link-btn" @click="openFullDetail">
            变体与出场记录 →
          </n-button>
        </div>
      </div>
    </div>
  </n-modal>
</template>

<style scoped>
.modal-head {
  display: flex;
  align-items: baseline;
  gap: var(--sp-3);
  flex-wrap: wrap;
}
.modal-title {
  margin: 0;
  font-family: var(--font-display);
  font-size: 16px;
  font-weight: 600;
  color: var(--text-primary);
}
.modal-sub {
  font-size: 12px;
  color: var(--text-tertiary);
}

.detail {
  display: grid;
  grid-template-columns: minmax(0, 300px) minmax(0, 1fr);
  gap: var(--sp-6);
  align-items: start;
}

/* ---- 左列：预览 ---- */
.detail-media {
  position: sticky;
  top: 0;
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  min-width: 0;
}
.preview-frame {
  position: relative;
  width: 100%;
  min-height: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  background: var(--bg-sunken);
}
/* 预览框比例：角色 4:5、道具 1:1、场景 16:9，避免横幅图被竖框裁掉 */
.preview-frame.ratio-character {
  aspect-ratio: 4 / 5;
}
.preview-frame.ratio-prop {
  aspect-ratio: 1 / 1;
}
.preview-frame.ratio-scene {
  aspect-ratio: 16 / 9;
}
/* NImage 内部 img 不受根节点宽度约束，必须显式收敛，否则会按原图尺寸撑破网格 */
.preview-img {
  width: 100%;
  height: 100%;
  display: block;
}
.preview-img :deep(img) {
  width: 100%;
  height: 100%;
  object-fit: contain;
}
.preview-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: var(--sp-1);
  padding: var(--sp-4);
  text-align: center;
}
.preview-empty-title {
  font-size: 13px;
  color: var(--text-secondary);
}
.preview-empty-hint {
  font-size: 12px;
  color: var(--text-tertiary);
}
.media-caption {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-2);
  font-size: 12px;
  color: var(--text-tertiary);
}
.caption-strong {
  font-family: var(--font-mono);
  color: var(--text-secondary);
}
.caption-hint {
  flex: none;
  color: var(--text-tertiary);
}

/* ---- 右列：身份与操作 ---- */
.detail-main {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  min-width: 0;
}
.title-row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.name {
  margin: 0;
  font-family: var(--font-display);
  font-size: 20px;
  font-weight: 600;
  line-height: 1.3;
  letter-spacing: -0.01em;
  color: var(--text-primary);
  overflow-wrap: anywhere;
}
.type-chip {
  padding: 1px 8px;
  border: 1px solid var(--muted-line);
  border-radius: var(--radius-pill);
  font-family: var(--font-mono);
  font-size: 11px;
  line-height: 18px;
  color: var(--text-tertiary);
  background: var(--muted-soft);
}
.facts {
  display: flex;
  gap: var(--sp-4);
  flex-wrap: wrap;
  margin: 0;
}
.fact {
  display: flex;
  align-items: baseline;
  gap: 6px;
  min-width: 0;
}
.fact + .fact {
  padding-left: var(--sp-4);
  border-left: 1px solid var(--border-subtle);
}
.fact dt {
  flex: none;
  font-size: 12px;
  color: var(--text-tertiary);
}
.fact dd {
  margin: 0;
  font-size: 12.5px;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.fact-wide {
  flex: 1 1 180px;
  min-width: 0;
}
.desc {
  margin: 0;
  font-size: 13px;
  line-height: 1.7;
  color: var(--text-secondary);
  overflow-wrap: anywhere;
}
.prompt-loading {
  padding: var(--sp-4) 0;
}
.config-error {
  margin: 0;
  font-size: 12px;
  color: var(--state-warning);
}
.prompt-source {
  margin: 0;
  font-size: 12px;
  color: var(--text-tertiary);
}
.sync-hint {
  margin: 0;
  padding: var(--sp-2) var(--sp-3);
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
  background: var(--bg-sunken);
  border: 1px solid var(--border-subtle);
  border-left: 2px solid var(--brand-line);
  border-radius: var(--radius);
}
.actions {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  padding-top: var(--sp-3);
  border-top: 1px solid var(--border-subtle);
}
.link-btn {
  margin-left: auto;
}

@media (max-width: 768px) {
  .detail {
    grid-template-columns: minmax(0, 1fr);
    gap: var(--sp-4);
  }
  .detail-media {
    position: static;
  }
  .detail-media .preview-frame {
    aspect-ratio: auto;
    height: min(42vh, 320px);
  }
  .link-btn {
    margin-left: 0;
  }
}
@media (max-width: 480px) {
  .facts {
    gap: var(--sp-2) var(--sp-3);
  }
  .fact + .fact {
    padding-left: var(--sp-3);
  }
  /* 换行后的「别名」不再留分隔线，避免行首出现一根竖线 */
  .fact-wide {
    padding-left: 0;
    border-left: none;
  }
  .actions :deep(.n-button) {
    flex: 1 1 auto;
  }
  .link-btn {
    flex-basis: 100%;
  }
}
</style>
