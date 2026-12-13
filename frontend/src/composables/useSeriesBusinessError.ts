import { useRouter } from 'vue-router'
import { ApiError } from '@/api/client'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { seriesActionTarget } from '@/composables/useSeriesNextAction'
import type { NextAction } from '@/types/series'

/**
 * 系列业务错误统一处理：后端返回的 next_action 直接变成「去处理」按钮。
 * 返回 true 表示已接管该错误，调用方不要再弹重复提示。
 */
export function useSeriesBusinessError(seriesId: () => string) {
  const router = useRouter()
  const confirm = useConfirmDialog()

  function navigate(action: NextAction) {
    const target = seriesActionTarget(action, seriesId())
    if (target) void router.push(target)
  }

  function handle(err: unknown): boolean {
    if (!(err instanceof ApiError)) return false
    const detail = (err.detail ?? {}) as Record<string, unknown>
    const action = detail.next_action as NextAction | undefined
    if (!action) return false
    confirm({
      title: '需要先完成一步',
      message: `${err.message}\n下一步：${action.label}`,
      confirmText: '去处理',
      cancelText: '稍后',
      danger: false,
      onConfirm: () => navigate(action),
    })
    return true
  }

  return { handle, navigate }
}
