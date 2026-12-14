/**
 * 统一的对话发送内核（FX3 / FX7）。
 *
 * 背景（两条真实缺陷）：
 * 1. 一次 /chat 串起意图识别、摘要压缩、主回复三次 LLM 调用（最长数分钟），
 *    前端 180 秒超时后判定失败、把原文放回输入框；服务端还在跑时用户再点发送，
 *    同一个生成/审批申请就被执行两次。
 * 2. 响应到达时直接 push 到当前消息列表，没核对发起请求的会话是否仍是当前会话，
 *    切到 B 会话后 A 的回复会显示在 B 里。
 *
 * 这里只放与 UI 框架无关的纯逻辑（可单测），视图与 store 共用同一份：
 * - newClientMessageId：请求幂等键；
 * - postChat：发请求（带 client_msg_id 与后端预算对应的超时）；
 * - findReply / waitForReply：超时或 409 后按 reply_to 轮询真实回复；
 * - optimisticMessage / pendingMarked：乐观消息与「仍在处理」标记。
 */
import { post } from '@/api/client'
import { listMessages } from '@/api/agent'
import type { AgentMessage } from '@/api/agent'

/** 后端 agent_chat_total_budget_seconds 默认 150，前端超时必须更大 */
export const CHAT_BUDGET_MS = 150_000
export const CHAT_TIMEOUT_MS = CHAT_BUDGET_MS + 30_000

export function newClientMessageId(): string {
  const c = globalThis.crypto as Crypto | undefined
  if (c?.randomUUID) return c.randomUUID()
  return `cm-${Date.now()}-${Math.random().toString(16).slice(2, 10)}`
}

export interface ChatPostBody {
  content?: string
  action?: string
  project_id?: string
  expected_stage?: string
  attachments?: { id: string; name: string }[]
  client_msg_id?: string
}

export interface ChatPostResult {
  user_message: AgentMessage
  assistant_message: AgentMessage
  idempotent_replay?: boolean
}

export interface PostChatOptions {
  timeoutMs?: number
  /** 测试注入点：默认走真实 /chat 接口 */
  poster?: (url: string, body: ChatPostBody, options: { timeout: number }) => Promise<ChatPostResult>
}

/** 发送 /chat 请求（统一入口：视图与 store 都走这里） */
export function postChat(
  sessionId: string,
  body: ChatPostBody,
  options: PostChatOptions = {},
): Promise<ChatPostResult> {
  const timeout = options.timeoutMs ?? CHAT_TIMEOUT_MS
  const poster =
    options.poster ??
    ((url, payload, opts) => post<ChatPostResult>(url, payload, { timeout: opts.timeout }))
  return poster(`/agent/sessions/${sessionId}/chat`, body, { timeout })
}

/** 从消息列表中找到针对该 user 消息的助手回复（后端 payload.reply_to） */
export function findReply(
  list: AgentMessage[] | undefined | null,
  userMsgId: string,
): AgentMessage | null {
  if (!list || !userMsgId) return null
  return (
    list.find(
      (m) =>
        m.role === 'assistant' &&
        (m.payload as Record<string, unknown> | null)?.reply_to === userMsgId,
    ) ?? null
  )
}

/** 按 client_msg_id 找到服务端落库的那条 user 消息（FX3 恢复用） */
export function findUserByClientMsgId(
  list: AgentMessage[] | undefined | null,
  clientMsgId: string,
): AgentMessage | null {
  if (!list || !clientMsgId) return null
  return (
    list.find(
      (m) =>
        m.role === 'user' &&
        (m as AgentMessage & { client_msg_id?: string | null }).client_msg_id === clientMsgId,
    ) ?? null
  )
}

/** 按 client_msg_id 找到对应的助手回复（先定位 user 消息，再按 reply_to 关联） */
export function findReplyByClientMsgId(
  list: AgentMessage[] | undefined | null,
  clientMsgId: string,
): AgentMessage | null {
  const user = findUserByClientMsgId(list, clientMsgId)
  if (!user) return null
  return findReply(list, user.id)
}

export interface WaitReplyOptions {
  sessionId: string
  userMsgId?: string
  clientMsgId?: string
  intervalMs?: number
  timeoutMs?: number
  fetchLatest?: (sessionId: string) => Promise<AgentMessage[]>
  sleep?: (ms: number) => Promise<void>
  now?: () => number
}

const defaultSleep = (ms: number) => new Promise<void>((r) => setTimeout(r, ms))

async function defaultFetchLatest(sessionId: string): Promise<AgentMessage[]> {
  const res = await listMessages(sessionId, {
    latest: true,
    page_size: 200,
    roles: 'user,assistant',
  })
  return res.items ?? []
}

/**
 * 超时 / 网络错误 / 409 chat_in_progress 之后等待真实回复。
 * 找到 → 返回助手消息；超过 timeoutMs（默认 后端预算 + 60 秒）→ 返回 null（前端显示「重试」）。
 */
export async function waitForReply(options: WaitReplyOptions): Promise<AgentMessage | null> {
  const interval = options.intervalMs ?? 3000
  const timeoutMs = options.timeoutMs ?? CHAT_BUDGET_MS + 60_000
  const now = options.now ?? (() => Date.now())
  const fetchLatest = options.fetchLatest ?? defaultFetchLatest
  const sleep = options.sleep ?? defaultSleep
  const deadline = now() + timeoutMs
  for (;;) {
    const list = await fetchLatest(options.sessionId)
    const found = options.userMsgId
      ? findReply(list, options.userMsgId)
      : findReplyByClientMsgId(list, options.clientMsgId ?? '')
    if (found) return found
    if (now() >= deadline) return null
    await sleep(interval)
  }
}

export interface OptimisticOptions {
  sessionId: string
  content: string
  attachments?: { id: string; name: string }[]
  clientMsgId: string
  optimisticId?: string
}

/** 乐观用户消息：本地 id + client_msg_id（重试复用同一个键，后端据此不重复执行） */
export function optimisticMessage(options: OptimisticOptions): AgentMessage {
  return {
    id: options.optimisticId ?? `local-${options.clientMsgId}`,
    session_id: options.sessionId,
    role: 'user',
    content: options.content,
    payload: options.attachments?.length
      ? { attachments: options.attachments.map((a) => ({ ...a })), client_msg_id: options.clientMsgId }
      : { client_msg_id: options.clientMsgId },
    attachment_id: null,
    seq: -1,
    created_at: new Date().toISOString(),
  } as AgentMessage
}

/** 会话守卫（FX7）：响应只能写回发起它的会话 */
export function isSameSession(originSessionId: string | null | undefined, activeSessionId: string | null | undefined): boolean {
  return !!originSessionId && originSessionId === activeSessionId
}
