<script setup lang="ts">
/**
 * 项目级人工审核开关（Phase D D8）：资产审核 / 分镜图审核。
 *
 * 关闭随时生效；由关变开必须先把影响面（多少资产/分镜图会立即变成待审核）
 * 展示给用户确认（对应 D1 接口的 confirm=false → confirm=true 两步）。
 */
import { computed, ref, watch } from 'vue'
import { useQuery, useQueryClient } from '@tanstack/vue-query'
import { NAlert, NSwitch, NSpin, useMessage } from 'naive-ui'
import { getReviewPolicy, updateReviewPolicy } from '@/api/reviews'
import { useConfirmDialog } from '@/composables/useConfirmDialog'

const props = defineProps<{ projectId: string }>()

const message = useMessage()
const queryClient = useQueryClient()
const confirmDialog = useConfirmDialog()

const policyQuery = useQuery({
  queryKey: computed(() => ['review-policy', props.projectId]),
  queryFn: () => getReviewPolicy(props.projectId),
  enabled: computed(() => !!props.projectId),
})

const assetReview = ref(false)
const keyframeReview = ref(false)
const busy = ref(false)

watch(
  () => policyQuery.data.value,
  (data) => {
    if (!data) return
    assetReview.value = data.asset_review
    keyframeReview.value = data.keyframe_review
  },
  { immediate: true },
)

const loadError = computed(() => {
  const e = policyQuery.error.value
  return e instanceof Error ? e.message : e ? String(e) : ''
})

async function afterSaved() {
  await Promise.all([
    queryClient.invalidateQueries({ queryKey: ['review-policy', props.projectId] }),
    queryClient.invalidateQueries({ queryKey: ['project', props.projectId] }),
    queryClient.invalidateQueries({ queryKey: ['review-queue', props.projectId] }),
    queryClient.invalidateQueries({ queryKey: ['assets', props.projectId] }),
  ])
}

function revert() {
  const data = policyQuery.data.value
  assetReview.value = data?.asset_review ?? false
  keyframeReview.value = data?.keyframe_review ?? false
}

async function toggle(field: 'asset_review' | 'keyframe_review', value: boolean) {
  if (busy.value) return
  const next =
    field === 'asset_review'
      ? { asset_review: value, keyframe_review: keyframeReview.value }
      : { asset_review: assetReview.value, keyframe_review: value }
  busy.value = true
  try {
    const res = await updateReviewPolicy(props.projectId, next)
    if (res.requires_confirm) {
      const impact = res.impact ?? {}
      confirmDialog({
        title: '开启人工审核',
        message:
          '开启后，已生成但未审核的对象会立即变为待审核，相关生成会被阻断，直到逐项审核通过。',
        impact: [
          `待审核资产 ${impact.pending_assets ?? 0} 项`,
          `待审核分镜图 ${impact.pending_keyframes ?? 0} 张`,
        ],
        confirmText: '确认开启',
        danger: false,
        onCancel: () => revert(),
        onConfirm: async () => {
          try {
            await updateReviewPolicy(props.projectId, { ...next, confirm: true })
            message.success('审核开关已更新，后续生成将先经过人工审核')
            await afterSaved()
          } catch (e) {
            message.error(`保存失败：${(e as Error).message}`)
            revert()
          }
        },
      })
      return
    }
    message.success('审核开关已更新')
    await afterSaved()
  } catch (e) {
    message.error(`保存失败：${(e as Error).message}`)
    revert()
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <section class="review-policy">
    <div class="rp-title">人工审核</div>
    <div v-if="policyQuery.isLoading.value" class="rp-loading">
      <NSpin size="small" /> 正在加载审核开关…
    </div>
    <NAlert v-else-if="loadError" type="error" :bordered="false">
      加载失败：{{ loadError }}
    </NAlert>
    <template v-else>
      <div class="rp-row">
        <div class="rp-text">
          <span class="rp-label">资产审核</span>
          <span class="rp-hint">角色定妆图 / 场景基准图 / 道具锚定图须审核通过后才能生成分镜图</span>
        </div>
        <NSwitch
          :value="assetReview"
          :disabled="busy"
          @update:value="(v: boolean) => toggle('asset_review', v)"
        />
      </div>
      <div class="rp-row">
        <div class="rp-text">
          <span class="rp-label">分镜图审核</span>
          <span class="rp-hint">分镜图须审核通过后才能生成视频；参考资产被替换后需重新审核</span>
        </div>
        <NSwitch
          :value="keyframeReview"
          :disabled="busy"
          @update:value="(v: boolean) => toggle('keyframe_review', v)"
        />
      </div>
    </template>
  </section>
</template>

<style scoped>
.review-policy {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  padding: var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
}
.rp-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.rp-loading {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  font-size: 12px;
  color: var(--text-secondary);
}
.rp-row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-3);
}
.rp-text {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}
.rp-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
}
.rp-hint {
  font-size: 11px;
  line-height: 1.6;
  color: var(--text-tertiary);
}
</style>
