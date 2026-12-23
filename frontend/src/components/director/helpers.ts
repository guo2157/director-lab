/**
 * 导演台展示层辅助函数：从 assistant 消息 payload 中提取可展示的真实执行数据。
 *
 * 只做纯读取与格式化，不含请求逻辑；主视图与子组件共用，避免同一份 payload
 * 解析规则在两处漂移。
 */
import type { AgentMessage } from '@/api/agent'
import type { TaskCardData } from '@/api/tasks'

/** 时间戳展示：月-日 时:分（不显示秒，避免元信息行抖动） */
export function fmtTime(iso: string | null | undefined): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getMonth() + 1}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

/** 对话正文角色（FX1）：tool_event / approval 是审计行，不渲染为气泡 */
export const CHAT_MESSAGE_ROLES = ['user', 'assistant'] as const

/** 是否对话正文消息（非审计行） */
export function isChatMessage(m: Pick<AgentMessage, 'role'>): boolean {
  return (CHAT_MESSAGE_ROLES as readonly string[]).includes(m.role)
}

/**
 * 过滤出对话正文消息。
 * 后端同一会话会写 tool_event / approval 审计行（每轮 5-7 条，无正文），
 * 直接渲染会出现标签为 tool_event / approval 的空气泡。
 */
export function chatMessages(list: AgentMessage[]): AgentMessage[] {
  return list.filter(isChatMessage)
}

/** 气泡内可展示的资产引用（由后端 assistant payload.asset_refs 提供） */
export interface AssetRef {
  asset_id: string
  asset_type: string
  name: string
  has_thumb?: boolean
  validity?: string
}

export function assetRefsOf(m: AgentMessage): AssetRef[] {
  const p = m.payload as { asset_refs?: AssetRef[] } | null
  return Array.isArray(p?.asset_refs) ? (p.asset_refs as AssetRef[]) : []
}

/** 视频类资产无法用 img 直出，降级为链接卡片 */
export function isImageAsset(t: string): boolean {
  return !['clip', 'video'].includes(t)
}

/** 消息 payload 中的任务卡片（覆盖 parse/generate/compose/export） */
export function taskCardOf(m: AgentMessage): TaskCardData | null {
  return taskCardsOf(m)[0] ?? null
}

/** 一条消息可携带多张任务卡片（批量生成：每个资产一个任务） */
export function taskCardsOf(m: AgentMessage): TaskCardData[] {
  if (m.role !== 'assistant') return []
  const p = m.payload as { task_card?: TaskCardData; task_cards?: TaskCardData[] } | null
  const cards: TaskCardData[] = []
  if (p?.task_card?.task_id) cards.push(p.task_card)
  for (const card of p?.task_cards ?? []) {
    if (card?.task_id) cards.push(card)
  }
  return cards
}

/** 会话产物类型：资产图 / 分镜图 / 分镜视频 / 合成成片 / 导出成片 / 歌曲 / MV 关键帧 / MV 成片 */
export type ArtifactKind =
  | 'asset'
  | 'keyframe'
  | 'clip'
  | 'compose'
  | 'export'
  | 'music_song'
  | 'mv_assets'
  | 'mv_keyframes'
  | 'mv_output'

/** MV 形象资产（角色定妆 / 场景基准 / 道具锚定，后端 build_mv_assets_artifact 写入） */
export interface MvAssetItem {
  asset_id: string
  asset_type: string
  name: string
  image_url: string
}

/** MV 分段关键帧（后端 build_mv_keyframes_artifact 写入的真实生成结果） */
export interface MvKeyframeItem {
  segment_id: string
  seq: number
  description?: string | null
  keyframe_url: string
}

/** 会话产物（后端 assistant payload.artifacts，真实生成结果，不由 LLM 编造） */
export interface ArtifactItem {
  kind: ArtifactKind
  /** 音乐产物不属于任何项目，后端固定传空 */
  project_id?: string | null
  name: string
  /** 音乐产物：音乐任务 ID（播放 / 重生成 / 做成 MV 的定位依据） */
  ref_id?: string | null
  phase?: string | null
  title?: string | null
  style?: string | null
  duration_ms?: number | null
  audio_url?: string | null
  waveform_url?: string | null
  asset_id?: string | null
  asset_type?: string | null
  shot_id?: string | null
  composition_id?: string | null
  export_id?: string | null
  episode?: number | null
  version?: number
  review_status?: string | null
  duration?: number | null
  size?: number | null
  thumb_url?: string | null
  playback_url?: string | null
  download_url?: string | null
  /** MV 关键帧产物：分段关键帧列表（后端写入，前端只渲染不推断） */
  items?: MvKeyframeItem[] | MvAssetItem[] | null
  /** MV 关键帧产物：累计重新生成次数，用于区分新检查点（P24） */
  attempt?: number | null
  /** MV 关键帧产物：对应确认卡 id */
  confirmation_id?: string | null
  /** MV 成片：成片视频地址 */
  video_url?: string | null
}

export const ARTIFACT_KIND_ORDER: ArtifactKind[] = [
  'music_song',
  'mv_assets',
  'mv_keyframes',
  'mv_output',
  'asset',
  'keyframe',
  'clip',
  'compose',
  'export',
]

export const ARTIFACT_KIND_LABEL: Record<ArtifactKind, string> = {
  asset: '资产库图片',
  keyframe: '分镜图',
  clip: '分镜视频',
  compose: '合成成片',
  export: '导出成片',
  music_song: '歌曲',
  mv_assets: 'MV 形象资产',
  mv_keyframes: 'MV 关键帧',
  mv_output: 'MV 成片',
}

export function artifactsOf(m: AgentMessage): ArtifactItem[] {
  const p = m.payload as { artifacts?: ArtifactItem[] } | null
  if (!Array.isArray(p?.artifacts)) return []
  return (p.artifacts as ArtifactItem[]).filter(
    (a) => a && typeof a === 'object' && typeof a.kind === 'string',
  )
}

/** 按产物类型分组（顺序固定，空组不返回） */
export function artifactGroups(
  artifacts: ArtifactItem[],
): Array<{ kind: ArtifactKind; label: string; items: ArtifactItem[] }> {
  const out: Array<{ kind: ArtifactKind; label: string; items: ArtifactItem[] }> = []
  for (const kind of ARTIFACT_KIND_ORDER) {
    const items = artifacts.filter((a) => a.kind === kind)
    if (items.length) out.push({ kind, label: ARTIFACT_KIND_LABEL[kind], items })
  }
  return out
}

/** 联网搜索执行记录（由后端 assistant payload.search 提供，真实执行数据非 LLM 生成） */
export interface SearchRecord {
  search_run_id: string
  status: string
  query: string
  provider: string | null
  result_count: number
  valid_result_count: number
  attempt_count: number
  duration_ms: number | null
  error: string | null
}

export function searchRecordOf(m: AgentMessage): SearchRecord | null {
  const p = m.payload as { search?: SearchRecord } | null
  return p?.search ?? null
}

export const SEARCH_STATUS_TEXT: Record<string, string> = {
  success: '搜索完成',
  partial: '部分成功（部分来源读取失败）',
  empty: '无有效结果',
  failed: '搜索失败',
}

export const SEARCH_PHASE_TEXT: Record<string, string> = {
  searching: '搜索中',
  validating: '验证结果',
  fetching: '读取正文',
  summarizing: '汇总结果',
}

/**
 * 短剧「下一步」按钮数据（后端 assistant payload.next_step，MC2b）。
 *
 * expected_stage 由后端按 derive_progress 计算，点击时原样回传：后端据此
 * 判断阶段是否已变化，防止重复点击把同一步执行两次。
 */
export interface NextStepButton {
  action: string
  project_id: string
  expected_stage: string
  stage: string
  label: string
  executable: boolean
  count?: number
  eta_minutes?: number
}

/** 从 assistant 消息 payload 读取下一步按钮（缺失或字段不全时返回 null） */
export function nextStepOf(m: AgentMessage): NextStepButton | null {
  if (m.role !== 'assistant') return null
  const p = m.payload as { next_step?: NextStepButton } | null
  const btn = p?.next_step
  if (!btn || typeof btn !== 'object') return null
  if (!btn.action || !btn.expected_stage) return null
  return btn
}

/** 按钮文案：数量与预计耗时只在后端给出时展示，不自行编造 */
export function nextStepLabel(btn: NextStepButton): string {
  const parts: string[] = [btn.label]
  if (typeof btn.count === 'number' && btn.count > 0) parts.push(`${btn.count} 项`)
  if (typeof btn.eta_minutes === 'number' && btn.eta_minutes > 0) {
    parts.push(`约 ${btn.eta_minutes} 分钟`)
  }
  return parts.join(' · ')
}
