/**
 * 审核卡片（ReviewTimeline）的领域/对象/参数展示纯函数，便于单测。
 * 后端 review_confirmation.to_card 会透传 domain / domain_label 与 params（参数卡）。
 */

export const DOMAIN_LABELS: Record<string, string> = {
  drama: '📝 短剧',
  music: '🎵 音乐',
  mv: '🎬 MV',
  talking: '🗣️ 数字人口播',
  sing: '🎤 数字人唱歌',
  voice: '🎙️ 音色配置',
  general: '💬 对话',
}

export const TARGET_LABELS: Record<string, string> = {
  script: '剧本',
  music_lyrics: '歌词',
  music_params: '歌曲参数',
  mv_params: 'MV 参数',
  mv_keyframes: 'MV 关键帧',
  talking_params: '口播参数',
  talking_review: '口播母版',
  sing_params: '唱歌参数',
  sing_review: '唱歌关键帧',
  voice_clone: '克隆音色',
  voice_custom: '系统音色绑定',
}

const STYLE_LABELS: Record<string, string> = {
  pop: '流行', folk: '民谣', rock: '摇滚', rnb: 'R&B', bel_canto: '美声',
}
const MOOD_LABELS: Record<string, string> = {
  gentle: '温柔', happy: '欢快', sad: '伤感', passionate: '激情',
}
const MOTION_LABELS: Record<string, string> = {
  subtle: '小幅', moderate: '适中', large: '大幅',
}

/** 领域标签：优先后端 domain_label，其次按 domain 兜底 */
export function domainLabelOf(domain?: string | null, domainLabel?: string | null): string | null {
  if (domainLabel) return domainLabel
  if (domain && DOMAIN_LABELS[domain]) return DOMAIN_LABELS[domain]
  return null
}

/** 审核对象/参数中文名称（带版本号） */
export function targetLabelFor(targetType?: string | null, targetVersion?: number | null): string {
  const base = (targetType && TARGET_LABELS[targetType]) || targetType || '对象'
  if (!targetVersion) return `${base}草稿`
  return `${base}第 ${targetVersion} 版`
}

/** 从结构化 params 提炼展示行（口播 talking_params / 唱歌 sing_params） */
export function paramRows(params: Record<string, unknown> | null | undefined): Array<{ k: string; v: string }> {
  if (!params || typeof params !== 'object') return []
  const p = params
  const rows: Array<{ k: string; v: string }> = []

  const audio = (p.audio as Record<string, unknown> | undefined) ?? {}
  const audioKind = String(audio.kind ?? p.audio_source ?? p.source ?? '')
  if (audioKind) {
    const label =
      audioKind === 'music'
        ? `音乐历史《${String(audio.name ?? '歌曲')}》`
        : audioKind === 'upload'
          ? '上传音频'
          : audioKind === 'tts'
            ? 'TTS 合成'
            : audioKind
    rows.push({ k: '音频来源', v: label })
  }
  const script = String(p.script ?? '')
  if (script) rows.push({ k: '文案字数', v: `共 ${script.length} 字` })
  const voice = String(p.voice_name ?? p.voice_library_id ?? '')
  if (voice) rows.push({ k: '音色', v: voice })
  const avatar = String(p.avatar_name ?? '')
  if (avatar) rows.push({ k: '数字人', v: avatar })
  const refs = p.reference_ids as unknown[] | undefined
  if (Array.isArray(refs) && refs.length) rows.push({ k: '参考图', v: `${refs.length} 张` })
  const style = String(p.singing_style ?? '')
  if (style) rows.push({ k: '演唱风格', v: STYLE_LABELS[style] ?? style })
  const mood = String(p.singing_mood ?? '')
  if (mood) rows.push({ k: '情绪', v: MOOD_LABELS[mood] ?? mood })
  const motion = String(p.motion_level ?? '')
  if (motion) rows.push({ k: '动作幅度', v: MOTION_LABELS[motion] ?? motion })
  const aspect = String(p.aspect_ratio ?? '')
  if (aspect) rows.push({ k: '画幅', v: aspect })
  const review = String(p.review_mode ?? '')
  if (review) rows.push({ k: '审核方式', v: review === 'manual' ? '手动审核' : '自动继续' })
  return rows
}
