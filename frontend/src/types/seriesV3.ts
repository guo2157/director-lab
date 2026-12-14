/** 系列 V3 类型：与后端 app/api/v1/series_v3.py 契约一致 */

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
  script_status: string
  production_status: string
  continuity_status: ContinuityStatus
  narrative_status: NarrativeStatus
  knowledge_status: KnowledgeStatus
  project_parse_status: ProjectParseStatus
  narrative_confirmed: boolean
  knowledge_confirmed: boolean
  pending_knowledge_proposals: number
  series_script_version_id: string | null
  content_hash: string | null
  analysis_status: string | null
  knowledge_proposal_id: string | null
  knowledge_is_provisional: boolean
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

export interface WorkspaceSummary {
  series_id: string
  series_name: string
  series_status: 'active' | 'archived'
  description: string | null
  genre: string | null
  style: string | null
  next_episode_number: number
  state_version: number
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
  ambiguities: Array<{ kind: string; detail: string; candidates: string[] }>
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
