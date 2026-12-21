import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))

vi.mock('./client', () => ({
  apiClient: { get: mocks.get, post: mocks.post },
  apiUrl: (path: string) => path,
  del: vi.fn(),
  get: vi.fn(),
  patch: vi.fn(),
  post: vi.fn(),
}))

import { registerAssetAsAttachment } from './agent'

const ITEM = { id: 'a'.repeat(32) + '.png', name: 'a.png', url: '/api/agent/x', size: 4, mime: 'image/png' }

describe('registerAssetAsAttachment（用这张图生成视频转存附件）', () => {
  beforeEach(() => {
    mocks.get.mockReset()
    mocks.post.mockReset()
  })

  it('读取资产原图并以白名单后缀重新上传为会话附件', async () => {
    const blob = new Blob([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], { type: 'image/png' })
    mocks.get.mockResolvedValue({ data: blob })
    mocks.post.mockResolvedValue({ data: { items: [ITEM] } })

    const item = await registerAssetAsAttachment('ags_1', 'ast_1', '封面图')

    expect(mocks.get).toHaveBeenCalledWith('/assets/ast_1/file', { responseType: 'blob' })
    const [url, form, config] = mocks.post.mock.calls[0]
    expect(url).toBe('/agent/sessions/ags_1/attachments')
    expect(form).toBeInstanceOf(FormData)
    const file = form.get('files') as File
    expect(file.name).toBe('封面图.png')
    expect(file.type).toBe('image/png')
    expect(config).toEqual({
      headers: { 'Content-Type': 'multipart/form-data' },
      timeout: 120000,
    })
    expect(item).toEqual(ITEM)
  })

  it('资产名已有白名单后缀时保留原名，非白名单后缀则按 MIME 补全', async () => {
    mocks.get.mockResolvedValue({
      data: new Blob([new Uint8Array([0xff, 0xd8])], { type: 'image/jpeg' }),
    })
    mocks.post.mockResolvedValue({ data: { items: [ITEM] } })

    await registerAssetAsAttachment('ags_1', 'ast_2', '参考图.JPG')
    let file = (mocks.post.mock.calls[0][1] as FormData).get('files') as File
    expect(file.name).toBe('参考图.JPG')

    await registerAssetAsAttachment('ags_1', 'ast_3', 'cover.v2')
    file = (mocks.post.mock.calls[1][1] as FormData).get('files') as File
    expect(file.name).toBe('cover.v2.jpg')
  })
})
