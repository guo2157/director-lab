import { apiClient, del, get, patch, post } from './client'

export type VoiceSource = 'preset' | 'design' | 'clone'
export type VoiceStatus = 'enabled' | 'disabled' | 'ready' | 'draft' | 'processing' | 'failed' | string

export interface VoiceLibraryItem {
  id: string
  name: string
  voice_code?: string | null
  speaker_id?: string | null
  source: VoiceSource
  gender?: string | null
  gender_presentation?: string | null
  language?: string | null
  style?: string | null
  status?: VoiceStatus | null
  enabled?: boolean
  description?: string | null
  design_prompt?: string | null
  reference_text?: string | null
  reference_audio_id?: string | null
  reference_audio_url?: string | null
  authorization_confirmed?: boolean
  available?: boolean
  created_at?: string
  updated_at?: string
}

export interface VoiceCapability {
  available: boolean
  installed?: boolean
  reason?: string | null
  install_guide?: string | null
  install_instructions?: string | null
  model?: string | null
}

export type VoiceCapabilities = Partial<Record<VoiceSource, VoiceCapability>> & {
  install_guide?: string | null
  install_instructions?: string | null
}

export interface VoicePreviewResult {
  cached?: boolean
  job_id?: string | null
  asset_id?: string | null
  audio_url?: string | null
  preview_url?: string | null
  draft_token?: string | null
  voice_code?: string | null
  voice_id?: string | null
  speaker_id?: string | null
  voice_seed?: number | null
  [key: string]: unknown
}

export interface VoiceLibraryPayload {
  name: string
  source: VoiceSource
  source_type?: VoiceSource
  voice_code?: string
  speaker_id?: string
  display_name?: string
  gender?: string
  gender_presentation?: string
  language?: string
  style?: string
  speaking_styles?: string[]
  description?: string
  design_prompt?: string
  reference_text?: string
  reference_audio_id?: string
  reference_audio_url?: string
  authorization_confirmed?: boolean
  upload_token?: string
  seed?: number
  enabled?: boolean
  status?: VoiceStatus
  draft_token?: string
  voice_id?: string
  voice_seed?: number
  [key: string]: unknown
}

function normalizeVoice(item: VoiceLibraryItem & { source_type?: VoiceSource; speaking_styles?: string[] }) {
  return {
    ...item,
    source: item.source ?? item.source_type ?? 'preset',
    gender: item.gender ?? item.gender_presentation,
    style: item.style ?? item.speaking_styles?.join('、'),
    status: item.status ?? (item.enabled === false ? 'disabled' : 'enabled'),
  } as VoiceLibraryItem
}

export async function listVoiceLibrary() {
  const result = await get<{ items: VoiceLibraryItem[] }>('/voice-library')
  return { ...result, items: result.items.map(normalizeVoice) }
}

export function getVoiceCapabilities() {
  return get<VoiceCapabilities>('/voice-library/capabilities')
}

export async function createVoiceLibraryItem(payload: VoiceLibraryPayload) {
  const result = await post<VoiceLibraryItem>('/voice-library', payload)
  return normalizeVoice(result)
}

export async function updateVoiceLibraryItem(id: string, payload: Partial<VoiceLibraryPayload>) {
  const result = await patch<VoiceLibraryItem>(`/voice-library/${id}`, payload)
  return normalizeVoice(result)
}

export function deleteVoiceLibraryItem(id: string) {
  return del<{ deleted: boolean; disabled: boolean }>(`/voice-library/${id}`)
}

export function previewVoiceLibraryItem(
  id: string,
  payload: { text?: string; force?: boolean; emotion?: string; speed?: number } = {},
) {
  return post<VoicePreviewResult>(`/voice-library/${id}/preview`, payload)
}

export function previewVoiceDraft(
  payload: Record<string, unknown> & { text?: string; force?: boolean; emotion?: string; speed?: number },
) {
  return post<VoicePreviewResult>('/voice-library/draft-preview', payload)
}

export function uploadVoiceReference(file: File) {
  const form = new FormData()
  form.append('file', file)
  return apiClient.post<Record<string, unknown>>('/voice-library/upload', form, {
    headers: { 'Content-Type': 'multipart/form-data' },
    timeout: 120000,
  }).then((res) => res.data)
}

export function voiceSourceLabel(source?: VoiceSource | null) {
  return source === 'design' ? '声音设计' : source === 'clone' ? '声音克隆' : '预设音色'
}

export function voiceGenderLabel(item: Pick<VoiceLibraryItem, 'gender' | 'gender_presentation'>) {
  const gender = item.gender || item.gender_presentation || ''
  if (gender === 'male') return '男声'
  if (gender === 'female') return '女声'
  if (gender === 'neutral') return '中性'
  return gender || '未标注'
}

export function voiceStatusLabel(item: Pick<VoiceLibraryItem, 'status' | 'enabled'>) {
  if (item.enabled === false || item.status === 'disabled') return '已停用'
  if (item.status === 'draft') return '草稿'
  if (item.status === 'processing') return '处理中'
  if (item.status === 'failed') return '失败'
  return '已启用'
}
