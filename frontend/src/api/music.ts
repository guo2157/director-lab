import { apiUrl, del, get, post } from './client'

/** 风格/情绪/人声选项（来自后端目录，禁止前端硬编码） */
export interface MusicOption {
  value: string
  label: string
  caption: string
}

export interface MusicMeta {
  enabled: boolean
  styles: MusicOption[]
  moods: MusicOption[]
  vocal_genders: MusicOption[]
  languages: MusicOption[]
  durations: number[]
  default_duration: number
  max_duration: number
  history_limit: number
  sensitive_notice: string
}

export type MusicTaskStatus = 'queued' | 'running' | 'succeeded' | 'failed'

export interface MusicTask {
  id: string
  session_id: string
  title: string
  lyrics: string
  caption: string
  style: string
  mood: string
  vocal_gender: string
  free_text: string
  duration_seconds: number
  seed: number
  tiled_decode: boolean
  status: MusicTaskStatus
  status_label: string
  progress: number
  error_code: string | null
  error_message: string | null
  audio_url: string | null
  waveform_url: string | null
  duration_ms: number | null
  created_at: string | null
  started_at: string | null
  finished_at: string | null
  has_audio: boolean
  is_retryable: boolean
  can_resume_remote: boolean
  can_cancel_remote: boolean
}

/** 歌曲结构规划段：名称、目标时长、段落情绪 */
export interface MusicStructureSection {
  name: string
  seconds: number
  emotion?: string
}

export interface CreateMusicTaskPayload {
  title?: string
  lyrics: string
  caption?: string
  style?: string
  mood?: string
  vocal_gender?: string
  language?: string
  structure?: MusicStructureSection[]
  free_text?: string
  duration_seconds?: number
  seed?: number
  tiled_decode?: boolean
  session_id?: string
  overwrite_oldest?: boolean
}

export function getMusicMeta() {
  return get<MusicMeta>('/music/meta')
}

/** 把一句话风格描述扩写为编曲说明（LLM；未配置时后端返回 503） */
export function expandMusicCaption(payload: {
  free_text: string
  style?: string
  mood?: string
}) {
  return post<{ caption: string }>('/music/expand-caption', payload, { timeout: 60000 })
}

/** 给歌词插入结构标签（LLM；不改动歌词原文） */
export function insertMusicLyricsTags(lyrics: string) {
  return post<{ lyrics: string }>('/music/lyrics/tags', { lyrics }, { timeout: 60000 })
}

export function createMusicTask(payload: CreateMusicTaskPayload) {
  return post<MusicTask>('/music/tasks', payload)
}

export function listMusicTasks(params?: { limit?: number; session_id?: string }) {
  return get<{ items: MusicTask[] }>('/music/tasks', params)
}

export function getMusicTask(taskId: string) {
  return get<MusicTask>(`/music/tasks/${taskId}`)
}

export function retryMusicTask(taskId: string, payload?: { seed?: number }) {
  return post<MusicTask>(`/music/tasks/${taskId}/retry`, payload ?? {})
}

/** 超时/中断后继续等待远端已有任务（不重新提交） */
export function resumeMusicTask(taskId: string) {
  return post<MusicTask>(`/music/tasks/${taskId}/resume`, {})
}

/** 取消远端仍在执行的任务 */
export function cancelRemoteMusicTask(taskId: string) {
  return post<MusicTask>(`/music/tasks/${taskId}/cancel`, {})
}

export function deleteMusicTask(taskId: string) {
  return del<{ ok: boolean; task_id: string }>(`/music/tasks/${taskId}`)
}

/** 音频播放/下载地址（非 axios 场景使用，自动拼接部署基路径） */
export function musicAudioUrl(taskId: string, download = false) {
  return apiUrl(`/music/tasks/${taskId}/audio`) + (download ? '?download=1' : '')
}

export function musicWaveformUrl(taskId: string) {
  return apiUrl(`/music/tasks/${taskId}/waveform`)
}
