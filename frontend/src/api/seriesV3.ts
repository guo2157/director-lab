import { apiClient, apiUrl, del, get, patch, post, put } from './client'
import type {
  AnalysisStartResult,
  AssetLifecycleStatus,
  AssetProposal,
  AssetProposalListResponse,
  AssetReviewSummary,
  AssetUsage,
  AssetVariantType,
  CurrentScript,
  EpisodeAnalysisView,
  FinalVideosBatchPlan,
  FinalVideosResponse,
  GenerateAssetProposalsResponse,
  KnowledgeProposal,
  SeriesAssetDetail,
  SeriesAssetLibraryResponse,
  SeriesKnowledgeView,
  SeriesLibraryVoicePayload,
  SeriesLibraryVoicePreviewPayload,
  SeriesLibraryVoicePreviewResult,
  SeriesLibraryVoiceReferenceDraft,
  ScriptPrecheckResult,
  ScriptSplitSubmitResult,
  UserScriptSubmitResult,
  WorkspaceSummary,
  BatchJobPayload,
  ChapterPatchResult,
  ChapterPreview,
  EntitiesResponse,
  EpisodeGeneration,
  ImportBatchItem,
  ImportedChapterResult,
  JobSubmitResult,
  NovelEpisode,
  NovelEpisodePage,
  ScriptConfirmBatchResult,
  SeriesEntityItem,
  SeriesTargetsPayload,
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

/** 保存前输入预算预检：只读，不建剧集/版本，超预算时给出拆分方案 */
export function precheckScript(
  seriesId: string,
  payload: {
    content: string
    episode_number?: number | null
    episode_id?: string | null
    segment_count?: number | null
  },
) {
  return post<ScriptPrecheckResult>(`/series/${seriesId}/scripts/precheck`, payload)
}

/** 超预算剧本按用户确认自动拆成多集（服务端按原文确定性切分） */
export function splitSubmitScript(
  seriesId: string,
  payload: {
    content: string
    episode_number?: number | null
    episode_id?: string | null
    segment_count?: number | null
    title?: string | null
    production_note?: string | null
    client_request_id?: string | null
  },
) {
  return post<ScriptSplitSubmitResult>(`/series/${seriesId}/scripts/split-submit`, payload)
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

// ---------------------------------------------- V5：公共资产库与匹配提案

/** 本集资产匹配提案（六动作分类 + 原文证据 + 服务端聚合状态） */
export function listAssetProposals(episodeId: string): Promise<AssetProposalListResponse> {
  return get(`/episodes/${episodeId}/asset-proposals`)
}

/** 按当前分析结果生成/刷新提案（幂等，不重跑制作解析） */
export function generateAssetProposals(
  episodeId: string,
): Promise<GenerateAssetProposalsResponse> {
  return post(`/episodes/${episodeId}/asset-proposals/generate`, {})
}

/** 资产库版本变化后只重算提案 */
export function recheckAssetProposals(
  episodeId: string,
): Promise<GenerateAssetProposalsResponse & { matching_status: string }> {
  return post(`/episodes/${episodeId}/asset-proposals/recheck`, {})
}

export interface AssetProposalDecision {
  expected_asset_library_version?: number | null
  content_hash?: string | null
  action?: string | null
  series_asset_id?: string | null
  variant_type?: AssetVariantType | null
  variant_name?: string | null
  variant_description?: string | null
  canonical_name?: string | null
  aliases?: string[] | null
  entity_id?: string | null
  force_new_identity?: boolean
}

/** 确认单条提案（乐观锁 + 幂等） */
export function confirmAssetProposal(
  episodeId: string,
  proposalId: string,
  payload: AssetProposalDecision,
): Promise<{
  proposal_id: string
  status: string
  action: string
  idempotent_replay: boolean
  result: Record<string, unknown>
  asset_library_version: number
  matching: import('@/types/seriesV3').AssetMatchingState
}> {
  return post(`/episodes/${episodeId}/asset-proposals/${proposalId}/confirm`, payload)
}

export function rejectAssetProposal(
  episodeId: string,
  proposalId: string,
  payload?: { reason?: string | null },
): Promise<AssetProposal> {
  return post(`/episodes/${episodeId}/asset-proposals/${proposalId}/reject`, payload ?? {})
}

/** 批量确认安全项：只覆盖高置信复用/单集临时，返回逐项明细 */
export function confirmAssetProposalsBatch(
  episodeId: string,
  payload?: {
    proposal_ids?: string[]
    expected_asset_library_version?: number | null
    content_hash?: string | null
  },
): Promise<{
  episode_id: string
  confirmed: number
  failed: number
  results: Array<{ proposal_id: string; ok: boolean; action?: string; error?: string; message?: string }>
  asset_library_version: number
  note: string
}> {
  return post(`/episodes/${episodeId}/asset-proposals/confirm-batch`, payload ?? {})
}

/** 系列级待审核提案（资产库「待审核」视图，跨集汇总） */
export function listSeriesAssetProposals(
  seriesId: string,
  status = 'pending',
): Promise<{
  series_id: string
  asset_library_version: number
  total: number
  items: Array<AssetProposal & { episode_number: number | null }>
}> {
  return get(`/series/${seriesId}/asset-proposals`, { status })
}

/** 系列公共资产库（只含已确认身份，提案不计入） */
export function getAssetLibrary(
  seriesId: string,
  params?: {
    asset_type?: string
    keyword?: string
    lifecycle?: AssetLifecycleStatus
    page?: number
    page_size?: number
  },
): Promise<SeriesAssetLibraryResponse> {
  return get(`/series/${seriesId}/asset-library`, params)
}

/** 上传替换公共资产默认图：原地覆盖，并同步到各集对应的本地引用资产 */
export function replaceSeriesAssetImage(
  seriesId: string,
  assetId: string,
  file: File,
): Promise<SeriesAssetDetail> {
  const form = new FormData()
  form.append('file', file)
  return apiClient
    .post<SeriesAssetDetail>(`/series/${seriesId}/asset-library/${assetId}/replace`, form, {
      headers: { 'Content-Type': 'multipart/form-data' },
      timeout: 300000,
    })
    .then((res) => res.data)
}

export function getAssetReviewSummary(seriesId: string): Promise<AssetReviewSummary> {
  return get(`/series/${seriesId}/asset-library/review-summary`)
}

export function getSeriesAssetDetail(
  seriesId: string,
  assetId: string,
): Promise<SeriesAssetDetail> {
  return get(`/series/${seriesId}/asset-library/${assetId}`)
}

export function getSeriesAssetUsages(
  seriesId: string,
  assetId: string,
): Promise<{ series_id: string; series_asset_id: string; usages: AssetUsage[] }> {
  return get(`/series/${seriesId}/asset-library/${assetId}/usages`)
}

export function updateSeriesAsset(
  seriesId: string,
  assetId: string,
  payload: {
    canonical_name?: string | null
    aliases?: string[] | null
    description?: string | null
    expected_asset_library_version?: number | null
  },
): Promise<SeriesAssetDetail> {
  return patch(`/series/${seriesId}/asset-library/${assetId}`, payload)
}

export function archiveSeriesAsset(
  seriesId: string,
  assetId: string,
  expectedAssetLibraryVersion?: number | null,
): Promise<SeriesAssetDetail> {
  return post(`/series/${seriesId}/asset-library/${assetId}/archive`, {
    expected_asset_library_version: expectedAssetLibraryVersion ?? null,
  })
}

/** 解除本集资产使用关系（改回单集临时资源）：保留 Project 资产与媒体文件 */
export function removeEpisodeAssetUsage(
  episodeId: string,
  refId: string,
): Promise<{ removed_ref_id: string; kept_asset_id: string; note: string }> {
  return del(`/episodes/${episodeId}/asset-usages/${refId}`)
}

export function previewAssetMerge(
  seriesId: string,
  sourceId: string,
  targetId: string,
): Promise<{
  source: { series_asset_id: string; canonical_name: string }
  target: { series_asset_id: string; canonical_name: string }
  affected_episode_count: number
  affected_usage_count: number
  affected_episodes: number[]
}> {
  return get(`/series/${seriesId}/asset-library/merge-preview`, {
    source_id: sourceId,
    target_id: targetId,
  })
}

export function mergeSeriesAssets(
  seriesId: string,
  payload: {
    source_id: string
    target_id: string
    expected_asset_library_version?: number | null
  },
): Promise<Record<string, unknown>> {
  return post(`/series/${seriesId}/asset-library/merge`, payload)
}

/** 连续集剧本校验优化（只读，不落库）：返回优化稿与变更清单 */
export function normalizeSeriesScript(seriesId: string, sourceText: string) {
  return post<import('@/api/projects').ScriptNormalizeResult>(
    `/series/${seriesId}/script-normalize`,
    { source_text: sourceText },
    { timeout: 180000 },
  )
}

/** 系列公共素材库：人工收录的图片快照 */
export function getSeriesLibrary(
  seriesId: string,
  params?: { asset_type?: string; keyword?: string },
) {
  return get<import('@/types/seriesV3').SeriesLibraryResponse>(
    `/series/${seriesId}/library`,
    params,
  )
}

/** 收录：把某一集资产加入公共素材库（同名同类型需改名） */
export function promoteSeriesLibraryAsset(
  seriesId: string,
  payload: { asset_id: string; name?: string | null },
) {
  return post<import('@/types/seriesV3').SeriesLibraryItem>(`/series/${seriesId}/library`, payload)
}

export function renameSeriesLibraryAsset(seriesId: string, itemId: string, name: string) {
  return patch<import('@/types/seriesV3').SeriesLibraryItem>(
    `/series/${seriesId}/library/${itemId}`,
    { name },
  )
}

/** 设置/清除公共角色音色（支持系统预设 / 参考音频克隆 / 提示词生成） */
export function setSeriesLibraryAssetVoice(
  seriesId: string,
  itemId: string,
  payload: SeriesLibraryVoicePayload | null,
) {
  return patch<import('@/types/seriesV3').SeriesLibraryItem>(
    `/series/${seriesId}/library/${itemId}/voice`,
    payload ?? { voice_library_id: null },
  )
}

/** 上传参考音频草稿：返回 token，保存音色时才转正 */
export function uploadSeriesLibraryVoiceReference(
  seriesId: string,
  itemId: string,
  file: File,
) {
  const form = new FormData()
  form.append('file', file)
  return apiClient
    .post<SeriesLibraryVoiceReferenceDraft>(
      `/series/${seriesId}/library/${itemId}/voice/reference`,
      form,
      {
        headers: { 'Content-Type': 'multipart/form-data' },
        timeout: 120000,
      },
    )
    .then((res) => res.data)
}

/** 试听克隆/提示词生成音色：提交 generate_audio 任务，轮询任务结果 */
export function previewSeriesLibraryVoice(
  seriesId: string,
  itemId: string,
  payload: SeriesLibraryVoicePreviewPayload,
) {
  return post<SeriesLibraryVoicePreviewResult>(
    `/series/${seriesId}/library/${itemId}/voice/preview`,
    payload,
    { timeout: 60000 },
  )
}

/** 一键自动生成公共库角色音色（LLM 生成提示词音色并入队试听音频任务） */
export function matchSeriesLibraryVoices(seriesId: string) {
  return post<import('@/types/seriesV3').SeriesLibraryVoiceMatchResult>(
    `/series/${seriesId}/library/voices/match`,
    {},
  )
}

export function deleteSeriesLibraryAsset(seriesId: string, itemId: string) {
  return del<{ deleted: boolean }>(`/series/${seriesId}/library/${itemId}`)
}

/** 上传替换公共素材图片（只改公共副本，不影响已引入的集） */
export function replaceSeriesLibraryAssetImage(
  seriesId: string,
  itemId: string,
  file: File,
) {
  const form = new FormData()
  form.append('file', file)
  return apiClient
    .post<import('@/types/seriesV3').SeriesLibraryItem>(
      `/series/${seriesId}/library/${itemId}/replace`,
      form,
      {
        headers: { 'Content-Type': 'multipart/form-data' },
        timeout: 300000,
      },
    )
    .then((res) => res.data)
}

/** 手动重跑某集的同名引入（幂等） */
export function importSeriesLibrary(seriesId: string, episodeId: string) {
  return post<{ imported: number; skipped: number; items: unknown[] }>(
    `/series/${seriesId}/library/import`,
    { episode_id: episodeId },
  )
}

/** 项目对应的连续集信息；普通项目返回 null */
export function getProjectSeriesContext(projectId: string) {
  return get<import('@/types/seriesV3').ProjectSeriesContext | null>(
    `/projects/${projectId}/series-context`,
  )
}

// ---------------------------------------------- 小说前置层（P6）


export function previewChapters(
  seriesId: string,
  payload: { file?: File | null; text?: string; splitRule?: string },
) {
  const form = new FormData()
  if (payload.file) form.append('file', payload.file)
  if (payload.text != null) form.append('text', payload.text)
  form.append('split_rule', payload.splitRule ?? 'auto')
  return apiClient
    .post<ChapterPreview>(`/series/${seriesId}/chapters/preview`, form, {
      headers: { 'Content-Type': 'multipart/form-data' },
      timeout: 120000,
    })
    .then((res) => res.data)
}

export function importChapters(
  seriesId: string,
  payload: {
    chapters: Array<{ title?: string | null; text: string; content_kind?: string | null; source_kind?: string | null }>
    filename?: string | null
    encoding?: string | null
    split_rule?: string | null
    raw_text?: string | null
  },
) {
  return post<ImportedChapterResult>(`/series/${seriesId}/chapters/import`, payload)
}

export function createManualChapter(
  seriesId: string,
  payload: { title?: string | null; text: string; content_kind?: string | null },
) {
  return post<NovelEpisode>(`/series/${seriesId}/chapters`, payload)
}

export function listNovelEpisodes(seriesId: string, params?: { page?: number; page_size?: number }) {
  return get<NovelEpisodePage>(`/series/${seriesId}/episodes`, params)
}

export function patchEpisodeChapter(
  episodeId: string,
  payload: { title?: string | null; text?: string | null },
) {
  return patch<ChapterPatchResult>(`/episodes/${episodeId}/chapter`, payload)
}

export function extractSeriesEntities(seriesId: string, episodeIds?: string[] | null) {
  return post<JobSubmitResult>(`/series/${seriesId}/entities/extract`, {
    episode_ids: episodeIds ?? null,
  })
}

export function listSeriesEntities(
  seriesId: string,
  params?: { type?: string; status?: string },
) {
  return get<EntitiesResponse>(`/series/${seriesId}/entities`, params)
}

export function updateSeriesEntity(
  seriesId: string,
  entityId: string,
  payload: {
    canonical_name?: string | null
    aliases?: string[] | null
    appearance?: string | null
    description?: string | null
  },
) {
  return patch<{ entity: SeriesEntityItem; stale_affected: string[]; stale_analyzed: string[] }>(
    `/series/${seriesId}/entities/${entityId}`,
    payload,
  )
}

export function decideEntityMerges(
  seriesId: string,
  decisions: Array<{ pair: [string, string]; decision: string }>,
) {
  return post<EntitiesResponse & { results: Array<Record<string, unknown>> }>(
    `/series/${seriesId}/entities/merge-decisions`,
    decisions,
  )
}

export function undoEntityMerge(seriesId: string, mergeId: string) {
  return post<EntitiesResponse>(`/series/${seriesId}/entities/merges/${mergeId}/undo`, {})
}

export function confirmSeriesEntities(seriesId: string) {
  return post<EntitiesResponse & { confirmed: number; book_summary: string }>(
    `/series/${seriesId}/entities/confirm`,
    {},
  )
}

export function updateSeriesTargets(seriesId: string, payload: SeriesTargetsPayload) {
  return patch<Record<string, unknown>>(`/series/${seriesId}/settings/targets`, payload)
}

export function generateSeriesScripts(seriesId: string, episodeIds?: string[] | null) {
  return post<JobSubmitResult>(`/series/${seriesId}/scripts/generate`, {
    episode_ids: episodeIds ?? null,
  })
}

export function saveSeriesScriptDraft(episodeId: string, content: string) {
  return put<{
    episode_id: string
    generation_status: string
    generation_round: number
    report: Record<string, unknown> | null
    draft: Record<string, unknown>
    generation: EpisodeGeneration
  }>(`/episodes/${episodeId}/script-draft`, { content })
}

export function getEpisodeGeneration(episodeId: string) {
  return get<EpisodeGeneration>(`/episodes/${episodeId}/generation`)
}

export function confirmSeriesScripts(seriesId: string, episodeIds?: string[] | null) {
  return post<ScriptConfirmBatchResult>(`/series/${seriesId}/scripts/confirm`, {
    episode_ids: episodeIds ?? null,
  })
}

export function batchAnalyzeSeries(seriesId: string, episodeIds?: string[] | null) {
  return post<JobSubmitResult>(`/series/${seriesId}/analysis/batch`, {
    episode_ids: episodeIds ?? null,
  })
}

export function renderSeriesAssets(
  seriesId: string,
  payload: { series_asset_ids?: string[] },
) {
  return post<JobSubmitResult>(`/series/${seriesId}/assets/render`, payload)
}

export function approveSeriesAsset(seriesId: string, targetId: string, version?: number | null) {
  return post<{
    approved_version: number
    library_item_id: string
    affected_episodes: Array<Record<string, unknown>>
    entity: SeriesEntityItem | null
  }>(`/series/${seriesId}/asset-library/${targetId}/approve`, {
    version: version ?? null,
  })
}

export function syncSeriesRefs(seriesId: string, episodeIds?: string[] | null) {
  return post<JobSubmitResult>(`/series/${seriesId}/episodes/sync-refs`, {
    episode_ids: episodeIds ?? null,
  })
}

export function getSeriesJob(seriesId: string, jobId: string) {
  return get<BatchJobPayload>(`/series/${seriesId}/jobs/${jobId}`)
}

export function retrySeriesJobFailed(seriesId: string, jobId: string) {
  return post<BatchJobPayload & { source_job_id: string; retried: number }>(
    `/series/${seriesId}/jobs/${jobId}/retry-failed`,
    {},
  )
}

export function cancelSeriesJob(seriesId: string, jobId: string) {
  return post<BatchJobPayload>(`/series/${seriesId}/jobs/${jobId}/cancel`, {})
}

/** 连续集最终成片总览：各集最新已完成导出、在途/失败角标与未生成占位 */
export function getSeriesFinalVideos(seriesId: string) {
  return get<FinalVideosResponse>(`/series/${seriesId}/final-videos`)
}

/** 批量合成并导出预检：返回将处理的集与跳过的集及原因 */
export function getSeriesFinalVideosBatchPlan(seriesId: string) {
  return get<FinalVideosBatchPlan>(`/series/${seriesId}/final-videos/batch-plan`)
}

/** 批量合成并导出：逐集串行执行合成→导出 */
export function batchComposeSeriesFinalVideos(seriesId: string) {
  return post<JobSubmitResult>(`/series/${seriesId}/final-videos/batch-compose`, {})
}

/** 整部成片打包 zip 下载地址（含部署基路径） */
export function seriesFinalVideosDownloadAllUrl(seriesId: string) {
  return apiUrl(`/series/${seriesId}/final-videos/download-all`)
}

export function listImportBatches(seriesId: string) {
  return get<{ items: ImportBatchItem[] }>('/series/' + seriesId + '/chapters/batches')
}
