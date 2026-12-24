import { describe, expect, it } from 'vitest'
import { AxiosError, type AxiosAdapter, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios'
import { apiClient, ApiError } from '../client'
import { patchCaption, replaceCaptions } from '../digitalStoryboard'
import type { StoryboardPlan } from '../digitalStoryboard'

interface RecordedRequest {
  method: string
  url: string
  body: unknown
}

let requests: RecordedRequest[] = []
let nextResponse: { status?: number; data: unknown } = { data: null }

function installAdapter(): void {
  const adapter: AxiosAdapter = async (config) => {
    const body =
      typeof config.data === 'string' && config.data
        ? JSON.parse(config.data)
        : config.data
    requests.push({
      method: (config.method ?? 'get').toLowerCase(),
      url: config.url ?? '',
      body,
    })
    const status = nextResponse.status ?? 200
    const response: AxiosResponse = {
      data: nextResponse.data,
      status,
      statusText: status >= 400 ? 'ERR' : 'OK',
      headers: {},
      config: config as InternalAxiosRequestConfig,
    }
    if (status >= 400) {
      throw new AxiosError('Request failed', String(status), config, null, response)
    }
    return response
  }
  apiClient.defaults.adapter = adapter
}

installAdapter()

function makePlan(): StoryboardPlan {
  return {
    task_id: 'task_1',
    shots: [],
    captions: [
      {
        id: 'cap_new_1',
        task_id: 'task_1',
        shot_id: null,
        start_ms: 0,
        end_ms: 2000,
        text: '新字幕一',
        style: {},
        enabled: true,
        source: 'manual',
      },
      {
        id: 'cap_new_2',
        task_id: 'task_1',
        shot_id: null,
        start_ms: 2000,
        end_ms: 4000,
        text: '新字幕二',
        style: {},
        enabled: false,
        source: 'manual',
      },
    ],
    captions_srt: '1\n00:00:00,000 --> 00:00:02,000\n新字幕一\n',
  }
}

function reset(next: { status?: number; data: unknown }): void {
  requests = []
  nextResponse = next
}

describe('digitalStoryboard captions api 契约', () => {
  it('replaceCaptions 用 PUT 提交 /mv/tasks/{taskId}/captions，body 为 {captions}', async () => {
    const plan = makePlan()
    reset({ data: plan })
    const captions = [
      { start_ms: 0, end_ms: 2000, text: '新字幕一', enabled: true, source: 'manual' },
      { start_ms: 2000, end_ms: 4000, text: '新字幕二' },
    ]

    const res = await replaceCaptions('task_1', captions)

    expect(requests).toHaveLength(1)
    expect(requests[0].method).toBe('put')
    expect(requests[0].url).toBe('/mv/tasks/task_1/captions')
    expect(requests[0].body).toEqual({ captions })
    expect(res).toEqual(plan)
  })

  it('replaceCaptions 允许空数组（删除最后一条字幕）', async () => {
    const plan = { task_id: 'task_1', shots: [], captions: [], captions_srt: '' }
    reset({ data: plan })

    const res = await replaceCaptions('task_1', [])

    expect(requests[0].method).toBe('put')
    expect(requests[0].url).toBe('/mv/tasks/task_1/captions')
    expect(requests[0].body).toEqual({ captions: [] })
    expect(res.captions).toEqual([])
  })

  it('patchCaption 用 PATCH 提交单条字幕，只传改动字段并丢弃 undefined', async () => {
    const plan = makePlan()
    reset({ data: plan })

    const res = await patchCaption('task_1', 'cap_1', {
      text: '改后的文案',
      start_ms: 1500,
      end_ms: undefined,
      enabled: false,
    })

    expect(requests).toHaveLength(1)
    expect(requests[0].method).toBe('patch')
    expect(requests[0].url).toBe('/mv/tasks/task_1/captions/cap_1')
    expect(requests[0].body).toEqual({ text: '改后的文案', start_ms: 1500, enabled: false })
    expect(requests[0].body).not.toHaveProperty('end_ms')
    expect(res).toEqual(plan)
  })

  it('patchCaption 仅切换 enabled 时 body 只有 enabled', async () => {
    reset({ data: makePlan() })

    await patchCaption('task_1', 'cap_2', { enabled: true })

    expect(requests[0].body).toEqual({ enabled: true })
  })

  it('后端 detail.message 透出为 ApiError.message（replaceCaptions 422 重叠）', async () => {
    reset({
      status: 422,
      data: { detail: { code: 'digital_caption_overlap', message: '字幕时间与相邻字幕重叠' } },
    })

    const err = await replaceCaptions('task_1', [
      { start_ms: 0, end_ms: 3000, text: '重叠' },
    ]).catch((e) => e)

    expect(err).toBeInstanceOf(ApiError)
    expect(err.status).toBe(422)
    expect(err.code).toBe('digital_caption_overlap')
    expect(err.message).toBe('字幕时间与相邻字幕重叠')
  })

  it('后端 detail.message 透出为 ApiError.message（patchCaption 404 不存在）', async () => {
    reset({ status: 404, data: { detail: { code: 'digital_caption_not_found', message: '字幕不存在' } } })

    const err = await patchCaption('task_1', 'missing', { text: 'x' }).catch((e) => e)

    expect(err).toBeInstanceOf(ApiError)
    expect(err.status).toBe(404)
    expect(err.code).toBe('digital_caption_not_found')
    expect(err.message).toBe('字幕不存在')
  })

  it('写成功返回完整 storyboard（shots / captions / captions_srt）供前端整体替换', async () => {
    const plan = makePlan()
    plan.shots = [
      {
        id: 'shot_1',
        task_id: 'task_1',
        seq: 1,
        shot_type: 'presenter',
        start_ms: 0,
        end_ms: 4000,
        script_text: '开场白',
        visual_brief: '',
        caption_text: '新字幕一',
        asset_requests: [],
        reason: '',
        status: 'planned',
        image_path: null,
        video_path: null,
        image_url: null,
        video_url: null,
        error_code: null,
        error_message: null,
      },
    ]
    reset({ data: plan })

    const res = await patchCaption('task_1', 'cap_1', { end_ms: 3000 })

    expect(res.shots).toHaveLength(1)
    expect(res.captions).toHaveLength(2)
    expect(res.captions[0].id).toBe('cap_new_1')
    expect(res.captions_srt).toContain('00:00:00,000 --> 00:00:02,000')
  })
})
