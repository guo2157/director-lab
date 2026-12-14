import { describe, expect, it } from 'vitest'
import type { AgentMessage } from '@/api/agent'
import { chatMessages, isChatMessage } from './helpers'

function msg(role: string, seq: number): AgentMessage {
  return {
    id: `m${seq}`,
    session_id: 's1',
    role,
    content: role === 'tool_event' ? '' : `内容 ${seq}`,
    payload: null,
    attachment_id: null,
    seq,
    created_at: '2026-12-11T10:00:00',
  }
}

describe('chatMessages（FX1 消息区只渲染对话正文）', () => {
  it('过滤掉 tool_event / approval 审计行', () => {
    const input = [
      msg('user', 1),
      msg('tool_event', 2),
      msg('assistant', 3),
      msg('approval', 4),
      msg('tool_event', 5),
      msg('assistant', 6),
    ]
    const out = chatMessages(input)
    expect(out.map((m) => m.seq)).toEqual([1, 3, 6])
    expect(out.every((m) => m.role === 'user' || m.role === 'assistant')).toBe(true)
  })

  it('系统消息也不进气泡', () => {
    expect(isChatMessage(msg('system', 1))).toBe(false)
    expect(isChatMessage(msg('user', 2))).toBe(true)
    expect(isChatMessage(msg('assistant', 3))).toBe(true)
  })

  it('保持原有顺序（不排序、不去重）', () => {
    const input = [msg('assistant', 9), msg('user', 2), msg('assistant', 5)]
    expect(chatMessages(input).map((m) => m.seq)).toEqual([9, 2, 5])
  })
})
