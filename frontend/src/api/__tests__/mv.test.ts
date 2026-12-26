import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  apiPost: vi.fn(),
  apiUrl: vi.fn((path: string) => `/base/api${path}`),
}))

vi.mock('../client', () => ({
  apiClient: { post: mocks.apiPost },
  apiUrl: mocks.apiUrl,
  del: vi.fn(),
  get: mocks.get,
  patch: vi.fn(),
  post: mocks.post,
}))

import {
  confirmMvMaster,
  createMvTask,
  getDigitalCapabilities,
  mvMediaUrl,
  regenerateMvMaster,
  regenerateMvSegment,
} from '../mv'

const file = new File([new Uint8Array([1, 2, 3])], 'ref.png', { type: 'image/png' })

describe('mv api 契约（数字人口播 Phase 1）', () => {
  beforeEach(() => {
    mocks.get.mockReset()
    mocks.post.mockReset()
    mocks.apiPost.mockReset()
    mocks.apiPost.mockResolvedValue({ data: { id: 'task_1' } })
  })

  it('createMvTask 按顺序重复 append reference_roles 并带上 review_mode', async () => {
    await createMvTask({
      theme: '口播',
      reference_images: [file, file],
      reference_roles: ['scene', 'portrait'],
      review_mode: 'manual',
      task_type: 'digital',
    })
    const [url, form] = mocks.apiPost.mock.calls[0]
    expect(url).toBe('/mv/tasks')
    expect(form).toBeInstanceOf(FormData)
    expect(form.getAll('reference_images')).toHaveLength(2)
    expect(form.getAll('reference_roles')).toEqual(['scene', 'portrait'])
    expect(form.get('review_mode')).toBe('manual')
  })

  it('未传 review_mode / reference_roles 时不发送对应字段，保持旧请求兼容', async () => {
    await createMvTask({ theme: 'mv', reference_images: [file], task_type: 'mv' })
    const form = mocks.apiPost.mock.calls[0][1] as FormData
    expect(form.getAll('reference_roles')).toEqual([])
    expect(form.get('review_mode')).toBeNull()
  })

  it('getDigitalCapabilities 读取能力接口', async () => {
    mocks.get.mockResolvedValue({ tts: { preset: { available: true } } })
    const caps = await getDigitalCapabilities()
    expect(mocks.get).toHaveBeenCalledWith('/mv/digital/capabilities')
    expect(caps.tts?.preset?.available).toBe(true)
  })

  it('母版确认 / 重新生成接口路径与请求体', async () => {
    mocks.post.mockResolvedValue({ id: 'task_1' })
    await confirmMvMaster('task_1')
    expect(mocks.post).toHaveBeenCalledWith('/mv/tasks/task_1/master/confirm', {})

    await regenerateMvMaster('task_1')
    expect(mocks.post).toHaveBeenCalledWith('/mv/tasks/task_1/master/regenerate', { force: false })

    await regenerateMvMaster('task_1', true)
    expect(mocks.post).toHaveBeenCalledWith('/mv/tasks/task_1/master/regenerate', { force: true })
  })

  it('单段重新生成接口路径与请求体', async () => {
    mocks.post.mockResolvedValue({ id: 'task_1' })
    await regenerateMvSegment('task_1', 'seg_1')
    expect(mocks.post).toHaveBeenCalledWith('/mv/tasks/task_1/segments/seg_1/regenerate', { force: false })

    await regenerateMvSegment('task_1', 'seg_1', true)
    expect(mocks.post).toHaveBeenCalledWith('/mv/tasks/task_1/segments/seg_1/regenerate', { force: true })
  })

  it('mvMediaUrl 剥离后端 /api 前缀后按部署基路径包装', () => {
    expect(mvMediaUrl('/api/mv/tasks/t/segments/s/keyframe')).toBe('/base/api/mv/tasks/t/segments/s/keyframe')
    expect(mvMediaUrl('/mv/tasks/t/segments/s/keyframe')).toBe('/base/api/mv/tasks/t/segments/s/keyframe')
    expect(mvMediaUrl(null)).toBe('')
  })
})
