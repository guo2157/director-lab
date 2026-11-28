<script setup lang="ts">
/**
 * 审核门禁错误提示（Phase D D8）。
 *
 * 生成接口因「待审核 / 审核未通过 / 审核过期」被拦时，除了错误信息还要给出
 * 可操作建议，并提供跳到对应审核位置的入口（资产库或分镜图）。
 * 非审核类错误不应渲染本组件（由 parseReviewGateError 过滤）。
 */
import { NAlert, NButton } from 'naive-ui'
import { useRouter } from 'vue-router'
import type { ReviewGateErrorInfo } from '@/api/reviews'

const props = defineProps<{
  projectId: string
  error: ReviewGateErrorInfo | null
}>()

const emit = defineEmits<{ close: [] }>()
const router = useRouter()

function goReview() {
  if (!props.error) return
  const path = props.error.stage === 'assets' ? 'assets' : 'storyboard-images'
  void router.push(`/project/${props.projectId}/${path}`)
}
</script>

<template>
  <n-alert
    v-if="error"
    type="warning"
    :bordered="false"
    closable
    class="gate-alert"
    @close="emit('close')"
  >
    <div class="gate-title">{{ error.message }}</div>
    <ul v-if="error.hints.length" class="gate-hints">
      <li v-for="hint in error.hints" :key="hint">{{ hint }}</li>
    </ul>
    <n-button size="tiny" type="primary" secondary @click="goReview">
      去{{ error.stage === 'assets' ? '资产库' : '分镜图' }}审核
    </n-button>
  </n-alert>
</template>

<style scoped>
.gate-alert {
  margin-bottom: var(--sp-3);
}
.gate-title {
  font-size: 13px;
  line-height: 1.6;
}
.gate-hints {
  margin: var(--sp-1) 0 var(--sp-2);
  padding-left: 18px;
  font-size: 12px;
  line-height: 1.7;
  color: var(--text-secondary);
}
</style>
