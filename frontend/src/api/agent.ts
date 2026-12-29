import { apiClient, apiUrl, del, get, patch, post } from './client'

/** 导演台会话 */
/** E6：会话列表随带出的活跃目标摘要（避免逐会话请求目标接口） */
export interface ActiveGoalSummary {
  goal_id: string
  lifecycle_state: string | null
  target_stage: string | null
}

export interface AgentSession {
  id: string
  title: string
  project_id: string | null
  status: string
  model: string | null
  created_at: string
  updated_at: string
  message_count: number
  last_message_at: string | null
  /** 无活跃目标时为 null/undefined */
  active_goal_summary?: ActiveGoalSummary | null
}

/** 导演台消息（role: user/assistant/system/tool_event/approval） */
export interface AgentMessage {
  id: string
  session_id: string
  role: string
  content: string
  payload: Record<string, unknown> | null
  attachment_id: string | null
  seq: number
  /** 请求幂等键（FX3）：超时/重试时前端据此认回同一条消息 */
  client_msg_id?: string | null
  created_at: string
}

export interface SessionListResult {
  items: AgentSession[]
  total: number
  page: number
  page_size: number
}

export interface MessageListResult {
  items: AgentMessage[]
  total: number
  page: number
  page_size: number
}

/** 创建会话 */
export function createSession(payload: { title?: string; project_id?: string | null; model?: string | null }) {
  return post<AgentSession>('/agent/sessions', payload)
}

/** 会话列表（默认不含归档） */
export function listSessions(params?: {
  project_id?: string
  include_archived?: boolean
  page?: number
  page_size?: number
}) {
  return get<SessionListResult>('/agent/sessions', params)
}

/** 会话详情 */
export function getSession(id: string) {
  return get<AgentSession>(`/agent/sessions/${id}`)
}

/** 重命名 / 关联项目 / 切换模型 */
export function updateSession(
  id: string,
  payload: { title?: string; project_id?: string | null; model?: string | null },
) {
  return patch<AgentSession>(`/agent/sessions/${id}`, payload)
}

/** 归档（软删除，可在归档列表恢复） */
export function archiveSession(id: string) {
  return post<{ id: string; status: string }>(`/agent/sessions/${id}/archive`)
}

/** 物理删除会话及其全部对话上下文（不可恢复） */
export function deleteSession(id: string) {
  return del<{ id: string; status: string }>(`/agent/sessions/${id}`)
}

/**
 * 按首轮对话自动生成会话标题（幂等）。
 * 仅当标题仍为默认值「新会话」时生效；用户手动命名过的不覆盖。
 */
export function autoTitleSession(id: string) {
  return post<{ id: string; title: string; renamed: boolean }>(
    `/agent/sessions/${id}/auto-title`,
  )
}

/** 恢复归档会话 */
export function restoreSession(id: string) {
  return post<AgentSession>(`/agent/sessions/${id}/restore`)
}

/** 追加消息 */
export function appendMessage(
  sessionId: string,
  payload: {
    role: string
    content?: string
    payload?: Record<string, unknown> | null
    attachment_id?: string | null
  },
) {
  return post<AgentMessage>(`/agent/sessions/${sessionId}/messages`, payload)
}

/** 消息列表（after_seq 增量加载；latest 取最新一页、before_seq 向上翻页、roles 过滤角色） */
export function listMessages(
  sessionId: string,
  params?: {
    after_seq?: number
    before_seq?: number
    latest?: boolean
    roles?: string
    page?: number
    page_size?: number
  },
) {
  return get<MessageListResult>(`/agent/sessions/${sessionId}/messages`, params)
}

// ── 参考图附件（多图参考生图 / 多图参考生视频） ──

/** 已上传的参考图（后端 /attachments 返回项） */
export interface AgentAttachment {
  id: string
  /** 原始文件名（用于展示与提示，不参与路径拼接） */
  name: string
  /** 后端相对地址，如 /api/agent/sessions/<sid>/attachments/<file> */
  url: string
  size: number
  mime: string
}

/** 单次最多上传 9 张（对应视频参考图槽位 $ref_image_0..8） */
export const MAX_ATTACHMENTS = 9
/** 单张图片上限 20MB，与后端校验一致 */
export const MAX_ATTACHMENT_MB = 20
/** 单个音频上限 100MB，与后端 mv_audio_max_bytes 默认值一致（MV 音频附件） */
export const MAX_AUDIO_ATTACHMENT_MB = 100
/** 图片扩展名白名单（与后端 _IMAGE_ATTACH_EXTS 一致） */
export const IMAGE_ATTACHMENT_EXTS = ['.png', '.jpg', '.jpeg', '.webp', '.gif']
/** 音频扩展名白名单（与后端 _AUDIO_ATTACH_EXTS 一致） */
export const AUDIO_ATTACHMENT_EXTS = ['.mp3', '.wav', '.m4a', '.aac', '.flac', '.ogg']

/** 是否为音频附件：MIME 前缀或扩展名命中白名单（后端同口径判定） */
export function isAudioAttachment(nameOrMime: string): boolean {
  const value = (nameOrMime || '').toLowerCase()
  if (value.startsWith('audio/')) return true
  const dot = value.lastIndexOf('.')
  return dot >= 0 && AUDIO_ATTACHMENT_EXTS.includes(value.slice(dot))
}

/**
 * 上传参考图到会话隔离目录。
 * 必须显式声明 multipart/form-data，否则 axios 默认的 application/json 会让后端解析失败。
 */
export async function uploadAttachments(
  sessionId: string,
  files: File[],
): Promise<AgentAttachment[]> {
  const form = new FormData()
  for (const f of files) form.append('files', f)
  const res = await apiClient.post<{ items: AgentAttachment[] }>(
    `/agent/sessions/${sessionId}/attachments`,
    form,
    { headers: { 'Content-Type': 'multipart/form-data' }, timeout: 120000 },
  )
  return res.data.items
}

/** 图片资产的文件名补全为附件接口白名单后缀（资产名可能无扩展名） */
function attachmentFileName(name: string, mime: string): string {
  const lower = (name || '').toLowerCase()
  const dot = lower.lastIndexOf('.')
  if (dot >= 0 && IMAGE_ATTACHMENT_EXTS.includes(lower.slice(dot))) return name
  const ext =
    mime === 'image/jpeg' ? '.jpg'
      : mime === 'image/webp' ? '.webp'
        : mime === 'image/gif' ? '.gif'
          : '.png'
  return `${name || 'asset'}${ext}`
}

/**
 * 把已生成的图片资产重新登记为会话参考图附件（复用 /attachments 上传链路）。
 * 供图片气泡「用这张图生成视频」按钮使用，返回结构与手动上传附件一致。
 */
export async function registerAssetAsAttachment(
  sessionId: string,
  assetId: string,
  assetName?: string,
): Promise<AgentAttachment> {
  const res = await apiClient.get<Blob>(`/assets/${assetId}/file`, { responseType: 'blob' })
  const blob = res.data
  const name = attachmentFileName(assetName || assetId, blob.type || '')
  const file = new File([blob], name, { type: blob.type || 'image/png' })
  const items = await uploadAttachments(sessionId, [file])
  const item = items[0]
  if (!item) throw new Error('附件上传未返回结果')
  return item
}

/** 把后端附件地址转成浏览器可加载地址（兼容子路径部署） */
export function agentAttachmentSrc(url: string): string {
  const path = url.startsWith('/api/') ? url.slice(4) : url
  return apiUrl(path)
}

/** 待审批的生成申请 */
export interface AgentApproval {
  confirmation_id: string
  task_id: string
  tool_name: string
  args: Record<string, unknown> | null
  status: string
  comment: string | null
  created_at: string | null
}

/** 会话内待审批列表 */
export function listApprovals(sessionId: string) {
  return get<{ items: AgentApproval[]; count: number }>(
    `/agent/sessions/${sessionId}/approvals`,
  )
}

/** 裁决审批：approve=true 批准，false 拒绝（批准不触发生成） */
export function resolveApproval(
  sessionId: string,
  confirmationId: string,
  payload: { approve: boolean; comment?: string | null },
) {
  return post<AgentApproval>(
    `/agent/sessions/${sessionId}/approvals/${confirmationId}/resolve`,
    payload,
  )
}

/** 执行已批准的生成申请（幂等，重复调用复用同一任务） */
export function executeApproval(sessionId: string, confirmationId: string) {
  return post<{ confirmation_id: string; job_id: string; status: string; reused: boolean }>(
    `/agent/sessions/${sessionId}/approvals/${confirmationId}/execute`,
  )
}

// ── 剧本/资产生成审核卡片（统一确认事项） ──

/** 审核卡片数据结构（对应后端 review_confirmation.to_card 返回值） */
export interface ReviewCard {
  confirmation_id: string
  kind: string
  confirmation_type: string
  target_type: string
  target_id: string | null
  target_version: number | null
  round: number | null
  status: string
  question: string | null
  /** 参数类卡片（口播 talking_params / 唱歌 sing_params）的结构化参数，其余卡片为 null */
  params?: Record<string, unknown> | null
  allowed_responses: string[] | null
  user_response: string | null
  comment: string | null
  resolution: string | null
  /** 领域（MC2）：drama / music / mv / general，卡片标题据此显示领域标签 */
  domain?: string | null
  /** 领域展示标签：📝 短剧 / 🎵 音乐 / 🎬 MV / 💬 对话 */
  domain_label?: string | null
  created_at: string | null
  resolved_at: string | null
}

/** 审核卡片列表结果 */
export interface ReviewListResult {
  items: ReviewCard[]
  count: number
}

/** 列出会话内所有审核卡片（含待审核、已通过、已驳回、修改中、已取消、已过期） */
export function listReviews(sessionId: string) {
  return get<ReviewListResult>(`/agent/sessions/${sessionId}/reviews`)
}

/**
 * 裁决审核（通过 / 修改 / 驳回 / 暂缓 / 重做 / 取消 / 覆盖）。
 *
 * 字段名与后端 ReviewResolveRequest 保持一致：action（不是 resolution），
 * 否则请求会在 FastAPI 侧因缺少必填字段被拒（422）。
 */
export function resolveReview(
  sessionId: string,
  confirmationId: string,
  payload: { action: string; comment?: string | null },
) {
  return post<ReviewCard>(`/agent/sessions/${sessionId}/reviews/${confirmationId}/resolve`, payload)
}
