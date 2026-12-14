import { del, get, post } from './client'
import type {
  AnalysisStartResult,
  CurrentScript,
  EpisodeAnalysisView,
  KnowledgeProposal,
  SeriesKnowledgeView,
  UserScriptSubmitResult,
  WorkspaceSummary,
} from '@/types/seriesV3'

/** 系列工作台摘要：服务端统一判断「下一步」，前端只渲染 */
export function getWorkspaceSummary(seriesId: string) {
  return get<WorkspaceSummary>(`/series/${seriesId}/workspace-summary`)
}

/** 提交本集用户剧本（只有正文必填；不触发任何 AI 生成/改写） */
export function submitUserScript(
  seriesId: string,
  episodeId: string,
  payload: {
    content: string
    title?: string | null
    production_note?: string | null
    client_request_id?: string | null
    source_filename?: string | null
  },
) {
  return post<UserScriptSubmitResult>(
    `/series/${seriesId}/episodes/${episodeId}/script-versions`,
    payload,
  )
}

/** 当前用户提交的剧本版本（含 hash 一致性校验结果） */
export function getCurrentScript(episodeId: string) {
  return get<CurrentScript>(`/episodes/${episodeId}/scripts/current`)
}

/** 启动本集三路分析（制作解析 / 剧情分析 / 世界观人物提取） */
export function startAnalysis(
  episodeId: string,
  payload?: { series_script_version_id?: string | null; force?: boolean },
) {
  return post<AnalysisStartResult>(`/episodes/${episodeId}/analysis`, payload ?? {})
}

/** 只重试失败的单个子任务 */
export function retryAnalysisStage(
  episodeId: string,
  payload: { stage: string; series_script_version_id?: string | null },
) {
  return post<AnalysisStartResult>(`/episodes/${episodeId}/analysis/retry`, payload)
}

/** 三路分析结果与各自就绪度 */
export function getEpisodeAnalysis(episodeId: string) {
  return get<EpisodeAnalysisView>(`/episodes/${episodeId}/analysis`)
}

/** 系列资料：正式世界观分组 + 人物档案 + 版本历史 */
export function getSeriesKnowledge(seriesId: string) {
  return get<SeriesKnowledgeView>(`/series/${seriesId}/knowledge`)
}

/** 本集世界观/人物提案 */
export function listKnowledgeProposals(episodeId: string) {
  return get<{
    episode_id: string
    series_id: string
    knowledge_status: string
    proposals: KnowledgeProposal[]
    order_blockers: Array<{ episode_number: number; message: string }>
  }>(`/episodes/${episodeId}/knowledge-proposals`)
}

export function getKnowledgeProposal(episodeId: string, proposalId: string) {
  return get<KnowledgeProposal>(
    `/episodes/${episodeId}/knowledge-proposals/${proposalId}`,
  )
}

/** 确认提案（可只接受部分条目；带 base Bible 版本乐观锁） */
export function confirmKnowledgeProposal(
  episodeId: string,
  proposalId: string,
  payload: {
    expected_bible_version_id?: string | null
    accepted_worldbuilding?: string[] | null
    accepted_characters?: string[] | null
    edits?: Record<string, unknown> | null
    decision_note?: string | null
  },
) {
  return post<{
    proposal_id: string
    status: string
    bible_version_id: string | null
    bible_version: number | null
    idempotent_replay: boolean
    changes: Array<Record<string, unknown>>
    note?: string
  }>(`/episodes/${episodeId}/knowledge-proposals/${proposalId}/confirm`, payload)
}

export function rejectKnowledgeProposal(
  episodeId: string,
  proposalId: string,
  payload?: { reason?: string | null },
) {
  return post<KnowledgeProposal>(
    `/episodes/${episodeId}/knowledge-proposals/${proposalId}/reject`,
    payload ?? {},
  )
}

/** 前序 Bible 更新后重算 Diff（不重跑制作解析） */
export function recheckKnowledgeProposals(episodeId: string) {
  return post<{
    episode_id: string
    current_bible_version_id: string | null
    rechecked: number
    knowledge_status: string
    order_blockers: Array<{ episode_number: number; message: string }>
    note: string
  }>(`/episodes/${episodeId}/knowledge-proposals/recheck`)
}

// ---------------------------------------------- Phase 6：资产映射与生产进度

export interface AssetCandidate {
  asset_id: string
  name: string
  asset_type: string
  version: number
  match_reason: string
  requires_manual_confirm: boolean
}

export interface AssetCandidatesResponse {
  episode_id: string
  script_version_id: string | null
  candidates: Record<string, AssetCandidate[]>
  bound_names: string[]
  unresolved: string[]
  note: string
}

export interface AssetSyncResponse {
  episode_id: string
  project_id: string | null
  registered_series_assets: number
  registered_episode_refs: number
  skipped: number
  total_project_assets: number
  note: string
}

export interface ProductionProgressItem {
  episode_id: string
  episode_number: number
  title: string | null
  project_id: string | null
  production_status: string
  shot_total: number
  shot_with_video: number
  asset_count: number
  video_ratio: number | null
}

export interface ProductionProgressResponse {
  series_id: string
  episodes: ProductionProgressItem[]
  note: string
}

export function syncEpisodeAssets(episodeId: string): Promise<AssetSyncResponse> {
  return post(`/episodes/${episodeId}/assets/sync`, {})
}

export function getAssetCandidates(episodeId: string): Promise<AssetCandidatesResponse> {
  return get(`/episodes/${episodeId}/assets/candidates`)
}

export function bindEpisodeAsset(
  episodeId: string,
  assetId: string,
  usageType?: string,
  isRequired = false,
): Promise<{ asset_id: string; asset_name: string; ref_id: string }> {
  return post(`/episodes/${episodeId}/assets/bind`, {
    asset_id: assetId,
    usage_type: usageType,
    is_required: isRequired,
  })
}

export function unbindEpisodeAsset(
  episodeId: string,
  assetId: string,
): Promise<{ removed: number; kept: number }> {
  return del(`/episodes/${episodeId}/assets/${assetId}`)
}

export function getProductionProgress(
  seriesId: string,
): Promise<ProductionProgressResponse> {
  return get(`/series/${seriesId}/production-progress`)
}

export function recheckContinuity(
  episodeId: string,
): Promise<{
  episode_id: string
  rechecked: boolean
  continuity_status: string
  provisional: boolean
  issue_count: number
  blocked_by_episodes: string[]
  note: string
}> {
  return post(`/episodes/${episodeId}/continuity/recheck`, {})
}
