import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  patch: vi.fn(),
  apiPost: vi.fn(),
  apiUrl: vi.fn((path: string) => `/base/api${path}`),
}))

vi.mock('../client', () => ({
  apiClient: { post: mocks.apiPost, patch: vi.fn() },
  apiUrl: mocks.apiUrl,
  del: vi.fn(),
  get: mocks.get,
  patch: mocks.patch,
  post: mocks.post,
  put: mocks.put,
}))

import {
  getRenderJob,
  getStoryboard,
  patchShot,
  planStoryboard,
  renderTimeline,
  saveStoryboard,
  startRenderJob,
  uploadShotImage,
} from '../digitalStoryboard'

const shot = {
  id: 'shot_1',
  task_id: 'task_1',
  seq: 1,
  shot_type: 'broll_image' as const,
  start_ms: 0,
  end_ms: 3000,
  script_text: '开场白',
  visual_brief: '城市清晨',
  caption_text: '开场白',
  asset_requests: [],
  reason: '',
  status: 'planned',
  image_path: null,
  video_path: null,
  image_url: null,
  video_url: null,
  error_code: null,
  error_message: null,
}

const plan = {
  task_id: 'task_1',
  shots: [shot],
  captions: [],
  captions_srt: '',
}

describe('digitalStoryboard api 契约', () => {
  beforeEach(() => {
    mocks.get.mockReset()
    mocks.post.mockReset()
    mocks.put.mockReset()
    mocks.patch.mockReset()
    mocks.apiPost.mockReset()
    mocks.get.mockResolvedValue(plan)
    mocks.post.mockResolvedValue({ ...plan, source: 'llm', timeline_source: 'estimated' })
    mocks.put.mockResolvedValue(plan)
    mocks.patch.mockResolvedValue(shot)
    mocks.apiPost.mockResolvedValue({ data: shot })
  })

  it('getStoryboard 请求任务分镜路径', async () => {
    const data = await getStoryboard('task_1')
    expect(mocks.get).toHaveBeenCalledWith('/mv/tasks/task_1/storyboard')
    expect(data.shots).toHaveLength(1)
  })

  it('planStoryboard 带 use_llm 查询串，默认 true 可传 false', async () => {
    await planStoryboard('task_1')
    expect(mocks.post).toHaveBeenCalledWith('/mv/tasks/task_1/storyboard/plan?use_llm=true')
    await planStoryboard('task_1', false)
    expect(mocks.post).toHaveBeenCalledWith('/mv/tasks/task_1/storyboard/plan?use_llm=false')
  })

  it('patchShot 只发送修改过的字段，丢弃 undefined', async () => {
    await patchShot('task_1', 'shot_1', { start_ms: 500, caption_text: '新字幕' })
    expect(mocks.patch).toHaveBeenCalledWith('/mv/tasks/task_1/shots/shot_1', {
      start_ms: 500,
      caption_text: '新字幕',
    })
  })

  it('uploadShotImage 使用 FormData 且字段名为 file', async () => {
    const file = new File([new Uint8Array([1, 2, 3])], 'scene.png', { type: 'image/png' })
    const updated = await uploadShotImage('task_1', 'shot_1', file)
    const [url, form, config] = mocks.apiPost.mock.calls[0]
    expect(url).toBe('/mv/tasks/task_1/shots/shot_1/image')
    expect(form).toBeInstanceOf(FormData)
    expect(form.get('file')).toBeInstanceOf(File)
    expect(config.headers['Content-Type']).toBe('multipart/form-data')
    expect(updated.id).toBe('shot_1')
  })

  it('saveStoryboard 用 PUT 提交 shots / captions', async () => {
    const payload = {
      shots: [
        {
          shot_type: 'presenter' as const,
          start_ms: 0,
          end_ms: 3000,
          script_text: '开场白',
          visual_brief: '',
          caption_text: '开场白',
        },
      ],
      captions: [{ text: '开场白', start_ms: 0, end_ms: 3000 }],
    }
    await saveStoryboard('task_1', payload)
    expect(mocks.put).toHaveBeenCalledWith('/mv/tasks/task_1/storyboard', payload)
  })

  it('renderTimeline 带 burn_captions 与 allow_missing_materials 查询串', async () => {
    mocks.post.mockResolvedValue({
      task_id: 'task_1',
      output_url: '/api/mv/tasks/task_1/output',
      duration_ms: 3000,
      shot_count: 1,
      caption_count: 1,
      burn_captions: true,
    })
    const res = await renderTimeline('task_1')
    expect(mocks.post).toHaveBeenCalledWith(
      '/mv/tasks/task_1/storyboard/render?burn_captions=true&allow_missing_materials=true',
      undefined,
      { timeout: 600000 },
    )
    expect(res.output_url).toBe('/api/mv/tasks/task_1/output')
    await renderTimeline('task_1', false, false)
    expect(mocks.post).toHaveBeenCalledWith(
      '/mv/tasks/task_1/storyboard/render?burn_captions=false&allow_missing_materials=false',
      undefined,
      { timeout: 600000 },
    )
  })

  it('startRenderJob 启动异步合成并返回 job_id', async () => {
    mocks.post.mockResolvedValue({ job_id: 'job_1' })
    const res = await startRenderJob('task_1')
    expect(mocks.post).toHaveBeenCalledWith(
      '/mv/tasks/task_1/storyboard/render/jobs?burn_captions=true&allow_missing_materials=true',
      undefined,
      { timeout: 30000 },
    )
    expect(res.job_id).toBe('job_1')
  })

  it('getRenderJob 查询合成进度、倒计时与结果', async () => {
    const job = {
      job_id: 'job_1',
      task_id: 'task_1',
      status: 'running',
      stage: '烧录字幕',
      percent: 88,
      elapsed_ms: 12000,
      eta_seconds: 5,
      result: null,
      error: null,
      error_code: null,
    }
    mocks.get.mockResolvedValue(job)
    const res = await getRenderJob('task_1', 'job_1')
    expect(mocks.get).toHaveBeenCalledWith('/mv/tasks/task_1/storyboard/render/jobs/job_1')
    expect(res.stage).toBe('烧录字幕')
    expect(res.eta_seconds).toBe(5)
  })

  it('后端 detail.message 通过 ApiError.message 透出（而非只显示 code）', async () => {
    const actualClient = await vi.importActual<typeof import('../client')>('../client')
    mocks.patch.mockRejectedValue(
      new actualClient.ApiError(
        422,
        'digital_timeline_overlap',
        '镜头时间与相邻镜头重叠',
        { code: 'digital_timeline_overlap', message: '镜头时间与相邻镜头重叠' },
      ),
    )
    const err = await patchShot('task_1', 'shot_1', { start_ms: 100 }).catch((e) => e)
    expect(err).toBeInstanceOf(actualClient.ApiError)
    expect(err.message).toBe('镜头时间与相邻镜头重叠')
    expect(err.code).toBe('digital_timeline_overlap')
  })
})
