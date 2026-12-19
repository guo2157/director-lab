/** 系列 V3 类型：与后端 app/api/v1/series_v3.py 契约一致 */
import type { Asset } from './asset'

/** 剧本来源 */
export type ScriptSourceKind = 'user_provided' | 'legacy_ai_generated' | 'legacy_import' | 'unknown'

/** 单集剧情分析状态 */
export type NarrativeStatus =
  | 'not_submitted'
  | 'received'
  | 'analyzing'
  | 'analysis_review'
  | 'confirmed'
  | 'failed'
  | 'stale'

/** 系列知识（世界观/人物档案）状态 */
export type KnowledgeStatus =
  | 'knowledge_not_started'
  | 'knowledge_extracting'
  | 'knowledge_review'
  | 'knowledge_provisional'
  | 'knowledge_confirmed'
  | 'knowledge_failed'
  | 'knowledge_stale'

/** 制作解析状态（由 Project/ParseVersion 派生，不落库） */
export type ProjectParseStatus = 'not_started' | 'analyzing' | 'review' | 'confirmed' | 'failed'

/** 连续性状态（含 provisional / needs_recheck） */
export type ContinuityStatus =
  | 'not_checked'
  | 'checking'
  | 'consistent'
  | 'warning'
  | 'conflict'
  | 'needs_review'
  | 'provisional'
  | 'needs_recheck'

/** 工作台单集视图：两条独立状态 + 三类确认就绪度 */
export interface EpisodeWorkspaceItem {
  episode_id: string
  series_id: string
  episode_number: number
  title: string | null
  synopsis: string | null
  project_id: string | null
  project_episode_no: number | null
  /** 剧集卡封面：来自该集绑定项目的现有资产，可能为空 */
  cover_url?: string | null
  script_status: string
  production_status: string
  continuity_status: ContinuityStatus
  narrative_status: NarrativeStatus
  knowledge_status: KnowledgeStatus
  project_parse_status: ProjectParseStatus
  /** 分析中时服务端给出的已用时（秒），用于前端本地每秒续算 */
  analysis_elapsed_seconds?: number | null
  /** 当前解析版本 id（确认解析时使用） */
  project_parse_version_id?: string | null
  narrative_confirmed: boolean
  knowledge_confirmed: boolean
  pending_knowledge_proposals: number
  series_script_version_id: string | null
  content_hash: string | null
  analysis_status: string | null
  knowledge_proposal_id: string | null
  knowledge_is_provisional: boolean
  /** V5：本集待审核资产匹配提案数（不等于已确认公共资产数） */
  pending_asset_proposals?: number
  updated_at: string
}

export interface RecommendedAction {
  type:
    | 'submit_script'
    | 'analyze_episode'
    | 'review_episode_analysis'
    | 'confirm_episode_narrative'
    | 'retry_analysis'
    | 'start_production'
    | 'none'
  episode_id?: string
  episode_number?: number
  label: string
}

export interface AttentionItem {
  kind: string
  episode_id: string
  episode_number: number
  label: string
  severity: 'error' | 'warning' | 'info'
}

export interface KnowledgeSummary {
  bible_version_id: string | null
  bible_version: number
  schema_version: string | null
  worldbuilding_dimensions: number
  character_count: number
  character_names: string[]
  pending_proposals: number
  status: string
}

export interface AssetReadiness {
  /** 基线资产门是否已通过：通过后永久为 true，不再被增量实体阻塞 */
  gate_passed: boolean
  /** 基线 active 实体总数（不含 archived / merged 与增量实体） */
  total: number
  /** 基线已确认实体数 */
  confirmed: number
  /** 基线已审核存入公共资产库的实体数 */
  approved: number
  /** 基线已出图候选但尚未存入公共资产库的实体数（含已入库实体的新候选） */
  pending_approval: number
  /** 基线还没出图（无候选也无已入库图）的实体数 */
  unrendered: number
  /** 待确认合并候选数 */
  pending_merges: number
  /** 基线实体表是否已确认且没有待确认合并 */
  entities_confirmed: boolean
  /** 是否可以进入分析与制作：基线门已通过永远为 true */
  ready: boolean
  baseline_total: number
  baseline_confirmed: number
  baseline_approved: number
  baseline_pending_approval: number
  baseline_unrendered: number
  /** 基线门通过后新增的 active 增量实体数 */
  incremental_total: number
  /** 增量实体中尚未审核入库的数量（非阻塞展示） */
  incremental_pending: number
}

export interface WorkspaceSummary {
  series_id: string
  series_name: string
  series_status: 'active' | 'archived'
  description: string | null
  genre: string | null
  style: string | null
  next_episode_number: number
  state_version: number
  /** 系列公共资产库版本（乐观锁），与剧情/知识版本独立 */
  asset_library_version?: number
  /** 已确认公共资产计数；提案数单独统计，不混入 */
  shared_asset_counts?: {
    characters: number
    scenes: number
    props: number
    pending_proposals: number
  }
  /** 公共资产出图（实体表 + 出图入库）就绪度（进入分析与制作的必须环节） */
  asset_readiness?: AssetReadiness
  episode_counts: Record<string, number>
  episodes: EpisodeWorkspaceItem[]
  knowledge: KnowledgeSummary
  recommended_action: RecommendedAction
  attention_items: AttentionItem[]
  active_production_jobs: Array<{
    episode_id: string
    episode_number: number
    production_status: string
    project_id: string | null
  }>
  updated_at: string
}

/** 提交用户剧本的返回 */
export interface UserScriptSubmitResult {
  episode_id: string
  series_id: string
  episode_number: number
  series_script_version_id: string
  series_script_version: number
  project_id: string | null
  project_script_version_id: string | null
  content_hash: string
  project_content_hash: string | null
  source_kind: ScriptSourceKind
  analysis_status: string
  narrative_status: NarrativeStatus
  script_status: string
  reused: boolean
}

/** 保存前输入预算预检（只读，不落库） */
export interface ScriptPrecheckResult {
  series_id: string
  start_episode_number: number
  end_episode_number: number
  ok: boolean
  code: string | null
  message: string
  chars: number
  estimated_tokens: number
  /** 当前模型输入预算（0 表示未配置窗口，不做预检） */
  budget: number
  needs_split: boolean
  can_auto_split: boolean
  segment_count: number
  segments: Array<{
    index: number
    chars: number
    estimated_tokens: number
    title_hint: string
    preview: string
  }>
  blockers: string[]
  note: string
}

/** 自动拆分落库结果 */
export interface ScriptSplitSubmitResult {
  series_id: string
  split: boolean
  /** 拆分批次 id：可据此回溯整段原文与各集对应关系 */
  split_id: string
  segment_count: number
  start_episode_number: number
  end_episode_number: number
  episodes: Array<UserScriptSubmitResult & { split_index: number }>
  first_episode_id: string
  note: string
}

export interface CurrentScript {
  exists: boolean
  episode_id: string
  episode_number: number
  series_script_version_id?: string
  version?: number
  content?: string
  content_hash?: string
  source_kind?: ScriptSourceKind
  analysis_status?: string
  status?: string
  created_at?: string
  project_id?: string | null
  project_script_version_id?: string | null
  project_content_hash?: string | null
  hash_consistent?: boolean
  narrative_status: NarrativeStatus
  knowledge_status: KnowledgeStatus
}

/** 知识提案字段级证据 */
export interface KnowledgeEvidence {
  episode_id: string
  series_script_version_id: string
  quote: string
  located: boolean
}

export interface WorldbuildingProposal {
  proposal_id: string
  field_path: string
  change_type: 'add' | 'update' | 'conflict'
  proposed_value: string
  certainty: 'explicit' | 'inferred' | 'unknown'
  confidence_level: 'high' | 'medium' | 'low'
  evidence_refs: KnowledgeEvidence[]
  claim_source: string | null
}

export interface CharacterProposal {
  proposal_id: string
  character_id: string | null
  match_candidate_id: string | null
  canonical_name: string
  aliases: string[]
  identity: string | null
  role_candidate: string
  appearance_baseline: string | null
  costume_variants: string[]
  personality: string[]
  goals_and_motivation: string[]
  relationships: Array<{
    target: string
    target_character_id: string | null
    relation: string | null
    description: string | null
    certainty: string
  }>
  affiliations: string[]
  abilities_and_limits: string[]
  certainty: 'explicit' | 'inferred' | 'unknown'
  confidence_level: 'high' | 'medium' | 'low'
  evidence_refs: KnowledgeEvidence[]
  is_new: boolean
}

export interface KnowledgeProposal {
  proposal_id: string
  episode_id: string
  series_id: string
  series_script_version_id: string
  content_hash: string | null
  base_bible_version_id: string | null
  schema_version: string
  status: 'proposed' | 'confirmed' | 'rejected' | 'conflict' | 'superseded'
  is_provisional: boolean
  summary: string | null
  created_at: string
  decided_at: string | null
  decision_note: string | null
  committed_bible_version_id: string | null
  worldbuilding_proposals: WorldbuildingProposal[]
  character_proposals: CharacterProposal[]
  counts: { worldbuilding: number; characters: number; total: number }
}

/** 单集分析结果（三路之一：剧情） */
export interface NarrativeAnalysis {
  schema_version: string
  script_version_id: string
  content_hash: string | null
  episode_id: string
  episode_number: number
  synopsis: string | null
  scenes: Array<Record<string, unknown>>
  characters: Array<Record<string, unknown>>
  props: Array<Record<string, unknown>>
  events: Array<{
    event_key: string
    event_type: string
    title: string
    description: string | null
    importance: number
    fact_status: string
    source_text: string | null
    evidence_located: boolean
    involved_asset_names: string[]
  }>
  plot_thread_updates: Array<{ title: string; action: string; note: string | null }>
  /** AI 自行判定的歧义：resolution/basis 为判定结果，不要求用户确认 */
  ambiguities: Array<{
    kind: string
    detail: string
    resolution?: string
    basis?: string | null
  }>
  produces_script: false
  analyzed_at: string
  model: string | null
}

export interface ContinuityResult {
  status: ContinuityStatus
  provisional?: boolean
  blocked_by_episodes?: Array<{
    episode_id: string
    episode_number: number
    script_status: string
  }>
  issues: Array<{
    severity: string
    type: string
    message: string
    asset_id: string | null
    source_event_ids: string[]
    suggestion: string | null
  }>
}

export interface EpisodeAnalysisView {
  episode: EpisodeWorkspaceItem
  series_state_version: number
  analysis: {
    series_script_version_id: string
    script_version: number
    content_hash: string | null
    analysis_status: string
    narrative: NarrativeAnalysis | null
    events: NarrativeAnalysis['events']
    state_changes: Record<string, unknown>
    plot_thread_updates: Array<{ title: string; action: string; note: string | null }>
    continuity: ContinuityResult | null
    script_status: string
  } | null
  knowledge_proposals: KnowledgeProposal[]
  readiness: {
    project_parse: { status: ProjectParseStatus; ready: boolean; blockers: string[] }
    narrative: {
      status: NarrativeStatus
      ready: boolean
      confirmed: boolean
      blockers: string[]
    }
    knowledge: {
      status: KnowledgeStatus
      ready: boolean
      confirmed: boolean
      blockers: string[]
      is_provisional: boolean
    }
  }
}

export interface AnalysisStartResult {
  episode_id: string
  series_id: string
  task_id: string
  series_script_version_id: string
  content_hash: string
  project_script_version_id: string
  jobs: Record<string, string>
  reused: Record<string, boolean>
  stages: string[]
  status: string
}

/** 系列资料（正式世界观 + 人物档案） */
export interface SeriesKnowledgeView {
  series_id: string
  series_name: string
  bible_version_id: string | null
  bible_version: number
  schema_version: string | null
  based_on_version_id: string | null
  change_summary: string | null
  worldbuilding: Record<string, unknown>
  character_profiles: Array<Record<string, unknown>>
  summary: KnowledgeSummary
  versions: Array<{
    id: string
    version: number
    is_active: boolean
    change_summary: string | null
    created_at: string
    created_by: string | null
    schema_version: string | null
    source_proposal_id: string | null
  }>
  pending_proposals: Array<{
    proposal_id: string
    episode_id: string
    status: string
    is_provisional: boolean
    summary: string | null
    counts: { worldbuilding: number; characters: number; total: number } | null
    created_at: string
  }>
  dimensions: string[]
}

/* ================= V5：系列公共资产库 ================= */

/** 资产匹配动作（动作不是状态，需与 status 分开） */
export type AssetProposalAction =
  | 'reuse_existing'
  | 'add_variant'
  | 'create_shared'
  | 'keep_episode_local'
  | 'unresolved'
  | 'ignore'

export type AssetProposalStatus = 'proposed' | 'confirmed' | 'rejected' | 'stale' | 'superseded'

export type AssetLifecycleStatus = 'active' | 'archived' | 'merged'

export type AssetVariantType =
  | 'outfit'
  | 'age'
  | 'form'
  | 'environment'
  | 'condition'
  | 'lighting'
  | 'weather'

export interface AssetEvidence {
  quote: string
  located: boolean
}

export interface AssetProposalTarget {
  series_asset_id: string
  canonical_name: string
  asset_type?: string
  lifecycle_status?: string
}

export interface AssetProposal {
  proposal_id: string
  episode_id: string
  series_id: string
  series_script_version_id: string
  content_hash: string | null
  base_asset_library_version: number
  base_bible_version_id: string | null
  schema_version: string
  candidate_type: 'character' | 'scene' | 'prop'
  candidate_name: string
  candidate_payload: Record<string, unknown>
  proposed_action: AssetProposalAction
  confidence: 'high' | 'medium' | 'low'
  reason: string | null
  evidence_refs: AssetEvidence[]
  status: AssetProposalStatus
  reviewed_at: string | null
  decision_payload: Record<string, unknown> | null
  target: AssetProposalTarget | null
  candidate_targets: Array<{ series_asset_id: string; canonical_name: string }>
  allowed_actions: string[]
  created_at: string
}

export interface AssetMatchingState {
  status: 'not_started' | 'review' | 'confirmed' | 'stale' | 'failed'
  asset_library_version: number
  base_asset_library_version: number | null
  total: number
  pending: number
  confirmed: number
  stale: number
  action_counts: Record<AssetProposalAction, number>
  script_version_id: string | null
  content_hash: string | null
}

export interface AssetProposalListResponse {
  episode_id: string
  series_id: string
  matching: AssetMatchingState
  proposals: AssetProposal[]
}

export interface GenerateAssetProposalsResponse {
  episode_id: string
  generated: number
  updated: number
  superseded: number
  asset_library_version: number
  base_bible_version_id?: string | null
  matching?: AssetMatchingState
  note: string
}

export interface SeriesAssetItem {
  series_asset_id: string
  series_id: string
  asset_type: 'character' | 'scene' | 'prop'
  canonical_name: string
  aliases: string[]
  description: string | null
  lifecycle_status: AssetLifecycleStatus
  merged_into_id: string | null
  first_episode_id: string | null
  last_seen_episode_id: string | null
  canonical_asset_id: string | null
  canonical_asset_version: number | null
  canonical_asset: {
    asset_id: string
    name: string
    version: number
    file_url: string
    has_file: boolean
  } | null
  episode_count: number
  created_at: string
  updated_at: string | null
}

export interface SeriesAssetLibraryResponse {
  series_id: string
  series_name: string
  asset_library_version: number
  total: number
  page: number
  page_size: number
  items: SeriesAssetItem[]
}

export interface AssetUsage {
  ref_id: string
  episode_id: string
  episode_number: number
  episode_title: string | null
  asset_id: string
  asset_name: string
  asset_version: number
  current_version: number
  version_drift: boolean
  usage_type: string
  source: string | null
  via: 'local_reference' | 'direct'
}

export interface SeriesAssetDetail extends SeriesAssetItem {
  usages: AssetUsage[]
  asset_library_version: number
}

export interface AssetReviewSummary {
  series_id: string
  asset_library_version: number
  pending_total: number
  by_action: Record<AssetProposalAction, number>
  by_type: Record<'character' | 'scene' | 'prop', number>
  by_episode: Array<{ episode_id: string; pending: number }>
  status: 'review' | 'clear'
}

/** 公共角色音色来源：系统预设 / 参考音频克隆 / 提示词生成 */
export type SeriesLibraryVoiceMode = 'preset' | 'clone' | 'design'

export interface SeriesLibraryVoice {
  mode: SeriesLibraryVoiceMode
  voice_library_id: string | null
  voice_id: string
  voice_name: string
  language: string | null
  design_prompt: string | null
  seed: number | null
  reference_text: string | null
  reference_duration_ms: number | null
  reference_audio_url: string | null
  /** 自动生成的试听台词与已保存试听音频 */
  audition_text?: string | null
  audition_audio_url?: string | null
}

export interface SeriesLibraryVoicePayload {
  mode?: SeriesLibraryVoiceMode | null
  voice_library_id?: string | null
  voice_name?: string | null
  language?: string | null
  design_prompt?: string | null
  seed?: number | null
  reference_audio_token?: string | null
  reference_text?: string | null
}

/** 参考音频草稿上传结果（保存音色时才转正） */
export interface SeriesLibraryVoiceReferenceDraft {
  token: string
  original_name: string
  size: number
  duration_ms: number
}

export interface SeriesLibraryVoicePreviewPayload {
  mode: 'clone' | 'design'
  text?: string | null
  language?: string | null
  design_prompt?: string | null
  seed?: number | null
  reference_audio_token?: string | null
  reference_text?: string | null
}

export interface SeriesLibraryVoicePreviewResult {
  job_id: string
  status: string
  mode: string
  workflow_id: string
}

/** 公共库角色一键自动生成音色结果：音色快照已保存，试听音频由任务异步生成 */
/** 公共库音色试听任务状态（由后端按最近任务聚合，刷新页面后可恢复） */
export type SeriesLibraryVoiceGenerationStatus =
  | 'queued'
  | 'running'
  | 'succeeded'
  | 'failed'
  | 'cancelled'

export interface SeriesLibraryVoiceGeneration {
  status: SeriesLibraryVoiceGenerationStatus
  job_id: string
  batch_id?: string | null
  /** 失败时的任务错误摘要 */
  error?: string | null
}

/** 一键自动生成音色批次的整体进度 */
export interface SeriesLibraryVoiceMatchBatch {
  batch_id: string
  total: number
  done: number
  succeeded: number
  failed: number
  running: number
  queued: number
  active: boolean
}

export interface SeriesLibraryVoiceMatchResult {
  matched: Array<{
    item_id: string
    name: string
    voice_mode: 'design'
    voice_id: string
    voice_name: string
    language: string
    design_prompt: string
    seed: number
    audition_text: string
    job_id: string
  }>
  skipped: Array<{ item_id: string; name: string; reason: string }>
  /** item_id → 试听音频生成任务 id */
  jobs: Record<string, string>
  total: number
  batch_id?: string | null
}

/** 系列公共素材库条目（人工收录的图片快照，引入后独立） */
export interface SeriesLibraryItem {
  id: string
  series_id: string
  asset_type: 'character' | 'scene' | 'prop'
  name: string
  file_path: string
  thumb_path: string | null
  file_url: string
  thumb_url: string
  /** 角色音色快照（系列级统一配置，仅 character 有） */
  voice?: SeriesLibraryVoice | null
  /** 音色/试听生成任务当前状态（仅提示词生成音色） */
  voice_generation?: SeriesLibraryVoiceGeneration | null
  source_episode_id: string | null
  source_asset_id: string | null
  /** 源资产（存在时可原位替换/重新生成） */
  source_asset?: Asset | null
  created_at: string
}

export interface SeriesLibraryResponse {
  series_id: string
  items: SeriesLibraryItem[]
  total: number
  /** 最近一次一键生成音色批次的整体进度（无批次时为 null） */
  voice_match_batch?: SeriesLibraryVoiceMatchBatch | null
}

/** 连续集内相邻剧集的导航信息 */
export interface ProjectSeriesEpisodeLink {
  episode_id: string
  episode_number: number
  episode_title: string | null
  project_id: string | null
}

/** 项目对应的连续集上下文（普通项目为 null） */
export interface ProjectSeriesContext {
  series_id: string
  series_name: string | null
  episode_id: string
  episode_number: number
  episode_title: string | null
  total_episodes: number
  prev_episode: ProjectSeriesEpisodeLink | null
  next_episode: ProjectSeriesEpisodeLink | null
}

// ---------------------------------------------- 小说前置层（P6）

export type ChapterSourceKind = 'import' | 'manual' | 'legacy_script'
export type ChapterContentKind = 'novel' | 'outline' | 'script'
export type GenerationStatus =
  | 'not_started'
  | 'generating'
  | 'checking'
  | 'passed'
  | 'failed'
  | 'confirmed'
  | 'skipped'

export interface ChapterWarning {
  code: string
  message: string
  suggested_segments?: number
  count?: number
}

export interface ChapterPreviewItem {
  index: number
  title: string
  number: number | null
  heading?: string
  text: string
  char_count: number
  start_offset: number
  end_offset: number
  confidence: 'high' | 'medium' | 'low' | string
  suggest_merge: boolean
  over_budget: boolean
  suggested_segments: number
  warnings: ChapterWarning[]
}

export interface ChapterPreview {
  split_rule: string
  total_chars: number
  chapter_count: number
  chapters: ChapterPreviewItem[]
  warnings: ChapterWarning[]
  cleaning_log: Record<string, number>
  encoding: string | null
  filename: string | null
}

/** 剧集章节信息（/series/{id}/episodes 返回的 EpisodeOut 子集） */
export interface NovelEpisode {
  id: string
  series_id: string
  project_id: string | null
  episode_number: number
  title: string | null
  chapter_title: string | null
  chapter_text: string | null
  chapter_hash: string | null
  chapter_summary: string | null
  source_kind: ChapterSourceKind
  content_kind: ChapterContentKind | null
  generation_status: GenerationStatus
  generation_round: number
  generation_report: ScriptCheckReport | null
  is_stale: boolean
  stale_reason: string | null
  import_batch_id: string | null
  script_status: string
  narrative_status: string
  entity_extraction?: Record<string, unknown> | null
  created_at: string
  updated_at: string
}

export interface NovelEpisodePage {
  items: NovelEpisode[]
  total: number
  page: number
  page_size: number
}

export interface ImportedChapterResult {
  batch_id: string
  episodes: NovelEpisode[]
}

export interface ChapterPatchResult extends NovelEpisode {
  stale_affected: string[]
}

export interface ScriptCheckIssue {
  id: string
  rule: string
  severity: 'error' | 'warning' | string
  scene?: string
  evidence: string
  expected: string
  fix_hint: string
  used_alias?: string
  standard_name?: string
  unknown_name?: string
  suggested_segments?: number
  est_seconds?: number
  est_shots?: number
}

export interface BudgetReport {
  budget_tokens: number
  effective_window: number
  source: string
  estimated_tokens: number
  estimated_tokens_before_trims: number
  trims: Array<{ step: string; detail: string }>
  over_budget: boolean
  suggested_segments: number
  chapter_chars: number
  entity_count: number
  summary_count: number
}

export interface ScriptCheckReport {
  passed: boolean
  round: number
  issues: ScriptCheckIssue[]
  warnings: ScriptCheckIssue[]
  stats: Record<string, number>
  new_entity_candidates?: Array<{ name: string; asset_type: string; evidence: string }>
  evaluate_ref?: Record<string, unknown> | null
  budget_report?: BudgetReport | null
  stop_reason?: string
}

export interface ScriptDraftPayload {
  id: string
  round: number
  kind: 'adapt' | 'normalize' | 'manual' | 'upload' | string
  content: string | null
  content_hash: string | null
  check_report: ScriptCheckReport | null
  created_at: string
}

export interface EpisodeGeneration {
  episode_id: string
  episode_number: number
  chapter_title: string | null
  content_kind: ChapterContentKind | null
  generation_status: GenerationStatus
  generation_round: number
  is_stale: boolean
  stale_reason: string | null
  report: ScriptCheckReport | null
  budget_report: BudgetReport | null
  drafts: ScriptDraftPayload[]
}

export interface EpisodeRefStatus {
  episode_id: string
  episode_number: number
  snapshot_version: number
  approved_version: number | null
  has_new_version: boolean
}

export interface SeriesEntityItem {
  id: string
  series_id: string
  asset_type: 'character' | 'scene' | 'prop'
  canonical_name: string
  aliases: string[]
  appearance: string | null
  description: string | null
  entity_status: 'draft' | 'confirmed' | 'merged' | 'archived'
  lifecycle_status: string
  source_chapters: number[]
  approved_asset_version: number | null
  merged_into_id: string | null
  asset_id: string | null
  canonical_asset_id: string | null
  canonical_asset_version?: number | null
  render_status?: 'queued' | 'rendering' | null
  episode_refs?: EpisodeRefStatus[]
  created_at: string | null
  updated_at: string | null
}

export interface PendingMergeItem {
  id: string
  kind: string
  status: string
  verdict: string | null
  reason: string | null
  entity_a: SeriesEntityItem
  entity_b: SeriesEntityItem
}

export interface ExactMergeItem {
  id: string
  entity_a_id: string
  entity_b_id: string
  reason: string | null
  status: string
}

export interface EntitiesResponse {
  series_id: string
  items: SeriesEntityItem[]
  pending_merges: PendingMergeItem[]
  exact_merges: ExactMergeItem[]
  total: number
}

export interface SeriesTargetsPayload {
  target_episode_seconds?: number
  target_shots_min?: number
  target_shots_max?: number
  gen_concurrency?: number
}

export interface BatchJobItem {
  item_id?: string
  kind?: string
  episode_id?: string
  episode_number?: number
  title?: string | null
  series_asset_id?: string
  status: 'pending' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'skipped' | string
  /** 编排型批处理的当前阶段（如合成中 composing / 导出中 exporting） */
  stage?: string
  reason?: string
  error?: string
  issues?: ScriptCheckIssue[]
  output?: Record<string, unknown>
}

export interface BatchJobPayload {
  id: string
  series_id: string | null
  job_type: string
  status: string
  error_code: string | null
  error_msg: string | null
  progress: {
    total: number
    succeeded: number
    failed: number
    skipped: number
    cancelled: number
    running: number
    pending: number
  }
  items: BatchJobItem[]
  failed: Array<{ item_id?: string; episode_id?: string; series_asset_id?: string; error?: string }>
  result: Record<string, unknown>
  created_at: string | null
  started_at: string | null
  finished_at: string | null
}

export interface JobSubmitResult {
  job_id: string | null
  status: string
  episode_count?: number
  item_count?: number
  skipped?: number
  queued?: boolean
}

export interface ScriptConfirmBatchResult {
  series_id: string
  updated: Array<Record<string, unknown>>
  skipped: Array<Record<string, unknown>>
}

export interface ImportBatchItem {
  id: string
  series_id: string
  filename: string | null
  raw_text_path: string | null
  encoding: string | null
  split_rule: string | null
  chapter_count: number
  status: string
  created_at: string
}

/* ================= 最终成片 ================= */

export interface FinalVideoExport {
  export_id: string
  composition_id: string
  file_name: string | null
  size: number | null
  duration: number | null
  created_at: string | null
  download_url: string
  preview_url: string | null
}

export type FinalVideoStatus = 'ready' | 'missing' | 'composing' | 'exporting' | 'failed'

export interface FinalVideoItem {
  episode_id: string
  episode_number: number
  title: string | null
  project_id: string | null
  project_episode_no: number | null
  status: FinalVideoStatus
  /** 已出片但最新一次合成/导出仍在途或失败时的角标 */
  badge?: 'composing' | 'exporting' | 'failed' | null
  error?: string | null
  export: FinalVideoExport | null
}

export interface FinalVideosResponse {
  series_id: string
  series_name: string
  aspect_ratio: string
  total: number
  ready_count: number
  items: FinalVideoItem[]
}

export interface FinalVideosBatchPlanItem {
  episode_id: string
  episode_number: number
  title: string | null
  action: 'process' | 'skip'
  reason: string | null
}

export interface FinalVideosBatchPlan {
  series_id: string
  items: FinalVideosBatchPlanItem[]
  process_count: number
  skip_count: number
}
