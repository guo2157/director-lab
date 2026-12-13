import { computed, type Ref } from 'vue'
import { useQuery } from '@tanstack/vue-query'
import { useRouter } from 'vue-router'
import type { RouteLocationRaw } from 'vue-router'
import { getNextAction } from '@/api/series'
import type { NextAction } from '@/types/series'

/** 把后端 next-action 映射成前端跳转目标（唯一映射入口） */
export function seriesActionTarget(
  action: NextAction | null | undefined,
  seriesId: string,
): RouteLocationRaw | null {
  if (!action || action.action === 'archived') return null
  if (action.action === 'incubate') {
    return { name: 'series-setup', params: { id: seriesId } }
  }
  if (action.episode_number) {
    return {
      name: 'series-episode',
      params: { id: seriesId, number: String(action.episode_number) },
    }
  }
  return { name: 'series-detail', params: { id: seriesId } }
}

export function useSeriesNextAction(seriesId: Ref<string>) {
  const router = useRouter()
  const query = useQuery({
    queryKey: ['series-next-action', seriesId],
    queryFn: () => getNextAction(seriesId.value),
    enabled: computed(() => Boolean(seriesId.value)),
  })

  const action = computed<NextAction | null>(() => query.data.value ?? null)

  function goWith(next: NextAction | null) {
    const target = seriesActionTarget(next, seriesId.value)
    if (target) void router.push(target)
  }

  function go() {
    goWith(action.value)
  }

  return {
    action,
    isLoading: query.isPending,
    isFetching: query.isFetching,
    refetch: query.refetch,
    go,
    goWith,
  }
}
