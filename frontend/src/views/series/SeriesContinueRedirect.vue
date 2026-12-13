<script setup lang="ts">
import { onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { NSpin } from 'naive-ui'
import { getNextAction } from '@/api/series'

/** 旧「续写」入口：先问后端下一步，再跳对应单集页。 */
const route = useRoute()
const router = useRouter()

onMounted(async () => {
  const id = String(route.params.id ?? '')
  try {
    const action = await getNextAction(id)
    if (action.episode_number) {
      await router.replace({
        name: 'series-episode',
        params: { id, number: String(action.episode_number) },
      })
      return
    }
  } catch {
    /* 查询失败时回系列详情，由详情页展示下一步 */
  }
  await router.replace({ name: 'series-detail', params: { id } })
})
</script>

<template>
  <div class="redirect-page">
    <n-spin size="small" />
    <span>正在进入剧集…</span>
  </div>
</template>

<style scoped>
.redirect-page {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: var(--sp-2);
  padding: var(--sp-16);
  font-size: 13px;
  color: var(--text-tertiary);
}
</style>
