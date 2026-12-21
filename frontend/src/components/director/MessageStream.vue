<script setup lang="ts">
/**
 * 会话消息流：气泡 + 资产缩略图 + 联网搜索执行卡片 + 任务卡片 + 思考气泡。
 *
 * 纯展示组件：所有真实执行数据来自消息 payload 与 SSE 快照，组件自身只维护
 * 「缩略图加载失败」这一处纯 UI 状态（破图即隐藏，不回写数据）。
 */
import { computed, onUnmounted, ref } from 'vue'
import { NIcon, NImage } from 'naive-ui'
import { CheckmarkOutline, CopyOutline, DownloadOutline, PlayCircleOutline } from '@vicons/ionicons5'
import TaskCard from '@/components/TaskCard.vue'
import SearchRunCard from './SearchRunCard.vue'
import ArtifactGallery from './ArtifactGallery.vue'
import GoalProgressCard from '@/components/agent/GoalProgressCard.vue'
import { agentAttachmentSrc, type AgentAttachment, type AgentMessage } from '@/api/agent'
import type { TaskCardData, TaskEvent } from '@/api/tasks'
import {
  artifactsOf,
  assetRefsOf,
  isImageAsset,
  nextStepLabel,
  nextStepOf,
  searchRecordOf,
  SEARCH_PHASE_TEXT,
  taskCardsOf,
  chatMessages,
  type ArtifactItem,
  type AssetRef,
  type NextStepButton,
} from './helpers'

const props = defineProps<{
  messages: AgentMessage[]
  thinking: boolean
  thinkingStage: string
  /** task_id → SSE 合并后的快照（无则回退初始卡片） */
  snapshots: Record<string, Partial<TaskCardData> & { lastEvent?: TaskEvent }>
  /** 当前会话 id（可选）：用于判断历史目标是否已被新目标替代 */
  sessionId?: string | null
  /** 当前会话关联项目：产物审核需要 */
  projectId?: string | null
}>()
const emit = defineEmits<{
  (e: 'focus-goal', goalId: string): void
  (e: 'refresh'): void
  /** 点击短剧「下一步」：按钮数据原样交给父组件发送确定性动作 */
  (e: 'next-step', button: NextStepButton): void
  /** 歌曲卡的再来一版 / 做成 MV：交给父组件以对话形式发起 */
  (e: 'music-action', action: 'regenerate' | 'to-mv', item: ArtifactItem): void
  /** 点击图片气泡「用这张图生成视频」：父组件把资产转存为参考图附件并聚焦输入框 */
  (e: 'use-image-for-video', asset: AssetRef): void
}>()

/** 当前会话 id：目标卡据此判断该目标是否已被更新的目标替代 */
const goalSessionId = computed(() => props.sessionId ?? null)

/**
 * FX1：只渲染对话正文（user / assistant）。
 * 后端同一会话里还落 tool_event / approval 审计行（每轮 5-7 条），它们没有正文，
 * 渲染出来就是标签为 tool_event / approval 的空气泡；这里做防御性过滤，
 * 即使调用方忘了带 roles 参数也不会漏到界面上。
 */
const visibleMessages = computed(() => chatMessages(props.messages))
/** 短剧下一步：按钮数据交给父组件，由其发送 action=next_step */
function emitNextStep(m: AgentMessage): void {
  const btn = nextStepOf(m)
  if (btn) emit("next-step", btn)
}

/** assistant 消息关联的目标 id（payload.goal_id 由后端写入，前端不推断） */
function goalIdOf(m: AgentMessage): string | null {
  if (m.role !== 'assistant') return null
  const gid = (m.payload as Record<string, unknown> | null)?.goal_id
  return typeof gid === 'string' && gid ? gid : null
}

/** 缩略图加载失败的资产（历史消息中资产可能已失效或被清理，失败即隐藏避免破图） */
const failedAssetIds = ref<Set<string>>(new Set())

function onThumbError(assetId: string): void {
  const next = new Set(failedAssetIds.value)
  next.add(assetId)
  failedAssetIds.value = next
}

function visibleAssetRefs(m: AgentMessage) {
  return assetRefsOf(m).filter((a) => !failedAssetIds.value.has(a.asset_id))
}

/** 原图下载地址：download=true 让后端带 Content-Disposition，按资产名保存 */
function downloadUrl(assetId: string): string {
  return `/api/assets/${assetId}/file?download=true`
}

/** 用户消息附带的参考图（payload.attachments；历史消息中文件可能已被清理） */
function userAttachments(m: AgentMessage): AgentAttachment[] {
  const list = (m.payload as { attachments?: unknown } | null)?.attachments
  if (!Array.isArray(list)) return []
  return list.filter(
    (a): a is AgentAttachment =>
      !!a && typeof a === 'object' && typeof (a as AgentAttachment).url === 'string',
  )
}

function roleLabel(role: string): string {
  if (role === 'user') return '我'
  if (role === 'assistant') return '导演台助手'
  return role
}

/** 复制成功的短暂反馈（仅 UI 状态，不写回消息） */
const copiedId = ref<string | null>(null)
let copyTimer: ReturnType<typeof setTimeout> | null = null

async function copyMessage(id: string, text: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(text)
    copiedId.value = id
    if (copyTimer) clearTimeout(copyTimer)
    copyTimer = setTimeout(() => {
      copiedId.value = null
    }, 1600)
  } catch {
    // 剪贴板不可用（如非安全上下文）时静默失败，不打断阅读
  }
}

onUnmounted(() => {
  if (copyTimer) clearTimeout(copyTimer)
})

/** 搜索任务实时快照（仅 running 时展示阶段与进度，终态回落到最终记录） */
function searchLive(m: AgentMessage): { phase: string; progress: number } | null {
  const tid = (searchRecordOf(m) as unknown as { task_id?: string } | null)?.task_id
  if (!tid) return null
  const snap = props.snapshots[tid] as { status?: string; progress?: number; phase?: string } | undefined
  if (!snap || snap.status !== 'running') return null
  const progress = Math.max(0, Math.min(100, snap.progress ?? 0))
  return { phase: SEARCH_PHASE_TEXT[snap.phase ?? ''] ?? '执行中', progress }
}
</script>

<template>
  <div class="message-list">
    <div v-for="m in visibleMessages" :key="m.id" class="message-row" :class="m.role" :data-msg-id="m.id">
      <div class="message-bubble">
        <div class="message-role">
          <span v-if="m.role === 'assistant'" class="role-dot" aria-hidden="true"></span>
          {{ roleLabel(m.role) }}
        </div>
        <div v-if="m.content" class="message-content">{{ m.content }}</div>
        <button
          v-if="m.role === 'assistant' && m.content"
          type="button"
          class="copy-btn"
          :aria-label="copiedId === m.id ? '已复制' : '复制消息'"
          :title="copiedId === m.id ? '已复制' : '复制消息'"
          @click="copyMessage(m.id, m.content)"
        >
          <NIcon :component="copiedId === m.id ? CheckmarkOutline : CopyOutline" :size="13" />
        </button>

        <!-- 用户消息附带的参考图（多图参考生图 / 生视频）：仅展示，点击在新标签打开原图 -->
        <div
          v-if="m.role === 'user' && userAttachments(m).length"
          class="attach-thumbs"
          aria-label="消息附带的参考图"
        >
          <a
            v-for="(a, i) in userAttachments(m)"
            :key="a.id"
            class="attach-thumb"
            :href="agentAttachmentSrc(a.url)"
            target="_blank"
            rel="noopener"
            :title="a.name || `参考图 ${i + 1}`"
          >
            <img
              v-if="!failedAssetIds.has(a.id)"
              :src="agentAttachmentSrc(a.url)"
              :alt="a.name || `参考图 ${i + 1}`"
              loading="lazy"
              @error="onThumbError(a.id)"
            />
            <span v-else class="attach-thumb-broken">已失效</span>
            <span class="attach-thumb-index">{{ i + 1 }}</span>
          </a>
        </div>

        <!-- 会话产物画廊：资产图/分镜图/分镜视频/合成/导出，预览与操作均在气泡内完成 -->
        <ArtifactGallery
          v-if="m.role === 'assistant' && artifactsOf(m).length"
          :artifacts="artifactsOf(m)"
          :project-id="projectId ?? null"
          @refresh="emit('refresh')"
          @music-action="(action, item) => emit('music-action', action, item)"
          @use-image-for-video="(asset) => emit('use-image-for-video', asset)"
        />

        <div
          v-if="m.role === 'assistant' && !artifactsOf(m).length && visibleAssetRefs(m).length"
          class="asset-thumbs"
        >
          <template v-for="a in visibleAssetRefs(m)" :key="a.asset_id">
            <!-- 图片类：气泡内用低成本缩略图直出，点击进入预览层查看原图
                 （可缩放/旋转/下载），避免新开标签页直接加载数 MB PNG -->
            <div
              v-if="isImageAsset(a.asset_type)"
              class="asset-thumb-wrap"
              :title="`${a.name}（${a.asset_type}）`"
            >
              <div class="asset-thumb">
                <NImage
                  :src="`/api/assets/${a.asset_id}/file?thumb=true`"
                  :preview-src="`/api/assets/${a.asset_id}/file`"
                  :img-props="{ alt: a.name, loading: 'lazy' }"
                  width="100%"
                  height="100%"
                  object-fit="cover"
                  @error="onThumbError(a.asset_id)"
                />
                <span class="asset-thumb-label">{{ a.asset_type }}</span>
                <a
                  class="asset-thumb-download"
                  :href="downloadUrl(a.asset_id)"
                  :download="a.name || a.asset_id"
                  title="下载原图"
                  aria-label="下载原图"
                  @click.stop
                >
                  <n-icon :component="DownloadOutline" :size="14" />
                </a>
              </div>
              <button
                type="button"
                class="asset-thumb-video"
                :disabled="!sessionId"
                @click="emit('use-image-for-video', a)"
              >
                用这张图生成视频
              </button>
            </div>
            <a
              v-else
              class="asset-thumb-link"
              :href="`/api/assets/${a.asset_id}/file`"
              target="_blank"
              rel="noopener"
              :title="`${a.name}（${a.asset_type}）`"
            >
              <n-icon :component="PlayCircleOutline" :size="13" /> {{ a.asset_type }}
            </a>
          </template>
        </div>

        <!-- 联网搜索执行卡片：展示真实搜索执行记录（来自后端 payload.search，非 LLM 生成） -->
        <SearchRunCard
          v-if="m.role === 'assistant' && searchRecordOf(m)"
          :record="searchRecordOf(m)!"
          :live="searchLive(m)"
        />

        <!-- 任务卡片：消费 payload.task_card / task_cards，SSE 事件驱动动态更新 -->
        <template v-for="card in taskCardsOf(m)" :key="card.task_id">
          <TaskCard :card="card" :snapshot="snapshots[card.task_id] ?? null" />
        </template>
        <!-- 目标进度卡：从 payload.goal_id 关联活䷃目标，展示生命周期与等待项 -->
        <GoalProgressCard
          v-if="m.role === 'assistant' && goalIdOf(m)"
          :goal-id="goalIdOf(m)!"
          :session-id="goalSessionId"
          @focus="(gid: string) => emit('focus-goal', gid)"
        />
        <div v-if="nextStepOf(m)" class="next-step-row">
          <button type="button" class="next-step-btn" :disabled="!nextStepOf(m)!.executable" @click="emitNextStep(m)">
            {{ nextStepLabel(nextStepOf(m)!) }}
          </button>
        </div>
      </div>
    </div>

    <!-- 思考过程气泡：等待响应期间分阶段展示，响应到达后由最终回复替换 -->
    <div v-if="thinking" class="message-row assistant">
      <div class="message-bubble thinking-bubble">
        <div class="message-role">导演台助手</div>
        <div class="message-content thinking-content">
          {{ thinkingStage }}<span class="thinking-dots" aria-hidden="true"><i></i><i></i><i></i></span>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.message-list {
  padding: var(--sp-5) var(--sp-6);
  display: flex;
  flex-direction: column;
  gap: var(--sp-5);
  flex: 1;
  min-height: min-content;
}

.message-row {
  display: flex;
  animation: msg-fade-in 0.22s var(--ease-out);
}

@keyframes msg-fade-in {
  from {
    opacity: 0;
    transform: translateY(4px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

.message-row.user {
  justify-content: flex-end;
}

.message-row.user .message-bubble {
  background: var(--brand-soft);
  border-color: var(--brand-line);
  border-radius: var(--radius-xl) var(--radius-sm) var(--radius-xl) var(--radius-xl);
}

.message-bubble {
  position: relative;
  max-width: 76%;
  padding: var(--sp-3) var(--sp-4);
  border-radius: var(--radius-sm) var(--radius-xl) var(--radius-xl) var(--radius-xl);
  border: 1px solid var(--border-subtle);
  background: var(--bg-elevated);
  transition: border-color var(--transition-fast);
}

.message-bubble:hover {
  border-color: var(--border-strong);
}

.thinking-bubble {
  border-style: dashed;
}

.thinking-content {
  display: flex;
  align-items: center;
  color: var(--text-secondary);
}

.thinking-dots {
  display: inline-flex;
  gap: var(--sp-1);
  margin-left: var(--sp-1);
}

.thinking-dots i {
  width: 3px;
  height: 3px;
  border-radius: 50%;
  background: currentColor;
  animation: thinking-blink 1.2s infinite ease-in-out;
}

.thinking-dots i:nth-child(2) {
  animation-delay: 0.2s;
}

.thinking-dots i:nth-child(3) {
  animation-delay: 0.4s;
}

@keyframes thinking-blink {
  0%,
  80%,
  100% {
    opacity: 0.25;
  }
  40% {
    opacity: 1;
  }
}

.message-role {
  display: flex;
  align-items: center;
  gap: var(--sp-1);
  font-size: 11px;
  line-height: 19px;
  color: var(--text-tertiary);
  margin-bottom: var(--sp-1);
}

.role-dot {
  width: 5px;
  height: 5px;
  border-radius: var(--radius-pill);
  background: var(--brand-primary);
  flex-shrink: 0;
}

/* 复制：悬停气泡时出现，复制后短暂显示对勾 */
.copy-btn {
  position: absolute;
  top: 6px;
  right: 6px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  padding: 0;
  color: var(--text-tertiary);
  background: var(--bg-panel);
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  cursor: pointer;
  opacity: 0;
  transition: opacity var(--transition-fast), color var(--transition-fast),
    border-color var(--transition-fast);
}

.message-bubble:hover .copy-btn,
.copy-btn:focus-visible {
  opacity: 1;
}

.copy-btn:hover {
  color: var(--brand-hover);
  border-color: var(--brand-line);
}

.copy-btn:focus-visible {
  outline: 2px solid var(--brand-hover);
  outline-offset: 1px;
}

.message-content {
  font-size: 14px;
  color: var(--text-primary);
  white-space: pre-wrap;
  word-break: break-word;
  line-height: 1.7;
}

.message-content :deep(a) {
  color: var(--brand-primary);
  text-decoration: none;
  border-bottom: 1px solid var(--brand-line);
  transition: border-color var(--transition-fast);
}

.message-content :deep(a:hover) {
  border-bottom-color: var(--brand-primary);
}

.message-content :deep(code) {
  background: var(--bg-sunken);
  padding: 1px var(--sp-2);
  border-radius: var(--radius-sm);
  font-size: 13px;
  font-family: var(--font-mono);
}

.message-content :deep(pre) {
  background: var(--bg-sunken);
  padding: var(--sp-3) var(--sp-4);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  overflow-x: auto;
  margin: var(--sp-2) 0;
}

.message-content :deep(pre code) {
  background: none;
  padding: 0;
  border: none;
}

/* 气泡内资产缩略图（agent asset_refs） */
.asset-thumbs {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-2);
  margin-top: var(--sp-3);
}

.asset-thumb-wrap {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  width: 96px;
}

.asset-thumb-video {
  width: 100%;
  padding: 4px 0;
  font-size: 11px;
  line-height: 16px;
  color: var(--brand-primary);
  background: var(--bg-panel);
  border: 1px solid var(--brand-line);
  border-radius: var(--radius-sm);
  cursor: pointer;
  transition: color var(--transition-fast), border-color var(--transition-fast);
}

.asset-thumb-video:hover:not(:disabled) {
  color: var(--brand-hover);
  border-color: var(--brand-primary);
}

.asset-thumb-video:focus-visible {
  outline: 2px solid var(--brand-hover);
  outline-offset: 1px;
}

.asset-thumb-video:disabled {
  color: var(--text-tertiary);
  border-color: var(--border-subtle);
  cursor: not-allowed;
}

.asset-thumb {
  position: relative;
  display: block;
  width: 96px;
  height: 96px;
  border-radius: var(--radius-lg);
  overflow: hidden;
  border: 1px solid var(--border-subtle);
  background: var(--media-backdrop);
  cursor: zoom-in;
}

.asset-thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}

.asset-thumb-label {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  font-size: 10px;
  padding: 2px var(--sp-1);
  background: var(--scrim);
  color: var(--text-primary);
  text-align: center;
}

.asset-thumb-download {
  position: absolute;
  top: 4px;
  right: 4px;
  z-index: 2;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  border-radius: 50%;
  background: var(--scrim);
  color: var(--text-primary);
  opacity: 0;
  transition: opacity 0.15s ease;
}

.asset-thumb:hover .asset-thumb-download,
.asset-thumb-download:focus-visible {
  opacity: 1;
}

.asset-thumb-download:hover {
  color: var(--brand-hover);
}

.asset-thumb-link {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 96px;
  height: 96px;
  border-radius: var(--radius-lg);
  border: 1px dashed var(--border-subtle);
  font-size: 12px;
  color: var(--text-secondary);
  text-decoration: none;
}

.asset-thumb-link:hover {
  border-color: var(--brand-primary);
  color: var(--brand-hover);
}

/* 联网搜索执行卡片（agent web_search payload.search）：见 SearchRunCard */

/* 用户消息参考图缩略图（payload.attachments） */
.attach-thumbs {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-2);
  margin-top: var(--sp-2);
}

.attach-thumb {
  position: relative;
  display: block;
  width: 72px;
  height: 72px;
  border-radius: var(--radius-lg);
  overflow: hidden;
  border: 1px solid var(--border-subtle);
  background: var(--media-backdrop);
}

.attach-thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}

.attach-thumb-broken {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 100%;
  height: 100%;
  font-size: 11px;
  color: var(--text-tertiary);
}

.attach-thumb-index {
  position: absolute;
  left: 2px;
  bottom: 2px;
  min-width: 16px;
  height: 16px;
  padding: 0 4px;
  border-radius: 8px;
  background: var(--scrim);
  color: var(--text-primary);
  font-size: 10px;
  line-height: 16px;
  text-align: center;
}

@media (max-width: 768px) {
  .message-list {
    padding: var(--sp-4);
    gap: var(--sp-4);
  }
  .message-bubble {
    max-width: 88%;
  }
  /* 触屏没有 hover：常显复制按钮，避免功能不可达 */
  .copy-btn {
    opacity: 0.65;
  }
}
.next-step-row {
  margin-top: var(--sp-2);
}

.next-step-btn {
  padding: 3px 10px;
  font-family: inherit;
  font-size: 12px;
  color: var(--brand-primary);
  background: var(--bg-panel);
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-sm);
  cursor: pointer;
}

.next-step-btn:hover:not(:disabled) {
  border-color: var(--brand-primary);
}

.next-step-btn:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}
</style>
