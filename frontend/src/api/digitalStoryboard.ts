import { apiClient, get, patch, post, put } from './client'

export type ShotType = 'presenter' | 'broll_image' | 'title_card' | 'broll_video'

export interface Shot {
  id: string
  task_id: string
  seq: number
  shot_type: ShotType
  start_ms: number
  end_ms: number
  script_text: string
  visual_brief: string
  caption_text: string
  asset_requests: unknown[]
  reason: string
  status: string
  image_path: string | null
  video_path: string | null
  image_url: string | null
  video_url: string | null
  error_code: string | null
  error_message: string | null
}

export interface Caption {
  id: string
  task_id: string
  shot_id: string | null
  start_ms: number
  end_ms: number
  text: string
  style: Record<string, unknown>
  enabled: boolean
  source: string
}

export interface StoryboardPlan {
  task_id: string
  shots: Shot[]
  captions: Caption[]
  captions_srt: string
}

export interface StoryboardPlanResult extends StoryboardPlan {
  source?: 'llm' | 'fallback'
  timeline_source?: 'estimated' | string
  global_visual_style?: string
}

/** 可编辑的镜头字段（PATCH 只传其中修改过的子集） */
export interface ShotPatch {
  shot_type?: ShotType
  start_ms?: number
  end_ms?: number
  script_text?: string
  visual_brief?: string
  caption_text?: string
}

export interface StoryboardShotInput {
  shot_type: ShotType
  start_ms: number
  end_ms: number
  script_text: string
  visual_brief: string
  caption_text: string
}

export interface StoryboardSavePayload {
  shots: StoryboardShotInput[]
  captions?: Array<Record<string, unknown>>
}

export interface CaptionInput {
  start_ms: number
  end_ms: number
  text: string
  enabled?: boolean
  source?: string
}

/** 可编辑的字幕字段（PATCH 只传其中修改过的子集） */
export interface CaptionPatch {
  text?: string
  start_ms?: number
  end_ms?: number
  enabled?: boolean
}

export interface RenderPlaceholderShot {
  shot_id: string
  seq: number
  shot_type: string
  missing: string[]
  missing_labels: string[]
}

export interface RenderTimelineResult {
  task_id: string
  output_url: string
  duration_ms: number
  shot_count: number
  caption_count: number
  burn_captions: boolean
  used_placeholder?: boolean
  placeholder_shots?: RenderPlaceholderShot[]
}

export function getStoryboard(taskId: string) {
  return get<StoryboardPlan>(`/mv/tasks/${taskId}/storyboard`)
}

/** 生成并保存语义分镜；use_llm=false 时后端直接走回退模板 */
export function planStoryboard(taskId: string, useLlm = true) {
  return post<StoryboardPlanResult>(
    `/mv/tasks/${taskId}/storyboard/plan?use_llm=${useLlm ? 'true' : 'false'}`,
  )
}

export function saveStoryboard(taskId: string, payload: StoryboardSavePayload) {
  return put<StoryboardPlan>(`/mv/tasks/${taskId}/storyboard`, payload)
}

/** 单镜头编辑：仅发送显式传入的字段 */
export function patchShot(taskId: string, shotId: string, fields: ShotPatch) {
  const body: Record<string, unknown> = {}
  for (const key of [
    'shot_type',
    'start_ms',
    'end_ms',
    'script_text',
    'visual_brief',
    'caption_text',
  ] as const) {
    const value = fields[key]
    if (value !== undefined) body[key] = value
  }
  return patch<Shot>(`/mv/tasks/${taskId}/shots/${shotId}`, body)
}

/** 为 B-roll / 标题卡镜头替换图片素材（multipart 字段名 file） */
export function uploadShotImage(taskId: string, shotId: string, file: File) {
  const form = new FormData()
  form.append('file', file)
  return apiClient
    .post<Shot>(`/mv/tasks/${taskId}/shots/${shotId}/image`, form, {
      headers: { 'Content-Type': 'multipart/form-data' },
      timeout: 300000,
    })
    .then((res) => res.data)
}

/** 镜头级重绘：为单个 broll_image 镜头生成/重新生成配图（Qwen-Image 文生图） */
export function generateShotImage(taskId: string, shotId: string) {
  return apiClient
    .post<Shot>(`/mv/tasks/${taskId}/shots/${shotId}/image/generate`, null, {
      timeout: 300000,
    })
    .then((res) => res.data)
}

/** 单个镜头的素材体检结果（渲染前逐镜头检查） */
export interface StoryboardReadinessShot {
  shot_id: string
  seq: number
  shot_type: string
  ready: boolean
  missing: string[]
  missing_labels: string[]
  retry_action: 'generate_image' | 'retry_segment' | null
  failed_segment_ids: string[]
}

export interface StoryboardReadiness {
  task_id: string
  ready: boolean
  shots: StoryboardReadinessShot[]
  missing_shots: StoryboardReadinessShot[]
}

/** 渲染前逐镜头体检：缺哪些素材、哪些镜头可单镜重试 */
export function getStoryboardReadiness(taskId: string) {
  return get<StoryboardReadiness>(`/mv/tasks/${taskId}/storyboard/readiness`)
}

/** 单镜头重试：插图缺图 → 重新生成配图；主播镜头 → 重试失败分段 */
export function retryShot(taskId: string, shotId: string) {
  return apiClient
    .post<{
      shot_id: string
      action: string
      retried_segment_ids: string[]
      readiness: StoryboardReadiness
    }>(`/mv/tasks/${taskId}/shots/${shotId}/retry`, null, { timeout: 300000 })
    .then((res) => res.data)
}

/** 确认分镜关口：awaiting_storyboard_review → concatenating（开始合成成片） */
export function confirmStoryboard(taskId: string) {
  return post<{ id: string; status: string; status_label: string }>(
    `/mv/tasks/${taskId}/storyboard/confirm`,
  )
}

/** 按口播原文与音频停顿重新对齐整条字幕轨 */
export function alignCaptions(taskId: string) {
  return post<StoryboardPlan>(`/mv/tasks/${taskId}/captions/align`, undefined, { timeout: 300000 })
}

/** 整轨替换字幕：成功返回重建后的完整 storyboard（caption id 会变化） */
export function replaceCaptions(taskId: string, captions: CaptionInput[]) {
  return put<StoryboardPlan>(`/mv/tasks/${taskId}/captions`, { captions })
}

/** 单条字幕局部修改：仅发送显式传入的字段；成功返回完整 storyboard */
export function patchCaption(taskId: string, captionId: string, fields: CaptionPatch) {
  const body: Record<string, unknown> = {}
  for (const key of ['text', 'start_ms', 'end_ms', 'enabled'] as const) {
    const value = fields[key]
    if (value !== undefined) body[key] = value
  }
  return patch<StoryboardPlan>(`/mv/tasks/${taskId}/captions/${captionId}`, body)
}

export interface RenderJob {
  job_id: string
  task_id: string
  status: 'running' | 'succeeded' | 'failed'
  stage: string
  /** 0-100 阶段进度 */
  percent: number
  elapsed_ms: number
  /** 预计剩余秒数；已结束或暂无预估时为 null */
  eta_seconds: number | null
  result: RenderTimelineResult | null
  error: string | null
  error_code: string | null
}

/** 异步启动成片合成：立即返回 job_id，再轮询进度与倒计时 */
export function startRenderJob(
  taskId: string,
  burnCaptions = true,
  allowMissingMaterials = true,
) {
  const params = new URLSearchParams({
    burn_captions: burnCaptions ? 'true' : 'false',
    allow_missing_materials: allowMissingMaterials ? 'true' : 'false',
  })
  return post<{ job_id: string }>(
    `/mv/tasks/${taskId}/storyboard/render/jobs?${params.toString()}`,
    undefined,
    { timeout: 30000 },
  )
}

/** 查询成片合成任务：阶段进度、预计剩余秒数与最终结果 */
export function getRenderJob(taskId: string, jobId: string) {
  return get<RenderJob>(`/mv/tasks/${taskId}/storyboard/render/jobs/${jobId}`)
}

export function renderTimeline(
  taskId: string,
  burnCaptions = true,
  allowMissingMaterials = true,
) {
  const params = new URLSearchParams({
    burn_captions: burnCaptions ? 'true' : 'false',
    allow_missing_materials: allowMissingMaterials ? 'true' : 'false',
  })
  // 合成需在服务端同步跑 FFmpeg（拼接/混音/字幕烧录），长视频耗时远超默认 30s 超时
  return post<RenderTimelineResult>(
    `/mv/tasks/${taskId}/storyboard/render?${params.toString()}`,
    undefined,
    { timeout: 600000 },
  )
}
