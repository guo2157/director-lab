import { apiClient, del, get } from './client'
import { mvMediaUrl } from './mv'

export type AvatarStatus = 'ready' | 'draft' | 'review_required'

export type AvatarImageSlot = 'composite' | 'portrait' | 'default_scene'

export interface AvatarProfile {
  id: string
  name: string
  status: AvatarStatus
  visual_prompt: string
  voice_library_id: string | null
  engine: string
  engine_metadata: Record<string, unknown>
  has_composite: boolean
  has_portrait: boolean
  has_default_scene: boolean
  image_urls: Record<string, string>
  expires_at: string | null
  created_at: string | null
  updated_at: string | null
}

export interface AvatarInput {
  name?: string
  visual_prompt?: string | null
  voice_library_id?: string | null
  composite?: File | null
  portrait?: File | null
  default_scene?: File | null
  clear_voice?: boolean
  clear_composite?: boolean
  clear_portrait?: boolean
  clear_default_scene?: boolean
}

export interface AvatarArchived {
  id: string
  archived: boolean
  archived_at: string | null
}

/** 组装 multipart 表单：create 始终带 name（可为空串交给后端报错），update 只带显式传入的字段 */
export function buildAvatarFormData(input: AvatarInput, mode: 'create' | 'update' = 'create'): FormData {
  const form = new FormData()
  if (mode === 'create' || input.name !== undefined) {
    form.append('name', input.name ?? '')
  }
  if (input.visual_prompt !== undefined && input.visual_prompt !== null) {
    form.append('visual_prompt', input.visual_prompt)
  }
  if (input.voice_library_id !== undefined && input.voice_library_id !== null) {
    form.append('voice_library_id', input.voice_library_id)
  }
  if (input.composite) form.append('composite', input.composite)
  if (input.portrait) form.append('portrait', input.portrait)
  if (input.default_scene) form.append('default_scene', input.default_scene)
  if (input.clear_composite) form.append('clear_composite', 'true')
  if (input.clear_portrait) form.append('clear_portrait', 'true')
  if (input.clear_default_scene) form.append('clear_default_scene', 'true')
  if (input.clear_voice) form.append('clear_voice', 'true')
  return form
}

function multipartConfig() {
  return {
    headers: { 'Content-Type': 'multipart/form-data' },
    timeout: 300000,
  }
}

export function listAvatars() {
  return get<{ items: AvatarProfile[] }>('/mv/digital/avatars')
}

export function getAvatar(avatarId: string) {
  return get<AvatarProfile>(`/mv/digital/avatars/${avatarId}`)
}

export function createAvatar(input: AvatarInput | FormData) {
  const form = input instanceof FormData ? input : buildAvatarFormData(input, 'create')
  return apiClient
    .post<AvatarProfile>('/mv/digital/avatars', form, multipartConfig())
    .then((res) => res.data)
}

export function updateAvatar(avatarId: string, input: AvatarInput | FormData) {
  const form = input instanceof FormData ? input : buildAvatarFormData(input, 'update')
  return apiClient
    .patch<AvatarProfile>(`/mv/digital/avatars/${avatarId}`, form, multipartConfig())
    .then((res) => res.data)
}

export function deleteAvatar(avatarId: string) {
  return del<AvatarArchived>(`/mv/digital/avatars/${avatarId}`)
}

export function avatarImageUrl(avatarId: string, slot: AvatarImageSlot) {
  return mvMediaUrl(`/mv/digital/avatars/${avatarId}/image/${slot}`)
}
