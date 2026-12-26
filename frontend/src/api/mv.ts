import { apiClient, apiUrl, del, get, post } from './client'

export interface MvMeta {
  enabled: boolean
  history_limit: number
  max_segments: number
  segment_seconds: number
  segment_frames: number
  min_segment_frames: number
  max_segment_frames: number
  max_audio_seconds: number
  max_audio_bytes: number
  max_references: number
  digital_max_segments: number
  digital_max_audio_seconds: number
  digital_max_audio_bytes: number
}

export type MvTaskStatus =
  | 'queued'
  | 'generating_assets'
  | 'generating_keyframes'
  | 'awaiting_master_confirmation'
  | 'awaiting_keyframe_confirmation'
  | 'generating_segments'
  | 'awaiting_storyboard_review'
  | 'concatenating'
  | 'succeeded'
  | 'failed'

export type ReferenceRole = 'composite' | 'portrait' | 'scene' | 'prop' | 'style'
export type MvReviewMode = 'manual' | 'auto'

export interface DigitalTtsCapability {
  available: boolean
  workflow_id?: string | null
  supports_emotion?: boolean
  supports_speed?: boolean
  supports_design_prompt?: boolean
  supports_voice_ref?: boolean
  supports_ref_text?: boolean
  params?: string[]
}

export interface DigitalVideoCapability {
  available: boolean
  max_reference_images?: number
  default_segment_seconds?: number
}

export interface DigitalImageCapability {
  available: boolean
  supports_multi_reference?: boolean
}

export interface DigitalCapabilities {
  tts?: Partial<Record<'preset' | 'clone' | 'design', DigitalTtsCapability>>
  video?: Record<string, DigitalVideoCapability>
  image?: Record<string, DigitalImageCapability>
  reference_roles?: ReferenceRole[]
}

export interface MvAsset {
  id: string
  asset_type: string
  name: string
  description?: string
  status: string
  status_label?: string
  has_image: boolean
  image_url: string | null
  error_code: string | null
  error_message: string | null
}

export type MvSegmentStatus =
  | 'pending'
  | 'generating_keyframe'
  | 'keyframe_ready'
  | 'generating_video'
  | 'succeeded'
  | 'failed'

export interface MvSegment {
  video_updated_at?: string | null
  id: string
  seq: number
  start_ms: number
  end_ms: number
  target_frames: number
  description: string
  status: MvSegmentStatus
  status_label: string
  attempts: number
  error_code: string | null
  error_message: string | null
  has_keyframe: boolean
  has_video: boolean
  keyframe_url: string | null
  video_url: string | null
}

export interface MvTask {
  id: string
  task_type: 'mv' | 'digital' | 'sing'
  aspect_ratio: '16:9' | '9:16' | '1:1'
  audio_ref_enabled: boolean
  keep_bgm: boolean
  expression_style: 'natural' | 'smile' | 'surprise_smile'
  audio_source: 'upload' | 'music' | 'tts'
  music_task_id: string | null
  music_title: string | null
  audio_duration_ms: number
  theme: string
  lyrics: string
  reference_count: number
  reference_urls: string[]
  audio_url: string | null
  output_url: string | null
  status: MvTaskStatus
  status_label: string
  progress: number
  segment_count: number
  segment_seconds: number
  segment_frames: number
  error_code: string | null
  error_message: string | null
  has_output: boolean
  output_duration_ms: number | null
  can_confirm_keyframes: boolean
  can_cancel: boolean
  keyframe_regenerate_count: number
  keyframe_regenerate_limit: number
  /** 排队位次（1 为队首）；非排队状态为 null */
  queue_position: number | null
  /** 数字人母版审核模式；非 digital 任务可能缺省 */
  review_mode?: MvReviewMode
  /** 母版待确认状态为 true，可调用 confirmMvMaster */
  can_confirm_master?: boolean
  can_confirm_storyboard?: boolean
  /** 母版预览地址（形如 /api/mv/tasks/{id}/segments/{seg}/keyframe，需用 mvMediaUrl 包装） */
  master_url?: string | null
  /** 与 reference_urls 对齐的角色清单 */
  reference_roles?: ReferenceRole[]
  /** roles：客户端显式声明角色；legacy：旧客户端按上传顺序推断 */
  input_schema_version?: 'legacy' | 'roles'
  output_updated_at?: string | null
  created_at: string | null
  started_at: string | null
  finished_at: string | null
  segments: MvSegment[]
  assets?: MvAsset[]
}

export interface CreateMvTaskPayload {
  theme: string
  lyrics?: string | null
  audio?: File | null
  music_task_id?: string | null
  generated_audio_id?: string | null
  voice_library_id?: string | null
  reference_images?: File[]
  /** 与 reference_images 顺序一一对应的角色清单 */
  reference_roles?: ReferenceRole[]
  /** 数字人档案 ID（仅 digital 任务）：使用档案时不再上传 reference_images */
  avatar_profile_id?: string | null
  /** 数字人母版审核模式（默认 manual） */
  review_mode?: MvReviewMode
  overwrite_oldest?: boolean
  task_type?: 'mv' | 'digital' | 'sing'
  aspect_ratio?: '16:9' | '9:16' | '1:1'
  audio_ref_enabled?: boolean
  keep_bgm?: boolean
  expression_style?: string
  singing_style?: 'pop' | 'folk' | 'rock' | 'rnb' | 'bel_canto'
  singing_mood?: 'gentle' | 'happy' | 'sad' | 'passionate'
  motion_level?: 'subtle' | 'moderate' | 'large'
}

export function getMvMeta() {
  return get<MvMeta>('/mv/meta')
}

export interface DigitalVoice {
  speaker: string
  display_name: string
  language: string[]
  description: string
  gender: string
}

export interface DigitalAudio {
  audio_id: string
  audio_url: string
  duration_ms: number
  text: string
  speaker: string
}

export function listDigitalVoices() {
  return get<{ items: DigitalVoice[]; workflow_id: string | null }>('/mv/digital/voices')
}

export interface DigitalAudioJob {
  status: 'running' | 'succeeded' | 'failed'
  stage: string
  progress: number | null
  elapsed_ms: number
  error?: string
  result?: DigitalAudio
}

export function generateDigitalAudio(payload: {
  text: string
  voice_library_id?: string | null
  voice_code?: string | null
  speaker: string
  emotion: string
  speed: number
}) {
  return post<{ job_id: string }>('/mv/digital/audio', payload)
}

export function getDigitalAudioJob(jobId: string) {
  return get<DigitalAudioJob>(`/mv/digital/audio/jobs/${jobId}`)
}

export function getDigitalCapabilities() {
  return get<DigitalCapabilities>('/mv/digital/capabilities')
}

/** 上传音频（或选用音乐历史）+ 主题/歌词 + 参考图，创建 MV 任务 */
export function createMvTask(payload: CreateMvTaskPayload) {
  const form = new FormData()
  form.append('theme', payload.theme)
  if (payload.lyrics !== undefined && payload.lyrics !== null) form.append('lyrics', payload.lyrics)
  if (payload.audio) form.append('audio', payload.audio)
  if (payload.music_task_id) form.append('music_task_id', payload.music_task_id)
  if (payload.generated_audio_id) form.append('generated_audio_id', payload.generated_audio_id)
  if (payload.voice_library_id) form.append('voice_library_id', payload.voice_library_id)
  for (const file of payload.reference_images ?? []) form.append('reference_images', file)
  for (const role of payload.reference_roles ?? []) form.append('reference_roles', role)
  if (payload.avatar_profile_id) form.append('avatar_profile_id', payload.avatar_profile_id)
  if (payload.review_mode) form.append('review_mode', payload.review_mode)
  form.append('overwrite_oldest', payload.overwrite_oldest ? 'true' : 'false')
  form.append('task_type', payload.task_type ?? 'mv')
  form.append('aspect_ratio', payload.aspect_ratio ?? '16:9')
  form.append('audio_ref_enabled', payload.audio_ref_enabled ? 'true' : 'false')
  form.append('keep_bgm', payload.keep_bgm ? 'true' : 'false')
  if (payload.singing_style) form.append('singing_style', payload.singing_style)
  if (payload.singing_mood) form.append('singing_mood', payload.singing_mood)
  if (payload.motion_level) form.append('motion_level', payload.motion_level)
  form.append('expression_style', payload.expression_style ?? 'natural')
  return apiClient.post<MvTask>('/mv/tasks', form, {
    headers: { 'Content-Type': 'multipart/form-data' },
    timeout: 300000,
  }).then((res) => res.data)
}

export function listMvTasks(params?: { limit?: number; task_type?: MvTask['task_type'] }) {
  return get<{ items: MvTask[] }>('/mv/tasks', params)
}

export function getMvTask(taskId: string) {
  return get<MvTask>(`/mv/tasks/${taskId}`)
}

export function confirmMvKeyframes(taskId: string) {
  return post<MvTask>(`/mv/tasks/${taskId}/keyframes/confirm`, {})
}

export function regenerateMvKeyframes(taskId: string, force = false) {
  return post<MvTask>(`/mv/tasks/${taskId}/keyframes/regenerate`, { force })
}

/** 确认数字人母版，任务从 awaiting_master_confirmation 继续生成分段视频 */
export function confirmMvMaster(taskId: string) {
  return post<MvTask>(`/mv/tasks/${taskId}/master/confirm`, {})
}

/** 重新生成数字人母版（清空关键帧并重跑，任务回到 generating_keyframes） */
export function regenerateMvMaster(taskId: string, force = false) {
  return post<MvTask>(`/mv/tasks/${taskId}/master/regenerate`, { force })
}

export function retryMvSegment(taskId: string, segmentId: string, force = false) {
  return post<MvTask>(`/mv/tasks/${taskId}/segments/${segmentId}/retry`, { force })
}

/** 重新生成单个已完成分段的视频（保留首帧与其他分段） */
export function regenerateMvSegment(taskId: string, segmentId: string, force = false) {
  return post<MvTask>(`/mv/tasks/${taskId}/segments/${segmentId}/regenerate`, { force })
}

/** 一键重排全部失败分段并继续生成视频：复用已成功分段与已有首帧 */
export function retryMvFailedSegments(taskId: string, force = false) {
  return post<MvTask>(`/mv/tasks/${taskId}/segments/retry-failed`, { force })
}

/** 拼接阶段失败后重新拼接：复用已成功的分段视频，不重新占用显卡 */
export function retryMvConcatenation(taskId: string) {
  return post<MvTask>(`/mv/tasks/${taskId}/concat/retry`, {})
}

export function burnSingingLrc(taskId: string, lyrics: string) {
  return post<MvTask>(`/mv/tasks/${taskId}/captions/lrc`, { lyrics }, { timeout: 300000 })
}

export function cancelMvTask(taskId: string) {
  return post<MvTask>(`/mv/tasks/${taskId}/cancel`, {})
}

export function deleteMvTask(taskId: string) {
  return del<{ ok: boolean; task_id: string }>(`/mv/tasks/${taskId}`)
}

/** 媒体地址（audio/img/video 标签使用，自动拼接部署基路径） */
export function mvAudioUrl(taskId: string) {
  return apiUrl(`/mv/tasks/${taskId}/audio`)
}

export function mvOutputUrl(taskId: string, download = false, version?: string | null) {
  const params = new URLSearchParams()
  if (download) params.set('download', '1')
  if (version) params.set('v', String(Date.parse(version)))
  const query = params.toString()
  return apiUrl(`/mv/tasks/${taskId}/output`) + (query ? `?${query}` : '')
}

export function mvReferenceUrl(taskId: string, index: number) {
  return apiUrl(`/mv/tasks/${taskId}/references/${index}`)
}

export function mvSegmentKeyframeUrl(taskId: string, segmentId: string) {
  return apiUrl(`/mv/tasks/${taskId}/segments/${segmentId}/keyframe`)
}

/** 后端返回的媒体地址（通常自带 /api 前缀）：剥掉 /api 后按部署基路径包装 */
export function mvMediaUrl(path: string | null | undefined) {
  if (!path) return ''
  const rest = path.startsWith('/api/') ? path.slice(4) : path
  return apiUrl(rest)
}

export function mvSegmentVideoUrl(taskId: string, segmentId: string, version?: string | null) {
  const query = version ? `?v=${encodeURIComponent(String(Date.parse(version)))}` : ''
  return apiUrl(`/mv/tasks/${taskId}/segments/${segmentId}/video`) + query
}
