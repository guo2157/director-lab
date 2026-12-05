import { get, post, put } from './client'

/** 资产审核状态（NULL=未审核 / approved / rejected / revision_required） */
export type ReviewStatus = 'approved' | 'rejected' | 'revision_required' | null

/** 审核动作：通过 / 驳回 / 要求修改 */
export type ReviewAction = 'approve' | 'reject' | 'revise'

export interface ReviewPolicy {
  asset_review: boolean
  keyframe_review: boolean
}

/** GET /projects/{id}/review-policy 的返回：项目 id + 两个开关（后端为扁平结构） */
export interface ReviewPolicyResponse extends ReviewPolicy {
  project_id: string
}

/** 开启审核前的影响面（confirm=false 时返回） */
export interface ReviewPolicyImpact {
  pending_assets?: number
  pending_keyframes?: number
  [key: string]: number | undefined
}

/** PUT /projects/{id}/review-policy 的返回 */
export interface ReviewPolicyUpdateResponse {
  requires_confirm: boolean
  impact?: ReviewPolicyImpact | null
  review_policy: ReviewPolicy
}

export interface ReviewQueueItem {
  asset_id: string
  asset_type: string
  name: string
  version: number
  review_status: ReviewStatus
  review_comment?: string | null
  review_round?: number | null
  thumb_url?: string | null
  url?: string | null
  /** 分镜图专用：第 N 集第 M 镜 */
  shot_id?: string | null
  label?: string | null
}

export interface ReviewQueueResponse {
  stage: 'assets' | 'keyframes'
  policy_off: boolean
  items: ReviewQueueItem[]
}

export interface ReviewResult {
  asset_id: string
  project_id: string
  asset_type: string
  version: number
  validity: string
  review_status: ReviewStatus
  reviewed_at: string | null
  reviewer: string | null
  review_comment: string | null
  review_round: number | null
}

/** 项目级审核开关 */
export function getReviewPolicy(projectId: string) {
  return get<ReviewPolicyResponse>(`/projects/${projectId}/review-policy`)
}

/**
 * 修改审核开关。
 * 由关变开时必须先 confirm=false 拿到影响面，用户确认后再以 confirm=true 提交。
 */
export function updateReviewPolicy(
  projectId: string,
  payload: { asset_review?: boolean; keyframe_review?: boolean; confirm?: boolean },
) {
  return put<ReviewPolicyUpdateResponse>(`/projects/${projectId}/review-policy`, payload)
}

/** 单条审核：expected_version 防止「看的是旧版本、提交时已换新版本」 */
export function reviewAsset(
  projectId: string,
  assetId: string,
  payload: { action: ReviewAction; comment?: string; expected_version?: number },
) {
  return post<ReviewResult>(`/projects/${projectId}/assets/${assetId}/review`, payload)
}

/** 批量审核：任意一条失败则整批回滚（后端保证） */
export function reviewAssetsBatch(
  projectId: string,
  items: Array<{ asset_id: string; action: ReviewAction; comment?: string; expected_version?: number }>,
) {
  return post<{ items: ReviewResult[] }>(`/projects/${projectId}/reviews/batch`, { items })
}

/** 批量审核预校验失败项（后端随 409 返回的 failures 明细） */
export interface ReviewBatchFailure {
  asset_id: string
  code?: string
  reason?: string
}

/**
 * 从批量审核错误里取出逐项失败原因。
 * 后端 review_batch_failed 的 detail.failures = [{asset_id, code, reason}]，
 * 前端据此高亮具体哪条资产版本不匹配/文件缺失，而不是只提示"整批已回滚"。
 */
export function reviewBatchFailuresOf(err: unknown): ReviewBatchFailure[] {
  const detail = (err as { detail?: unknown } | null | undefined)?.detail
  if (!detail || typeof detail !== 'object') return []
  const failures = (detail as { failures?: unknown }).failures
  if (!Array.isArray(failures)) return []
  return failures
    .filter((f): f is Record<string, unknown> => !!f && typeof f === 'object')
    .map((f) => ({
      asset_id: String(f.asset_id ?? ''),
      code: typeof f.code === 'string' ? f.code : undefined,
      reason: typeof f.reason === 'string' ? f.reason : undefined,
    }))
}

/** 待审队列；开关关闭时返回空列表 + policy_off=true */
export function listReviewQueue(projectId: string, stage: 'assets' | 'keyframes' = 'assets') {
  return get<ReviewQueueResponse>(`/projects/${projectId}/reviews/queue`, { stage })
}

/* ------------------------------------------------------------------ */
/* 门禁错误的审核提示（D8）：把生成接口返回的 blockers 转成可读建议 + 审核入口 */
/* ------------------------------------------------------------------ */

/** 审核类阻断原因 → 建议动作（后端 blockers 自带 suggestion 时优先用后端文案） */
const REVIEW_REASON_HINTS: Record<string, string> = {
  asset_pending_review: '请在资产库审核该资产',
  asset_review_rejected: '该资产审核未通过，请重新生成或替换后再审核',
  keyframe_pending_review: '请在分镜图页面审核该分镜图',
  keyframe_review_rejected: '该分镜图审核未通过，请重新生成或重新审核',
  keyframe_review_stale: '参考资产已更新，请重新审核该分镜图',
  shot_keyframe_pending_review: '请在分镜图页面审核该分镜图',
  shot_keyframe_review_stale: '参考资产已更新，请重新审核该分镜图',
}

export interface ReviewGateErrorInfo {
  message: string
  hints: string[]
  /** 应跳转的审核位置：assets=资产库 / keyframes=分镜图 */
  stage: 'assets' | 'keyframes'
}

/**
 * 解析生成接口的审核门禁错误。
 *
 * 只处理「审核相关」的阻断原因；非审核原因（缺图 / 生成中）返回 null，
 * 调用方继续按原有提示处理，避免把所有生成失败都引导到审核页。
 */
export function parseReviewGateError(err: unknown): ReviewGateErrorInfo | null {
  const e = err as { message?: string; detail?: unknown } | null | undefined
  const detail = e?.detail as { blockers?: unknown } | undefined
  const blockers = Array.isArray(detail?.blockers) ? (detail!.blockers as Array<Record<string, unknown>>) : []
  const reviewBlockers = blockers.filter((b) => typeof b?.reason === 'string' && b.reason in REVIEW_REASON_HINTS)
  if (!reviewBlockers.length) return null
  const stage = reviewBlockers.some((b) => String(b.reason).startsWith('asset_')) ? 'assets' : 'keyframes'
  const hints = [
    ...new Set(
      reviewBlockers.map((b) => {
        const suggestion = typeof b.suggestion === 'string' ? b.suggestion : ''
        return suggestion || REVIEW_REASON_HINTS[String(b.reason)]
      }),
    ),
  ]
  return { message: e?.message || '存在未通过审核的项，请先完成审核', hints, stage }
}