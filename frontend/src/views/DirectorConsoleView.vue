<script setup lang="ts">
/**
 * 导演台（会话工作台）。
 *
 * 布局：PageHeader（compact 单行操作条：当前会话 + 模型 + 主操作「新建会话」）
 *      + 三栏：会话导航 / 消息流（含审核时间线 + 输入区）/ 任务上下文。
 *
 * 本文件只保留数据获取、SSE 订阅与状态机；呈现层拆到 components/director/。
 */
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useMessage } from 'naive-ui'
import { NButton, NIcon, NSelect } from 'naive-ui'
import {
  ArrowDownOutline,
  ChatbubblesOutline,
  ChevronBack,
  ChevronForward,
  SparklesOutline,
} from '@vicons/ionicons5'
import { ApiError, get, post } from '@/api/client'
import {
  archiveSession,
  createSession,
  deleteSession,
  executeApproval,
  listApprovals,
  listMessages,
  listReviews,
  listSessions,
  MAX_ATTACHMENTS,
  registerAssetAsAttachment,
  resolveApproval,
  resolveReview,
  restoreSession,
  updateSession,
} from '@/api/agent'
import type { AgentApproval, AgentAttachment, AgentMessage, AgentSession, ReviewCard } from '@/api/agent'
import { listJobs } from '@/api/jobs'
import { useTaskEvents } from '@/composables/useTaskEvents'
import {
  CHAT_TIMEOUT_MS,
  isSameSession,
  newClientMessageId,
  optimisticMessage,
  postChat,
  waitForReply,
} from '@/composables/useChatSend'
import { onWorkspaceEvent } from '@/composables/useWorkspaceEvents'
import PageHeader from '@/components/ui/PageHeader.vue'
import StatusTag from '@/components/ui/StatusTag.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import ErrorRetry from '@/components/ui/ErrorRetry.vue'
import SkeletonList from '@/components/ui/SkeletonList.vue'
import SessionRail from '@/components/director/SessionRail.vue'
import MessageStream from '@/components/director/MessageStream.vue'
import ChatComposer from '@/components/director/ChatComposer.vue'
import ProducerActionBar from '@/components/director/ProducerActionBar.vue'
import ContextSidebar from '@/components/director/ContextSidebar.vue'
import { useAgentGoalStore } from '@/stores/agentGoal'
import { nextStepOf, taskCardsOf, type ArtifactItem, type AssetRef, type NextStepButton } from '@/components/director/helpers'
import { retryMusicTask } from '@/api/music'
import type { ProjectBrief } from '@/components/director/types'

const goalStore = useAgentGoalStore()
const message = useMessage()
const route = useRoute()
const router = useRouter()

// --- 面板折叠 ---
const sessionsCollapsed = ref(typeof window !== 'undefined' && window.matchMedia('(max-width: 768px)').matches)
// 任务上下文栏默认收起，由用户按需展开（展开后覆盖/挤压聊天区由布局处理）
const contextCollapsed = ref(true)

// --- 左栏：历史会话导航（唯一职责：找到/切换/管理会话） ---
const sessions = ref<AgentSession[]>([])
const sessionsLoading = ref(false)
const sessionsError = ref('')
const activeSessionId = ref<string | null>(null)
const activeSession = computed(
  () => sessions.value.find((s) => s.id === activeSessionId.value) ?? null,
)

/** 空会话引导：点击即填入输入框并聚焦，减少从零开始写的成本 */
const quickPrompts = [
  '帮我把这一场拆成分镜',
  '看看当前项目的镜头进度',
  '为这个场景生成一张风格参考图',
]
const composerRef = ref<{ focus: () => void } | null>(null)

function usePrompt(prompt: string) {
  inputText.value = prompt
  composerRef.value?.focus()
}

/** 流程条常用短语：直接发送到对话，不需要用户再按回车 */
async function sendQuickPhrase(text: string) {
  if (!activeSessionId.value || sending.value) return
  const draft = inputText.value
  inputText.value = text
  await send()
  // 发送链路会清空输入框；若用户原本有草稿，发送后还原，避免丢内容
  if (draft.trim()) inputText.value = draft
}

async function loadSessions() {
  sessionsLoading.value = true
  sessionsError.value = ''
  try {
    const res = await listSessions({ page_size: 50 })
    sessions.value = res.items
    // 未选中、或选中的会话已失效（归档/删除）时，自动选中第一个可用会话；
    // 否则输入框会因 activeSessionId 为空而永久禁用，用户会误以为页面坏了
    const stillExists = sessions.value.some((s) => s.id === activeSessionId.value)
    if (!stillExists) {
      activeSessionId.value = sessions.value[0]?.id ?? null
    }
  } catch (e) {
    sessionsError.value = e instanceof Error ? e.message : String(e)
    message.error(`加载会话列表失败: ${sessionsError.value}`)
  } finally {
    sessionsLoading.value = false
  }
}

/*
 * 已归档会话。
 * 归档与删除是两条路径：归档（POST /archive）保留消息、可恢复；
 * 删除（DELETE）物理清理会话与上下文，不会再出现在这里。
 */
const archivedSessions = ref<AgentSession[]>([])
const archivedLoading = ref(false)

async function loadArchivedSessions() {
  if (archivedLoading.value) return
  archivedLoading.value = true
  try {
    const res = await listSessions({ include_archived: true, page_size: 100 })
    archivedSessions.value = (res.items ?? []).filter((s) => s.status === 'archived')
  } catch {
    // 归档列表是辅助入口，失败不打断主流程
    archivedSessions.value = []
  } finally {
    archivedLoading.value = false
  }
}

async function restoreArchivedSession(s: AgentSession) {
  try {
    await restoreSession(s.id)
    await Promise.all([loadSessions(), loadArchivedSessions()])
    activeSessionId.value = s.id
    message.success(`已恢复会话「${s.title}」`)
  } catch (e) {
    message.error(`恢复会话失败: ${e instanceof Error ? e.message : String(e)}`)
  }
}

async function newSession() {
  try {
    const s = await createSession({ title: '新会话' })
    sessions.value.unshift(s)
    activeSessionId.value = s.id
    // 手机端新建会话后自动收起，回到聊天布局
    if (window.matchMedia('(max-width: 768px)').matches) sessionsCollapsed.value = true
  } catch (e) {
    message.error(`创建会话失败: ${e instanceof Error ? e.message : String(e)}`)
  }
}

/** 选择会话：手机端选择后自动收起会话浮层，回到聊天布局 */
function selectSession(s: AgentSession) {
  activeSessionId.value = s.id
  if (window.matchMedia('(max-width: 768px)').matches) sessionsCollapsed.value = true
}

async function renameSession(s: AgentSession, title: string) {
  try {
    const updated = await updateSession(s.id, { title })
    const idx = sessions.value.findIndex((item) => item.id === updated.id)
    if (idx >= 0) sessions.value[idx] = updated
  } catch (e) {
    message.error(`重命名失败: ${e instanceof Error ? e.message : String(e)}`)
  }
}

async function archiveCurrentSession(s: AgentSession) {
  try {
    await archiveSession(s.id)
    // 归档是软删除：消息保留，刷新归档列表让用户能立刻在同屏恢复
    await Promise.all([loadSessions(), loadArchivedSessions()])
    if (activeSessionId.value === s.id) {
      activeSessionId.value = sessions.value[0]?.id ?? null
      messages.value = []
    }
    message.success(`已归档「${s.title}」，可在「已归档」中恢复`)
  } catch (e) {
    message.error(`归档失败: ${e instanceof Error ? e.message : String(e)}`)
  }
}

/** 删除：物理删除会话及其全部对话上下文，不进入归档 */
async function removeSession(s: AgentSession) {
  try {
    await deleteSession(s.id)
    await Promise.all([loadSessions(), loadArchivedSessions()])
    if (activeSessionId.value === s.id) {
      activeSessionId.value = sessions.value[0]?.id ?? null
      messages.value = []
    }
    message.success('会话及对话上下文已删除')
  } catch (e) {
    message.error(`删除失败: ${e instanceof Error ? e.message : String(e)}`)
  }
}

// --- 中栏：对话与执行主区 ---
const messages = ref<AgentMessage[]>([])
const messagesLoading = ref(false)
const messagesError = ref('')

// --- 统一任务卡片：消费 assistant payload.task_card + /api/tasks/events SSE（单卡片动态更新，不刷屏） ---
const { taskSnapshots, registerCard, connect: connectTaskEvents } = useTaskEvents()

/** 消息加载/新消息到达时注册卡片初始快照（SSE 事件在其上动态更新） */
watch(
  messages,
  () => {
    for (const m of messages.value) {
      for (const card of taskCardsOf(m)) registerCard(card)
    }
  },
  { deep: true },
)
/**
 * 生成结果回写：后端在生成任务终态时把产出图片写成一条会话消息，
 * 因此收到任务终态事件后需重新拉取消息，气泡里才会出现结果图。
 */
const settledTaskIds = new Set<string>()
watch(
  taskSnapshots,
  (snaps) => {
    let needReload = false
    for (const [tid, snap] of Object.entries(snaps)) {
      // 仅响应真实事件：registerCard 的初始卡片没有 lastEvent，避免加载历史时重复拉取
      if (!snap?.lastEvent) continue
      if (!['completed', 'failed', 'cancelled'].includes(snap.status ?? '')) continue
      if (settledTaskIds.has(tid)) continue
      settledTaskIds.add(tid)
      needReload = true
    }
    if (needReload && activeSessionId.value && !sending.value) {
      void loadMessages(activeSessionId.value)
    }
  },
  { deep: true },
)
onMounted(() => {
  connectTaskEvents()
  void loadArchivedSessions()
})

const inputText = ref('')
/** 本轮待发送的参考图（多图参考生图 / 生视频），发送成功后清空 */
const attachments = ref<AgentAttachment[]>([])
/** 正在转存为参考图附件的图片资产 id（防重复点击） */
const assetVideoPending = ref<Set<string>>(new Set())

/**
 * 图片气泡「用这张图生成视频」：把已生成图片重新上传为参考图附件（复用 /attachments），
 * 写入输入框附件并聚焦输入框；不弹确认框、不改写输入文案，由用户补充描述后发送。
 */
async function useImageForVideo(asset: AssetRef) {
  const sid = activeSessionId.value
  if (!sid || assetVideoPending.value.has(asset.asset_id)) return
  if (attachments.value.length >= MAX_ATTACHMENTS) {
    message.warning(`最多上传 ${MAX_ATTACHMENTS} 个附件`)
    return
  }
  assetVideoPending.value = new Set(assetVideoPending.value).add(asset.asset_id)
  try {
    const item = await registerAssetAsAttachment(sid, asset.asset_id, asset.name)
    // 上传期间切换会话：不把附件写进另一个会话的输入框
    if (activeSessionId.value !== sid) return
    if (attachments.value.length >= MAX_ATTACHMENTS) {
      message.warning(`最多上传 ${MAX_ATTACHMENTS} 个附件`)
      return
    }
    attachments.value = [...attachments.value, item]
    composerRef.value?.focus()
  } catch (e) {
    message.error(`转为参考图失败：${e instanceof ApiError ? e.message : String(e)}`)
  } finally {
    const next = new Set(assetVideoPending.value)
    next.delete(asset.asset_id)
    assetVideoPending.value = next
  }
}
/**
 * FX7：发送锁按会话隔离——A 会话等回复时，B 会话不该被锁住。
 * `sending` 保留为「当前会话是否在发送」的派生值，模板语义不变。
 */
const sendingSessionIds = ref<Set<string>>(new Set())
const sending = computed(() => sendingSessionIds.value.has(activeSessionId.value ?? ''))
function markSending(sid: string): void {
  const next = new Set(sendingSessionIds.value)
  next.add(sid)
  sendingSessionIds.value = next
}
function clearSending(sid: string): void {
  const next = new Set(sendingSessionIds.value)
  next.delete(sid)
  sendingSessionIds.value = next
}
/** FX3：超时后仍在处理的消息（重试复用同一个 client_msg_id，后端幂等不会重复执行） */
const pendingRetry = ref<{
  sessionId: string
  content: string
  attachments: AgentAttachment[]
  clientMsgId: string
} | null>(null)
const scrollEl = ref<HTMLElement | null>(null)
/** 用户是否在底部附近：仅在底部时才自动跟随新消息，尊重浏览历史位置 */
const nearBottom = ref(true)

function onScroll() {
  const el = scrollEl.value
  if (!el) return
  nearBottom.value = el.scrollHeight - el.scrollTop - el.clientHeight < 80
}

function focusGoalMessage(goalId: string) {
  const idx = messages.value.findIndex(
    (m) => m.role === 'assistant' && (m.payload as Record<string, unknown> | null)?.goal_id === goalId,
  )
  if (idx >= 0) {
    const el = document.querySelector(`[data-msg-id="${messages.value[idx].id}"]`)
    if (el) el.scrollIntoView({ behavior: 'smooth', block: 'center' })
  }
}
function scrollToBottom(force = false) {
  void nextTick(() => {
    if (!force && !nearBottom.value) return
    const el = scrollEl.value
    if (el) el.scrollTop = el.scrollHeight
  })
}

/** 有消息且已上滑时才显示「回到最新」按钮 */
const showJumpToBottom = computed(() => messages.value.length > 0 && !nearBottom.value)

async function loadMessages(sessionId: string) {
  messagesLoading.value = true
  messagesError.value = ''
  try {
    // FX1：按最新一页拉取（关联项目会话每轮会写 5-7 条审计行，三四十轮后
    // 按 seq asc 取第一页就只剩早期消息），并且只要对话正文
    const res = await listMessages(sessionId, {
      latest: true,
      page_size: 200,
      roles: 'user,assistant',
    })
    messages.value = res.items
    scrollToBottom(true)
  } catch (e) {
    messagesError.value = e instanceof Error ? e.message : String(e)
    message.error(`加载消息失败: ${messagesError.value}`)
  } finally {
    messagesLoading.value = false
  }
}

function retryMessages() {
  if (activeSessionId.value) void loadMessages(activeSessionId.value)
}

/** 重新拉取当前会话消息与项目上下文（产物回写、操作条刷新共用） */
function refreshMessages() {
  const sid = activeSessionId.value
  if (!sid) return
  void loadMessages(sid)
}

/**
 * 操作条发起任务后的在途轮询：项目内 running/queued 任务归零时刷新消息，
 * 作为 artifact.generated 事件之外的后备（事件断连时不至于停在旧画面）。
 */
const POLL_INTERVAL = 4000
const POLL_TIMEOUT = 10 * 60 * 1000
let pollTimer: ReturnType<typeof setInterval> | null = null
let pollDeadline = 0
let pollProjectId: string | null = null

function stopJobPolling() {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = null
  }
  pollProjectId = null
}

async function hasInflightJobs(projectId: string): Promise<boolean> {
  const [running, queued] = await Promise.all([
    listJobs({ project_id: projectId, status: 'running', page_size: 50 }),
    listJobs({ project_id: projectId, status: 'queued', page_size: 50 }),
  ])
  return (running.items?.length ?? 0) > 0 || (queued.items?.length ?? 0) > 0
}

function startJobPolling() {
  const pid = activeSession.value?.project_id
  if (!pid) return
  stopJobPolling()
  pollProjectId = pid
  pollDeadline = Date.now() + POLL_TIMEOUT
  pollTimer = setInterval(async () => {
    const current = pollProjectId
    if (!current) return
    if (Date.now() > pollDeadline) {
      stopJobPolling()
      return
    }
    try {
      if (await hasInflightJobs(current)) return
      stopJobPolling()
      if (activeSession.value?.project_id === current) {
        refreshMessages()
      }
    } catch {
      // 网络抖动忽略，下一轮继续
    }
  }, POLL_INTERVAL)
}

/**
 * 产物回写事件：后端在会话内写入生成结果消息后广播，
 * 命中当前会话即拉取消息，气泡内直接出现图片/视频画廊。
 */
let stopArtifactListener: (() => void) | null = null
/**
 * 发送期间收到、被暂缓补拉的会话（P27 / FX7）：
 * 后端后台写消息广播的是 session.message.created，发送中直接拉取会与本次请求的
 * 响应消息抢同一份列表，因此先记下，请求结束后按会话补拉一次。
 * 用 Set 记录：A、B 会话交替发送时不会互相覆盖。
 */
const pendingReloadSessionIds = ref<Set<string>>(new Set())
function markPendingReload(sid: string): void {
  const next = new Set(pendingReloadSessionIds.value)
  next.add(sid)
  pendingReloadSessionIds.value = next
}
function flushPendingReload(): void {
  const ids = pendingReloadSessionIds.value
  pendingReloadSessionIds.value = new Set()
  if (activeSessionId.value && ids.has(activeSessionId.value)) {
    void loadMessages(activeSessionId.value)
  }
}
onMounted(() => {
  stopArtifactListener = onWorkspaceEvent((ev) => {
    if (
      ev.event_type !== 'artifact.generated' &&
      ev.event_type !== 'task.card.created' &&
      ev.event_type !== 'session.message.created'
    )
      return
    const sid = typeof ev.session_id === 'string' ? ev.session_id : null
    if (!sid || sid !== activeSessionId.value) return
    // 发送中先暂缓，请求结束后统一补拉，避免中途刷新把乐观消息挤掉
    if (sendingSessionIds.value.has(sid)) {
      markPendingReload(sid)
      return
    }
    void loadMessages(sid)
  })
})
onUnmounted(() => {
  stopArtifactListener?.()
  stopArtifactListener = null
  stopJobPolling()
})

watch(activeSessionId, (id) => {
  messages.value = []
  messagesError.value = ''
  // 参考图按会话隔离存储，切换会话后旧的引用不可用
  attachments.value = []
   if (id) {
    void loadMessages(id)
    void goalStore.refreshActive(id)
  }
})

/** 思考过程展示：等待响应期间分阶段推进状态，响应到达后由最终消息体替换 */
const thinking = ref(false)
const thinkingSeconds = ref(0)
/**
 * FX10c：原来是「正在理解意图 / 查询项目 / 组织回复」的 2.5 秒轮播，
 * 三条都不是真实阶段（后端一次请求里没有可观测的阶段回调），纯装饰却会误导用户。
 * 改成中性文案 + 已等待秒数：诚实，且能一眼看出是不是卡住了。
 */
const thinkingStage = computed(() =>
  thinkingSeconds.value > 0 ? `处理中… 已等待 ${thinkingSeconds.value} 秒` : '处理中…',
)
let thinkingTimer: ReturnType<typeof setInterval> | null = null
function startThinking() {
  stopThinking()
  thinking.value = true
  thinkingSeconds.value = 0
  thinkingTimer = setInterval(() => {
    thinkingSeconds.value += 1
  }, 1000)
}
function stopThinking() {
  if (thinkingTimer) {
    clearInterval(thinkingTimer)
    thinkingTimer = null
  }
  thinking.value = false
}

/**
 * 把服务端返回的一对消息落进列表（FX7：只写发起请求的那个会话）。
 * 会话已经切走时什么都不写，切回来由 FX1 的加载逻辑拉取。
 */
function applyChatResult(
  originSessionId: string,
  optimisticId: string,
  res: { user_message: AgentMessage; assistant_message: AgentMessage },
): void {
  if (!isSameSession(originSessionId, activeSessionId.value)) return
  const idx = messages.value.findIndex((m) => m.id === optimisticId)
  if (idx >= 0) messages.value.splice(idx, 1, res.user_message)
  else if (!messages.value.some((m) => m.id === res.user_message.id)) messages.value.push(res.user_message)
  if (!messages.value.some((m) => m.id === res.assistant_message.id)) {
    messages.value.push(res.assistant_message)
  }
  scrollToBottom(true)
}

/** 超时/409 后仍在处理：把乐观消息标记为 pending，等真实回复（FX3） */
function markPendingOptimistic(optimisticId: string): void {
  const idx = messages.value.findIndex((m) => m.id === optimisticId)
  if (idx < 0) return
  const cur = messages.value[idx]
  messages.value.splice(idx, 1, {
    ...cur,
    payload: { ...((cur.payload as Record<string, unknown>) ?? {}), pending: true },
  })
}

/**
 * FX3 恢复：超时 / 网络错误 / 409 chat_in_progress 时不回滚、不回填输入框，
 * 每 3 秒按 client_msg_id → reply_to 找真实回复，最长等后端预算 + 60 秒。
 */
async function recoverPendingReply(
  originSessionId: string,
  clientMsgId: string,
  optimisticId: string,
): Promise<AgentMessage | null> {
  const reply = await waitForReply({ sessionId: originSessionId, clientMsgId })
  if (!reply) return null
  if (!isSameSession(originSessionId, activeSessionId.value)) return reply
  const idx = messages.value.findIndex((m) => m.id === optimisticId)
  if (idx >= 0) messages.value.splice(idx, 1, { ...messages.value[idx], payload: { ...((messages.value[idx].payload as Record<string, unknown>) ?? {}), pending: false } })
  if (!messages.value.some((m) => m.id === reply.id)) messages.value.push(reply)
  scrollToBottom(true)
  return reply
}

/** 重试：复用同一个 client_msg_id，后端幂等保证不会重复执行（FX3） */
async function retryPending(): Promise<void> {
  const p = pendingRetry.value
  if (!p || sendingSessionIds.value.has(p.sessionId)) return
  pendingRetry.value = null
  await sendPayload(p.sessionId, p.content, p.attachments, p.clientMsgId)
}

/** 下一步按钮直达：action / project_id / expected_stage 原样回传，后端校验阶段后执行 */
async function sendNextStep(button: NextStepButton) {
  const sid = activeSessionId.value
  if (!sid || sending.value) return
  markSending(sid)
  startThinking()
  const clientMsgId = newClientMessageId()
  try {
    const res = await postChat(
      sid,
      {
        action: button.action,
        project_id: button.project_id,
        expected_stage: button.expected_stage,
        client_msg_id: clientMsgId,
      },
      { timeoutMs: CHAT_TIMEOUT_MS },
    )
    applyChatResult(sid, '', res)
    if (isSameSession(sid, activeSessionId.value)) {
      void loadApprovals()
      void loadReviewCards()
      if (activeSession.value?.project_id) {
        await loadProjects()
        startJobPolling()
      }
    }
  } catch (e) {
    // 超时/409：不报失败，按 client_msg_id 等真实回复
    const recoverable =
      e instanceof ApiError &&
      ['timeout', 'network_error', 'chat_in_progress', 'chat_budget_exceeded'].includes(e.code)
    if (recoverable) {
      const reply = await recoverPendingReply(sid, clientMsgId, '')
      if (!reply) {
        message.warning('服务端还在处理，稍后可刷新查看结果')
      }
    } else {
      message.error(`下一步执行失败: ${e instanceof Error ? e.message : String(e)}`)
    }
  } finally {
    stopThinking()
    clearSending(sid)
    flushPendingReload()
  }
}

/** 歌曲卡动作（MC4）：再来一版重排队同一首；做成 MV 走对话，由 Agent 承接 */
async function onMusicAction(action: 'regenerate' | 'to-mv', item: ArtifactItem) {
  if (action === 'to-mv') {
    const title = item.title || item.name || '这首歌'
    await sendQuickPhrase(`把《${title}》这首歌做成 MV`)
    return
  }
  const taskId = item.ref_id
  if (!taskId) {
    message.warning('缺少歌曲标识，无法重新生成')
    return
  }
  const sid = activeSessionId.value
  if (!sid || sending.value) return
  markSending(sid)
  try {
    await retryMusicTask(taskId)
    message.success('已提交重新生成，完成后歌曲卡会更新')
    await refreshMessages()
    startJobPolling()
  } catch (e) {
    message.error(`重新生成失败: ${e instanceof Error ? e.message : String(e)}`)
  } finally {
    clearSending(sid)
  }
}

/** 统一发送实现：视图与 store 共用 useChatSend 的同一套内核（FX3 / FX7） */
async function sendPayload(
  sessionId: string,
  content: string,
  sentAttachments: AgentAttachment[],
  clientMsgId: string,
): Promise<void> {
  markSending(sessionId)
  const optimistic = optimisticMessage({
    sessionId,
    content,
    attachments: sentAttachments,
    clientMsgId,
  })
  const optimisticId = optimistic.id
  messages.value = messages.value.filter((m) => m.id !== optimisticId)
  messages.value.push(optimistic)
  scrollToBottom(true)
  startThinking()
  try {
    const chatRes = await postChat(
      sessionId,
      {
        content,
        // 只回传服务端需要的引用，文件已通过 /attachments 落盘
        attachments: sentAttachments.map((a) => ({ id: a.id, name: a.name })),
        client_msg_id: clientMsgId,
      },
      { timeoutMs: CHAT_TIMEOUT_MS },
    )
    stopThinking()
    applyChatResult(sessionId, optimisticId, chatRes)

    // Phase 2: Agent 驱动的双栏导航——当 assistant payload 包含 navigate_workspace 时触发路由跳转
    const navPayload = chatRes.assistant_message.payload as Record<string, unknown> | null
    if (
      isSameSession(sessionId, activeSessionId.value) &&
      navPayload?.route_action === 'navigate_workspace' &&
      typeof navPayload.route_name === 'string'
    ) {
      const projectId = route.params.id as string | undefined
      if (projectId && navPayload.route_name !== 'director' && navPayload.route_name !== 'projects') {
        void router.push({ name: navPayload.route_name, params: { id: projectId } })
      } else {
        void router.push({ name: navPayload.route_name })
      }
    }

    // 首条消息后自动命名：标题仍为默认『新会话』时，用用户消息摘要命名
    const cur = sessions.value.find((s) => s.id === sessionId)
    if (cur && content && (cur.title === '新会话' || !cur.title.trim())) {
      const firstLine = content.split('\n').map((l) => l.trim()).find((l) => l) ?? '新会话'
      const autoTitle = firstLine.length > 20 ? `${firstLine.slice(0, 20)}…` : firstLine
      try {
        const updated = await updateSession(sessionId, { title: autoTitle })
        cur.title = updated.title
      } catch {
        // 命名失败不影响聊天流程
      }
    }
    await loadSessions()
    // 后续动作只在发起请求的会话仍是当前会话时执行（FX7）
    if (isSameSession(sessionId, activeSessionId.value)) {
      // 流程操作会推进项目阶段/镜头数（保存剧本、分析、生成等），
      // 已关联项目时每次都刷新列表，右栏『项目状态』才能跟上流程推进
      const linkedId = activeSession.value?.project_id
      if (linkedId) await loadProjects()
      await loadApprovals()
      void loadReviewCards()
    }
  } catch (e) {
    stopThinking()
    const recoverable =
      e instanceof ApiError &&
      ['timeout', 'network_error', 'chat_in_progress', 'chat_budget_exceeded'].includes(e.code)
    if (recoverable && isSameSession(sessionId, activeSessionId.value)) {
      // 不回滚、不回填：标记「仍在处理」，按 client_msg_id 等真实回复
      markPendingOptimistic(optimisticId)
      pendingRetry.value = { sessionId, content, attachments: sentAttachments, clientMsgId }
      const reply = await recoverPendingReply(sessionId, clientMsgId, optimisticId)
      if (reply) {
        pendingRetry.value = null
        if (isSameSession(sessionId, activeSessionId.value)) {
          void loadApprovals()
          void loadReviewCards()
        }
      }
      return
    }
    // 真失败（参数错误 / 服务端异常）：移除乐观消息并恢复输入
    if (isSameSession(sessionId, activeSessionId.value)) {
      messages.value = messages.value.filter((m) => m.id !== optimisticId)
      inputText.value = content
      attachments.value = sentAttachments
    }
    message.error(`发送失败: ${e instanceof Error ? e.message : String(e)}`)
  } finally {
    clearSending(sessionId)
    // 发送期间后端可能已写入新消息（产物 / 确认卡 / 失败通知），这里补拉一次
    flushPendingReload()
  }
}

async function send() {
  const content = inputText.value.trim()
  const sessionId = activeSessionId.value
  // 纯参考图也可以发送（多图参考生图 / 生视频不要求文字描述）
  const sentAttachments = attachments.value
  if ((!content && sentAttachments.length === 0) || !sessionId || sending.value) return
  inputText.value = ''
  attachments.value = []
  pendingRetry.value = null
  await sendPayload(sessionId, content, sentAttachments, newClientMessageId())
}

// --- 模型选择器（单一控件，写入会话 model 字段，后端按会话覆盖默认模型） ---
const modelOptions = ref<Array<{ label: string; value: string }>>([])
const modelsLoading = ref(false)
// 后端配置的默认模型：会话未单独指定时，实际生效的就是它
const configModel = ref<string | null>(null)

async function loadModels() {
  modelsLoading.value = true
  try {
    // 并行获取：可用模型列表 + 当前配置的默认模型（后者失败不阻断对话）
    const [modelsRes, settingsRes] = await Promise.all([
      post<{ ok: boolean; models: string[] }>('/settings/llm-models', {}),
      get<{ llm_model?: string | null }>('/settings').catch(() => null),
    ])
    const available = modelsRes.models ?? []
    const fallback = settingsRes?.llm_model || null
    configModel.value = fallback
    // 配置默认模型置顶并标注，其余可用模型随后列出
    const opts: Array<{ label: string; value: string }> = []
    if (fallback) opts.push({ label: `${fallback}（默认）`, value: fallback })
    for (const m of available) {
      if (m === fallback) continue
      opts.push({ label: m, value: m })
    }
    modelOptions.value = opts
  } catch {
    modelOptions.value = []
    message.warning('模型列表加载失败，将使用后端默认模型')
  } finally {
    modelsLoading.value = false
  }
}

// 下拉框展示值：会话级指定 > 后端配置默认模型；两者皆无才显示占位符
const modelSelectValue = computed(() => activeSession.value?.model ?? configModel.value ?? null)

async function applyModel(model: string | null) {
  if (!activeSession.value) return
  try {
    const updated = await updateSession(activeSession.value.id, { model })
    const idx = sessions.value.findIndex((s) => s.id === updated.id)
    if (idx >= 0) sessions.value[idx] = updated
    message.success(
      model
        ? `已切换模型：${model}`
        : `已恢复默认模型${configModel.value ? `：${configModel.value}` : ''}`,
    )
  } catch (e) {
    message.error(`切换模型失败: ${e instanceof Error ? e.message : String(e)}`)
  }
}

// --- 右栏：当前会话关联的项目/任务上下文（随会话切换，无关联显示空状态） ---
const projects = ref<ProjectBrief[]>([])
// 生成类操作的待审批申请（批准与执行分离：批准只放行，执行才建任务）
const approvals = ref<AgentApproval[]>([])
const approvalLoading = ref(false)
const approvingId = ref<string | null>(null)

// ── 审核记录（时间线呈现，折叠逻辑在 ReviewTimeline 内） ──
const reviewCards = ref<ReviewCard[]>([])
const reviewCardsLoading = ref(false)
/** 正在裁决的确认卡 ID：按钮置灰，避免重复提交 */
const resolvingReviewId = ref<string | null>(null)

async function loadReviewCards() {
  const sid = activeSessionId.value
  reviewCards.value = []
  if (!sid) return
  reviewCardsLoading.value = true
  try {
    const res = await listReviews(sid)
    reviewCards.value = res.items ?? []
  } catch {
    reviewCards.value = []
  } finally {
    reviewCardsLoading.value = false
  }
}

const recentNextStep = computed<NextStepButton | null>(() => {
  const list = messages.value.filter((m) => m.role === "assistant")
  for (let i = list.length - 1; i >= 0; i -= 1) { const b = nextStepOf(list[i]); if (b) return b }
  return null
})

const linkedProject = computed(
  () => projects.value.find((p) => p.id === activeSession.value?.project_id) ?? null,
)

async function loadProjects() {
  try {
    const res = await get<{ items: ProjectBrief[] }>('/projects', { page_size: 50 })
    projects.value = res.items
  } catch (e) {
    message.error(`加载项目失败: ${e instanceof Error ? e.message : String(e)}`)
  }
}

async function loadApprovals() {
  const sid = activeSessionId.value
  approvals.value = []
  if (!sid) return
  approvalLoading.value = true
  try {
    const res = await listApprovals(sid)
    approvals.value = res.items ?? []
  } catch {
    approvals.value = []
  } finally {
    approvalLoading.value = false
  }
}

async function decideApproval(a: AgentApproval, approve: boolean) {
  const sid = activeSessionId.value
  if (!sid) return
  approvingId.value = a.confirmation_id
  try {
    await resolveApproval(sid, a.confirmation_id, { approve })
    message.success(approve ? '已批准，可点击执行' : '已拒绝')
    await loadApprovals()
  } catch (e) {
    message.error(`审批失败: ${e instanceof Error ? e.message : String(e)}`)
  } finally {
    approvingId.value = null
  }
}

async function runApproved(a: AgentApproval) {
  const sid = activeSessionId.value
  if (!sid) return
  approvingId.value = a.confirmation_id
  try {
    const res = await executeApproval(sid, a.confirmation_id)
    message.success(res.reused ? `任务已存在：${res.job_id}` : `已创建任务：${res.job_id}`)
    await loadApprovals()
    startJobPolling()
  } catch (e) {
    message.error(`执行失败: ${e instanceof Error ? e.message : String(e)}`)
  } finally {
    approvingId.value = null
  }
}

/**
 * 裁决会话确认卡（剧本 / 音乐 / MV）。
 * 按钮直接带 confirmation_id 提交，绕开文本歧义；修改与驳回支持补意见。
 */
async function decideReviewCard(card: ReviewCard, action: string) {
  const sid = activeSessionId.value
  if (!sid) return
  let comment: string | null = null
  if (action === 'revise' || action === 'reject') {
    const input = window.prompt(
      action === 'revise' ? '请填写修改意见（必填）' : '请填写驳回原因（可选）',
      '',
    )
    if (input === null) return
    comment = input.trim() || null
    if (action === 'revise' && !comment) {
      message.warning('修改需要填写具体意见')
      return
    }
  }
  resolvingReviewId.value = card.confirmation_id
  try {
    await resolveReview(sid, card.confirmation_id, { action, comment })
    message.success('已提交裁决')
    await Promise.all([loadReviewCards(), loadMessages(sid)])
  } catch (e) {
    message.error(`裁决失败: ${e instanceof Error ? e.message : String(e)}`)
  } finally {
    resolvingReviewId.value = null
  }
}

watch(activeSessionId, () => {
  void loadApprovals()
  void loadReviewCards()
})

async function linkProject(pid: string | null) {
  // 未选中会话时无法关联：给出明确提示，避免点击后毫无反馈被误认为报错
  if (!activeSession.value) {
    message.warning('请先选择或新建一个会话，再关联项目')
    return
  }
  try {
    const updated = await updateSession(activeSession.value.id, { project_id: pid })
    const idx = sessions.value.findIndex((s) => s.id === updated.id)
    if (idx >= 0) sessions.value[idx] = updated
    message.success(pid ? '已关联项目' : '已取消关联')
  } catch (e) {
    message.error(`关联失败: ${e instanceof Error ? e.message : String(e)}`)
  }
}

function goProject(page: string) {
  const pid = activeSession.value?.project_id
  if (pid) void router.push(`/project/${pid}/${page}`)
}

onMounted(() => {
  void loadSessions()
  void loadProjects()
  void loadModels()
})
</script>

<template>
  <div class="console-page">
    <!-- compact：顶部导航已高亮「导演台」，页内不再重复大标题，页头收敛为单行操作条 -->
    <PageHeader title="导演台" compact>
      <template #status>
        <StatusTag v-if="!activeSession" status="locked" label="未选择会话" />
        <template v-else>
          <span class="session-status" :title="activeSession.title">
            <span class="session-dot" aria-hidden="true"></span>
            <span class="session-status-title">{{ activeSession.title }}</span>
          </span>
          <span class="header-divider" aria-hidden="true"></span>
          <span class="model-caption">模型</span>
          <NSelect
            :value="modelSelectValue"
            :options="modelOptions"
            :loading="modelsLoading"
            :disabled="!activeSessionId"
            size="small"
            :placeholder="configModel ? `默认：${configModel}` : '默认模型'"
            clearable
            class="model-select"
            @update:value="(v: string | null) => applyModel(v)"
          />
        </template>
      </template>

      <template #actions>
        <NButton
          size="small"
          quaternary
          class="session-toggle"
          aria-label="打开会话列表"
          @click="sessionsCollapsed = false"
        >
          会话
        </NButton>
        <NButton size="small" type="primary" @click="newSession">新建会话</NButton>
      </template>
    </PageHeader>

    <div class="console-body">
      <!-- 左栏：会话导航 -->
      <SessionRail
        v-if="!sessionsCollapsed"
        :sessions="sessions"
        :loading="sessionsLoading"
        :active-id="activeSessionId"
        :error="sessionsError"
        :archived="archivedSessions"
        @select="selectSession"
        @create="newSession"
        @rename="renameSession"
        @archive="archiveCurrentSession"
        @remove="removeSession"
        @restore="restoreArchivedSession"
        @collapse="sessionsCollapsed = true"
        @retry="loadSessions"
      />
      <button
        v-else
        class="expand-btn left"
        type="button"
        aria-label="展开会话列表"
        title="展开会话列表"
        @click="sessionsCollapsed = false"
      >
        <NIcon :component="ChevronForward" :size="15" />
        <span>会话</span>
      </button>

      <!-- 中栏：对话与执行主区 -->
      <section class="panel chat-panel">
        <div ref="scrollEl" class="chat-scroll" @scroll="onScroll">
          <div v-if="messagesLoading" class="chat-state">
            <SkeletonList variant="row" :rows="6" />
          </div>
          <div v-else-if="messagesError" class="chat-state">
            <ErrorRetry
              title="消息加载失败"
              :message="messagesError"
              @retry="retryMessages"
            />
          </div>
          <div v-else-if="!activeSessionId" class="chat-state">
            <EmptyState
              title="未选择会话"
              description="选择左侧会话，或新建一个会话开始与导演台助手协作"
              action-text="新建会话"
              @action="newSession"
            >
              <template #icon><NIcon :component="ChatbubblesOutline" :size="20" /></template>
            </EmptyState>
          </div>
          <div v-else-if="!messages.length && !thinking" class="chat-state">
            <div class="welcome">
              <span class="welcome-icon" aria-hidden="true">
                <NIcon :component="SparklesOutline" :size="20" />
              </span>
              <h2 class="welcome-title">今天想推进什么？</h2>
              <p class="welcome-desc">
                描述你的创作任务，导演台助手会帮你拆解分镜、生成画面与音频。
              </p>
              <div class="prompt-chips">
                <button
                  v-for="p in quickPrompts"
                  :key="p"
                  type="button"
                  class="prompt-chip"
                  @click="usePrompt(p)"
                >
                  {{ p }}
                </button>
              </div>
            </div>
          </div>
          <MessageStream
            v-else
            :messages="messages"
            :thinking="thinking"
            :thinking-stage="thinkingStage"
            :snapshots="taskSnapshots"
            :session-id="activeSessionId"
            :project-id="activeSession?.project_id ?? null"
            @focus-goal="focusGoalMessage"
            @next-step="sendNextStep"
            @music-action="onMusicAction"
            @use-image-for-video="useImageForVideo"
            @refresh="refreshMessages"
          />

          <!-- 浏览历史消息时，提供一键回到最新位置 -->
          <div v-if="showJumpToBottom" class="jump-wrap">
            <button
              type="button"
              class="jump-bottom"
              aria-label="回到最新消息"
              title="回到最新消息"
              @click="scrollToBottom(true)"
            >
              <NIcon :component="ArrowDownOutline" :size="16" />
            </button>
          </div>
        </div>

        <!-- 快捷生成条：资产图/分镜图/分镜视频/合成/导出，结果直接回写到本会话气泡 -->
        <ProducerActionBar
          v-if="activeSession?.project_id"
          :project-id="activeSession.project_id"
          :session-id="activeSession.id"
          :next-step="recentNextStep"
          @started="startJobPolling"
          @refresh="refreshMessages"
          @phrase="sendQuickPhrase"
          @next-step="sendNextStep"
        />

        <!-- FX3：超时后仍在处理的消息 —— 重试复用同一个 client_msg_id，后端不会重复执行 -->
        <div v-if="pendingRetry && pendingRetry.sessionId === activeSessionId" class="chat-retry">
          <span class="chat-retry-text">上一条消息仍在处理中…</span>
          <button type="button" class="chat-retry-btn" :disabled="sending" @click="retryPending">
            重试
          </button>
        </div>

        <ChatComposer
          ref="composerRef"
          v-model="inputText"
          v-model:attachments="attachments"
          :session-id="activeSessionId"
          :disabled="!activeSessionId || sending"
          :loading="sending"
          @send="send"
        />
      </section>

      <!-- 右栏：当前会话的项目/任务上下文（项目状态 / 音频生产） -->
      <ContextSidebar
        v-if="!contextCollapsed"
        :project="linkedProject"
        :has-session="!!activeSession"
        :projects="projects"
        :approvals="approvals"
        :approval-loading="approvalLoading"
        :approving-id="approvingId"
        :review-cards="reviewCards"
        :review-cards-loading="reviewCardsLoading"
        :resolving-review-id="resolvingReviewId"
        @resolve-review="decideReviewCard"
        @link="linkProject"
        @go="goProject"
        @decide="decideApproval"
        @run="runApproved"
        @collapse="contextCollapsed = true"
      />
      <button
        v-else
        class="expand-btn right"
        type="button"
        aria-label="展开任务上下文"
        title="展开任务上下文"
        @click="contextCollapsed = false"
      >
        <NIcon :component="ChevronBack" :size="15" />
        <span>上下文</span>
      </button>
    </div>
  </div>
</template>

<style scoped>
.console-page {
  display: flex;
  flex-direction: column;
  gap: var(--sp-4);
  height: 100%;
  min-height: 0;
  padding: var(--sp-4) var(--sp-5) var(--sp-5);
  max-width: 1600px;
  margin: 0 auto;
  box-sizing: border-box;
}

.console-body {
  flex: 1;
  min-height: 0;
  display: flex;
  gap: var(--sp-3);
  align-items: stretch;
}

/* 头部间距交给 .console-page 的 gap，避免与 PageHeader 自身 margin 叠加 */
.console-page :deep(.page-header) {
  margin-bottom: 0;
}

.session-toggle {
  display: none;
}

/* 页头会话标识：小圆点 + 会话名，比「当前会话：xxx」更像当前上下文 */
.session-status {
  display: inline-flex;
  align-items: center;
  gap: var(--sp-2);
  min-width: 0;
  max-width: 260px;
}

.session-dot {
  width: 6px;
  height: 6px;
  border-radius: var(--radius-pill);
  background: var(--brand-primary);
  box-shadow: 0 0 0 3px var(--brand-soft);
  flex-shrink: 0;
}

.session-status-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.header-divider {
  width: 1px;
  height: 14px;
  background: var(--border-subtle);
  flex-shrink: 0;
}

.model-caption {
  font-size: 12px;
  color: var(--text-tertiary);
  white-space: nowrap;
}

.model-select {
  width: 180px;
}

/* 折叠把手：整列高度的窄条，点击区域更大，也提示「这里可以拉开」 */
.expand-btn {
  align-self: stretch;
  flex-shrink: 0;
  width: 34px;
  display: inline-flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: var(--sp-2);
  padding: var(--sp-2) 0;
  font-family: inherit;
  font-size: 11px;
  color: var(--text-secondary);
  background: var(--bg-panel);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  box-shadow: var(--card-sheen);
  cursor: pointer;
  transition: color var(--transition-fast), border-color var(--transition-fast);
}

.expand-btn:hover {
  border-color: var(--brand-primary);
  color: var(--brand-hover);
}

.expand-btn:focus-visible {
  outline: 2px solid var(--brand-hover);
  outline-offset: 2px;
}

/* 面板外壳：以边框建立层级，不堆阴影 */
.panel {
  background: var(--bg-panel);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  box-shadow: var(--card-sheen);
  display: flex;
  flex-direction: column;
  min-height: 0;
  min-width: 0;
  overflow: hidden;
}

.chat-panel {
  flex: 1;
  min-width: 480px;
}

.chat-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  scroll-behavior: smooth;
  display: flex;
  flex-direction: column;
}

.chat-scroll::-webkit-scrollbar {
  width: 6px;
}

.chat-scroll::-webkit-scrollbar-track {
  background: transparent;
}

.chat-scroll::-webkit-scrollbar-thumb {
  background: var(--border-strong);
  border-radius: var(--radius);
}

.chat-scroll::-webkit-scrollbar-thumb:hover {
  background: var(--text-tertiary);
}

.chat-retry {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  padding: var(--sp-2) var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md, 8px);
  background: var(--surface-sunken, transparent);
}

.chat-retry-text {
  color: var(--text-secondary);
  font-size: 12px;
}

.chat-retry-btn {
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-pill);
  background: transparent;
  color: var(--text-primary);
  font-size: 12px;
  padding: 2px 10px;
  cursor: pointer;
}

.chat-retry-btn:disabled {
  color: var(--text-tertiary);
  cursor: default;
}

.chat-state {
  display: flex;
  flex: 1;
  align-items: center;
  justify-content: center;
  padding: var(--sp-6);
}

.chat-state > * {
  width: 100%;
  max-width: 520px;
}

/* 空会话欢迎区：用一句话说明能做什么，并给出可点击的起点 */
.welcome {
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
  gap: var(--sp-2);
}

.welcome-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 44px;
  height: 44px;
  margin-bottom: var(--sp-1);
  color: var(--brand-primary);
  background: var(--brand-soft);
  border: 1px solid var(--brand-line);
  border-radius: var(--radius-pill);
  box-shadow: var(--shadow-glow);
}

.welcome-title {
  margin: 0;
  font-family: var(--font-display);
  font-size: 20px;
  font-weight: 600;
  line-height: 28px;
  color: var(--text-primary);
}

.welcome-desc {
  margin: 0;
  max-width: 420px;
  font-size: 13px;
  line-height: 20px;
  color: var(--text-secondary);
}

.prompt-chips {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: var(--sp-2);
  margin-top: var(--sp-3);
}

.prompt-chip {
  padding: var(--sp-1) var(--sp-3);
  font-family: inherit;
  font-size: 12px;
  line-height: 18px;
  color: var(--text-secondary);
  background: var(--bg-panel);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-pill);
  cursor: pointer;
  transition: color var(--transition-fast), background var(--transition-fast),
    border-color var(--transition-fast);
}

.prompt-chip:hover {
  color: var(--brand-hover);
  background: var(--brand-soft);
  border-color: var(--brand-line);
}

.prompt-chip:focus-visible {
  outline: 2px solid var(--brand-hover);
  outline-offset: 2px;
}

/* 「回到最新」：吸附在消息区底部右侧，不遮挡输入框 */
.jump-wrap {
  position: sticky;
  bottom: var(--sp-3);
  align-self: flex-end;
  margin-right: var(--sp-4);
  flex-shrink: 0;
}

.jump-bottom {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  padding: 0;
  color: var(--text-secondary);
  background: var(--bg-elevated);
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-pill);
  box-shadow: var(--card-sheen);
  cursor: pointer;
  transition: color var(--transition-fast), border-color var(--transition-fast);
}

.jump-bottom:hover {
  color: var(--brand-hover);
  border-color: var(--brand-line);
}

.jump-bottom:focus-visible {
  outline: 2px solid var(--brand-hover);
  outline-offset: 2px;
}

/* 响应式：窄屏收窄右栏；折叠把手必须始终可用，否则收起后无法恢复 */
@media (max-width: 1100px) {
  .chat-panel {
    min-width: 0;
  }
}

@media (max-width: 768px) {
  .console-page {
    padding: var(--sp-2);
    gap: var(--sp-2);
  }
  .console-body {
    position: relative;
    gap: var(--sp-2);
  }
  /* 会话栏改为浮层：覆盖在聊天区左上角，选择/新建后自动收起 */
  .console-body :deep(.sessions-panel) {
    position: absolute;
    top: 0;
    left: 0;
    bottom: 0;
    width: min(260px, 72vw);
    z-index: 20;
    box-shadow: var(--shadow-lg);
  }
  /* 上下文栏同为浮层，从右侧覆盖，不挤占消息区宽度 */
  .console-body :deep(.context-panel) {
    position: absolute;
    top: 0;
    right: 0;
    bottom: 0;
    width: min(280px, 78vw);
    z-index: 20;
    box-shadow: var(--shadow-lg);
  }
  .expand-btn.left {
    display: none;
  }
  .session-toggle {
    display: inline-flex;
  }
  .model-select {
    width: 140px;
  }
}
</style>
