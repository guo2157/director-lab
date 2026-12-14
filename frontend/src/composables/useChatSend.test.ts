import { describe, expect, it } from 'vitest'
import type { AgentMessage } from '@/api/agent'
import {
  findReply,
  findReplyByClientMsgId,
  isSameSession,
  newClientMessageId,
  optimisticMessage,
  postChat,
  waitForReply,
} from './useChatSend'

function msg(partial: Partial<AgentMessage> & Pick<AgentMessage, 'id' | 'role'>): AgentMessage {
  return {
    session_id: 's1',
    content: '',
    payload: null,
    attachment_id: null,
    seq: 1,
    created_at: '2026-12-11T10:00:00',
    ...partial,
  } as AgentMessage
}

describe('useChatSend 纯内核', () => {
  it('newClientMessageId 每次不同', () => {
    const a = newClientMessageId()
    const b = newClientMessageId()
    expect(a).toBeTruthy()
    expect(a).not.toBe(b)
  })

  it('postChat 把 client_msg_id 放进请求体并走 /chat 端点', async () => {
    const seen: Array<{ url: string; body: unknown }> = []
    const poster = async (url: string, body: unknown) => {
      seen.push({ url, body })
      return {
        user_message: msg({ id: 'u1', role: 'user' }),
        assistant_message: msg({ id: 'a1', role: 'assistant' }),
      }
    }
    await postChat('s1', { content: '你好', client_msg_id: 'cm-1' }, { poster: poster as never })
    expect(seen).toHaveLength(1)
    const { url, body } = seen[0]
    expect(url).toBe('/agent/sessions/s1/chat')
    expect(body).toMatchObject({ content: '你好', client_msg_id: 'cm-1' })
  })

  it('findReply 按 payload.reply_to 关联回复', () => {
    const list = [
      msg({ id: 'u1', role: 'user' }),
      msg({ id: 'a1', role: 'assistant', payload: { reply_to: 'u0' } }),
      msg({ id: 'a2', role: 'assistant', payload: { reply_to: 'u1' } }),
    ]
    expect(findReply(list, 'u1')?.id).toBe('a2')
    expect(findReply(list, 'u9')).toBeNull()
  })

  it('findReplyByClientMsgId 先定位 user 消息再找回复（超时恢复路径）', () => {
    const list = [
      msg({ id: 'u1', role: 'user', client_msg_id: 'cm-1' }),
      msg({ id: 'a1', role: 'assistant', payload: { reply_to: 'u1' } }),
    ]
    expect(findReplyByClientMsgId(list, 'cm-1')?.id).toBe('a1')
    expect(findReplyByClientMsgId(list, 'cm-x')).toBeNull()
  })

  it('waitForReply 轮询直到回复出现', async () => {
    const snapshots = [
      [msg({ id: 'u1', role: 'user', client_msg_id: 'cm-1' })],
      [
        msg({ id: 'u1', role: 'user', client_msg_id: 'cm-1' }),
        msg({ id: 'a1', role: 'assistant', payload: { reply_to: 'u1' } }),
      ],
    ]
    let i = 0
    const reply = await waitForReply({
      sessionId: 's1',
      clientMsgId: 'cm-1',
      intervalMs: 1,
      timeoutMs: 1000,
      fetchLatest: async () => snapshots[Math.min(i++, snapshots.length - 1)],
      sleep: async () => {},
    })
    expect(reply?.id).toBe('a1')
  })

  it('waitForReply 超时返回 null（前端据此显示「重试」）', async () => {
    let t = 0
    const reply = await waitForReply({
      sessionId: 's1',
      clientMsgId: 'cm-1',
      intervalMs: 10,
      timeoutMs: 30,
      fetchLatest: async () => [],
      sleep: async (ms) => {
        t += ms
      },
      now: () => t,
    })
    expect(reply).toBeNull()
  })

  it('optimisticMessage 带 client_msg_id，重试可复用同一键', () => {
    const m = optimisticMessage({ sessionId: 's1', content: '你好', clientMsgId: 'cm-9' })
    expect(m.id).toBe('local-cm-9')
    expect((m.payload as Record<string, unknown>).client_msg_id).toBe('cm-9')
    expect(m.seq).toBe(-1)
  })

  it('isSameSession 做会话守卫（FX7 不串台）', () => {
    expect(isSameSession('a', 'a')).toBe(true)
    expect(isSameSession('a', 'b')).toBe(false)
    expect(isSameSession(null, 'a')).toBe(false)
  })
})
