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
  | 'awaiting_keyframe_confirmation'
  | 'generating_segments'
  | 'concatenating'
  | 'succeeded'
  | 'failed'

export type MvSegmentStatus =
  | 'pending'
  | 'generating_keyframe'
  | 'keyframe_ready'
  | 'generating_video'
  | 'succeeded'
  | 'failed'

export interface MvSegment {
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
  created_at: string | null
  started_at: string | null
  finished_at: string | null
  segments: MvSegment[]
}

export interface CreateMvTaskPayload {
  theme: string
  lyrics?: string | null
  audio?: File | null
  music_task_id?: string | null
  generated_audio_id?: string | null
  voice_library_id?: string | null
  reference_images?: File[]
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

export function retryMvSegment(taskId: string, segmentId: string, force = false) {
  return post<MvTask>(`/mv/tasks/${taskId}/segments/${segmentId}/retry`, { force })
}

/** 拼接阶段失败后重新拼接：复用已成功的分段视频，不重新占用显卡 */
export function retryMvConcatenation(taskId: string) {
  return post<MvTask>(`/mv/tasks/${taskId}/concat/retry`, {})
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

export function mvOutputUrl(taskId: string, download = false) {
  return apiUrl(`/mv/tasks/${taskId}/output`) + (download ? '?download=1' : '')
}

export function mvReferenceUrl(taskId: string, index: number) {
  return apiUrl(`/mv/tasks/${taskId}/references/${index}`)
}

export function mvSegmentKeyframeUrl(taskId: string, segmentId: string) {
  return apiUrl(`/mv/tasks/${taskId}/segments/${segmentId}/keyframe`)
}

export function mvSegmentVideoUrl(taskId: string, segmentId: string) {
  return apiUrl(`/mv/tasks/${taskId}/segments/${segmentId}/video`)
}
