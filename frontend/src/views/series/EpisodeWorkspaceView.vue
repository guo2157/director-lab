<script setup lang="ts">
import { computed, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useQuery } from '@tanstack/vue-query'
import { NSpin } from 'naive-ui'
import { getWorkspaceSummary } from '@/api/seriesV3'
import type { EpisodeWorkspaceItem } from '@/types/seriesV3'
import SeriesShell from '@/components/series/SeriesShell.vue'

/**
 * 连续集简化：系列层只负责保存剧本，不再提供中间工作区。
 * 旧链接统一重定向到该集独立项目：有项目去解析页，无项目去提交剧本页。
 */
const route = useRoute()
const router = useRouter()

const seriesId = computed(() => String(route.params.id ?? ''))
const episodeId = computed(() => String(route.params.episodeId ?? ''))

const query = useQuery({
  queryKey: ['series-workspace', seriesId],
  queryFn: () => getWorkspaceSummary(seriesId.value),
  enabled: computed(() => Boolean(seriesId.value)),
})

watch(
  () => query.data.value,
  (data) => {
    if (!data) return
    const ep = data.episodes.find((e: EpisodeWorkspaceItem) => e.episode_id === episodeId.value)
    if (ep?.project_id) {
      void router.replace(`/project/${ep.project_id}/parse`)
    } else {
      void router.replace({
        name: 'series-episode-submit',
        params: { id: seriesId.value },
        query: { episodeId: episodeId.value },
      })
    }
  },
  { immediate: true },
)
</script>

<template>
  <SeriesShell :series-id="seriesId" active="episodes">
    <n-spin :show="true">
      <div class="redirect-box">正在进入本集项目…</div>
    </n-spin>
  </SeriesShell>
</template>

<style scoped>
.redirect-box {
  padding: var(--sp-10);
  text-align: center;
  font-size: 13px;
  color: var(--text-tertiary);
}
</style>
