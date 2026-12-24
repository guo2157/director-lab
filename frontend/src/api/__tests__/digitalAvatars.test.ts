import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  del: vi.fn(),
  apiPost: vi.fn(),
  apiPatch: vi.fn(),
  apiUrl: vi.fn((path: string) => `/base/api${path}`),
}))

vi.mock('../client', () => ({
  apiClient: { post: mocks.apiPost, patch: mocks.apiPatch },
  apiUrl: mocks.apiUrl,
  del: mocks.del,
  get: mocks.get,
  patch: vi.fn(),
  post: vi.fn(),
}))

import {
  avatarImageUrl,
  createAvatar,
  deleteAvatar,
  listAvatars,
  updateAvatar,
} from '../digitalAvatars'

const portrait = new File([new Uint8Array([1, 2, 3])], 'portrait.png', { type: 'image/png' })
const composite = new File([new Uint8Array([4, 5, 6])], 'composite.png', { type: 'image/png' })
const scene = new File([new Uint8Array([7, 8, 9])], 'scene.png', { type: 'image/png' })

const profile = {
  id: 'av_1',
  name: '知识主播',
  status: 'ready' as const,
  visual_prompt: '短发',
  voice_library_id: null,
  engine: 'default',
  engine_metadata: {},
  has_composite: true,
  has_portrait: true,
  has_default_scene: false,
  image_urls: {},
  expires_at: null,
  created_at: null,
  updated_at: null,
}

describe('digitalAvatars api 契约', () => {
  beforeEach(() => {
    mocks.get.mockReset()
    mocks.del.mockReset()
    mocks.apiPost.mockReset()
    mocks.apiPatch.mockReset()
    mocks.apiPost.mockResolvedValue({ data: profile })
    mocks.apiPatch.mockResolvedValue({ data: profile })
  })

  it('createAvatar 组装 FormData：必填名称、可选字段与三个图片槽位', async () => {
    const result = await createAvatar({
      name: '知识主播',
      visual_prompt: '短发',
      voice_library_id: 'vl_9',
      composite,
      portrait,
      default_scene: scene,
    })
    expect(result).toEqual(profile)
    const [url, form, config] = mocks.apiPost.mock.calls[0]
    expect(url).toBe('/mv/digital/avatars')
    expect(form).toBeInstanceOf(FormData)
    expect(form.get('name')).toBe('知识主播')
    expect(form.get('visual_prompt')).toBe('短发')
    expect(form.get('voice_library_id')).toBe('vl_9')
    expect(form.get('composite')).toBeInstanceOf(File)
    expect(form.get('portrait')).toBeInstanceOf(File)
    expect(form.get('default_scene')).toBeInstanceOf(File)
    expect(config.headers['Content-Type']).toBe('multipart/form-data')
  })

  it('createAvatar 只传 portrait 时不发送 composite / default_scene', async () => {
    await createAvatar({ name: '仅人物图', portrait, visual_prompt: '', voice_library_id: '' })
    const form = mocks.apiPost.mock.calls[0][1] as FormData
    expect(form.get('portrait')).toBeInstanceOf(File)
    expect(form.get('composite')).toBeNull()
    expect(form.get('default_scene')).toBeNull()
    expect(form.get('visual_prompt')).toBe('')
    expect(form.get('voice_library_id')).toBe('')
  })

  it('createAvatar 兼容直接传入 FormData', async () => {
    const form = new FormData()
    form.append('name', '直接表单')
    await createAvatar(form)
    expect(mocks.apiPost.mock.calls[0][1]).toBe(form)
  })

  it('listAvatars 请求档案列表并返回 items', async () => {
    mocks.get.mockResolvedValue({ items: [profile] })
    const data = await listAvatars()
    expect(mocks.get).toHaveBeenCalledWith('/mv/digital/avatars')
    expect(data.items).toHaveLength(1)
  })

  it('updateAvatar 只发送显式传入的字段', async () => {
    await updateAvatar('av_1', { name: '新名称', portrait })
    const [url, form] = mocks.apiPatch.mock.calls[0]
    expect(url).toBe('/mv/digital/avatars/av_1')
    expect(form).toBeInstanceOf(FormData)
    expect(form.get('name')).toBe('新名称')
    expect(form.get('portrait')).toBeInstanceOf(File)
    expect(form.get('visual_prompt')).toBeNull()
    expect(form.get('composite')).toBeNull()
  })

  it('deleteAvatar 调用 DELETE 档案地址', async () => {
    mocks.del.mockResolvedValue({ id: 'av_1', archived: true, archived_at: '2026-12-24T00:00:00Z' })
    const res = await deleteAvatar('av_1')
    expect(mocks.del).toHaveBeenCalledWith('/mv/digital/avatars/av_1')
    expect(res.archived).toBe(true)
  })

  it('avatarImageUrl 按部署基路径拼接图片地址', () => {
    expect(avatarImageUrl('av_1', 'composite')).toBe('/base/api/mv/digital/avatars/av_1/image/composite')
    expect(avatarImageUrl('av_1', 'portrait')).toBe('/base/api/mv/digital/avatars/av_1/image/portrait')
    expect(avatarImageUrl('av_1', 'default_scene')).toBe('/base/api/mv/digital/avatars/av_1/image/default_scene')
  })
})
