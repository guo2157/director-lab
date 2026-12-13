<script setup lang="ts">
import { onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { NSpin } from 'naive-ui'
import { getEpisode } from '@/api/series'

/** 旧审核页入口：查出剧集所属系列与集号后跳到单集页。 */
const route = useRoute()
const router = useRouter()

onMounted(async () => {
  const id = String(route.params.id ?? '')
  try {
    const episode = await getEpisode(id)
    await router.replace({
      name: 'series-episode',
      params: { id: episode.series_id, number: String(episode.episode_number) },
    })
  } catch {
    await router.replace({ name: 'series-list' })
  }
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
