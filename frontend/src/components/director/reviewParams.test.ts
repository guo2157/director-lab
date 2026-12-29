import { describe, it, expect } from 'vitest'
import { domainLabelOf, targetLabelFor, paramRows } from './reviewParams'

describe('domainLabelOf', () => {
  it('优先使用后端 domain_label', () => {
    expect(domainLabelOf('sing', '🎤 数字人唱歌')).toBe('🎤 数字人唱歌')
  })
  it('缺 domain_label 时按 domain 兜底', () => {
    expect(domainLabelOf('talking')).toBe('🗣️ 数字人口播')
    expect(domainLabelOf('sing')).toBe('🎤 数字人唱歌')
    expect(domainLabelOf('voice')).toBe('🎙️ 音色配置')
  })
  it('未知领域返回 null', () => {
    expect(domainLabelOf('unknown')).toBeNull()
    expect(domainLabelOf(null)).toBeNull()
  })
})

describe('targetLabelFor', () => {
  it('口播/唱歌参数卡中文标签', () => {
    expect(targetLabelFor('talking_params', null)).toBe('口播参数草稿')
    expect(targetLabelFor('sing_params', 2)).toBe('唱歌参数第 2 版')
    expect(targetLabelFor('voice_clone', null)).toBe('克隆音色草稿')
  })
  it('剧本仍按原逻辑', () => {
    expect(targetLabelFor('script', 1)).toBe('剧本第 1 版')
  })
  it('未知类型回退为原始 target_type', () => {
    expect(targetLabelFor('weird_type', null)).toBe('weird_type草稿')
  })
})

describe('paramRows', () => {
  it('口播参数卡（TTS，无 params 时为空）', () => {
    expect(paramRows(null)).toEqual([])
  })
  it('唱歌参数卡结构化行', () => {
    const rows = paramRows({
      audio: { kind: 'music', name: '夏日' },
      reference_ids: ['a', 'b'],
      singing_style: 'rock',
      singing_mood: 'passionate',
      motion_level: 'large',
      aspect_ratio: '16:9',
    })
    const map = Object.fromEntries(rows.map((r) => [r.k, r.v]))
    expect(map['音频来源']).toBe('音乐历史《夏日》')
    expect(map['参考图']).toBe('2 张')
    expect(map['演唱风格']).toBe('摇滚')
    expect(map['情绪']).toBe('激情')
    expect(map['动作幅度']).toBe('大幅')
    expect(map['画幅']).toBe('16:9')
  })
  it('口播参数卡（上传音频 + 文案字数 + 音色 + 审核）', () => {
    const rows = paramRows({
      audio: { kind: 'upload' },
      script: '你好世界',
      voice_name: 'Cherry',
      review_mode: 'manual',
    })
    const map = Object.fromEntries(rows.map((r) => [r.k, r.v]))
    expect(map['音频来源']).toBe('上传音频')
    expect(map['文案字数']).toBe('共 4 字')
    expect(map['音色']).toBe('Cherry')
    expect(map['审核方式']).toBe('手动审核')
  })
  it('未知枚举原样透出', () => {
    const rows = paramRows({ singing_style: 'jazz' })
    expect(rows.find((r) => r.k === '演唱风格')?.v).toBe('jazz')
  })
})
