<script setup lang="ts">
import { nextTick, ref, watch } from 'vue'
import { NButton, NInput, NSpin } from 'naive-ui'
import DirectionCards from '@/components/series/DirectionCards.vue'
import type { DirectionCard, IncubationMessage } from '@/types/series'

const props = defineProps<{
  messages: IncubationMessage[]
  sending: boolean
}>()

const emit = defineEmits<{
  send: [message: string]
  pick: [directionId: string]
}>()

const input = ref('')
const scroller = ref<HTMLElement | null>(null)

function submit() {
  const text = input.value.trim()
  if (!text || props.sending) return
  input.value = ''
  emit('send', text)
}

function pick(direction: DirectionCard) {
  emit('pick', direction.id)
}

watch(
  () => [props.messages.length, props.sending],
  async () => {
    await nextTick()
    if (scroller.value) scroller.value.scrollTop = scroller.value.scrollHeight
  },
  { immediate: true },
)
</script>

<template>
  <div class="chat-panel">
    <div ref="scroller" class="message-stream">
      <div v-if="!messages.length" class="empty-hint">
        <p>先聊聊你想写的故事。</p>
        <p class="sub">一句话也行：主角是谁、想要什么、被什么挡住。右边的设定卡会跟着更新。</p>
      </div>
      <div
        v-for="message in messages"
        :key="message.id"
        class="message"
        :class="message.role"
      >
        <div class="bubble">
          <p class="content">{{ message.content }}</p>
          <DirectionCards
            v-if="message.payload?.directions?.length"
            :directions="message.payload.directions"
            action-label="选这个"
            :disabled="sending"
            @pick="pick"
          />
          <div v-if="message.payload?.ask?.question" class="ask">
            <span class="ask-label">想先确认</span>
            <span>{{ message.payload.ask.question }}</span>
          </div>
        </div>
      </div>
      <div v-if="sending" class="message assistant">
        <div class="bubble thinking">
          <n-spin size="small" />
          <span>AI 正在整理设定…</span>
        </div>
      </div>
    </div>

    <div class="composer">
      <n-input
        v-model:value="input"
        type="textarea"
        :autosize="{ minRows: 2, maxRows: 5 }"
        placeholder="说说你的故事想法，或直接问 AI 要几个方向"
        :disabled="sending"
        @keydown.enter.exact.prevent="submit"
      />
      <n-button type="primary" :loading="sending" :disabled="!input.trim()" @click="submit">
        发送
      </n-button>
    </div>
  </div>
</template>

<style scoped>
.chat-panel {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  background: var(--bg-panel);
}
.message-stream {
  flex: 1;
  min-height: 0;
  overflow: auto;
  padding: var(--sp-4);
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
}
.empty-hint {
  margin: auto;
  text-align: center;
  color: var(--text-secondary);
  font-size: 13px;
  line-height: 1.7;
}
.empty-hint .sub {
  color: var(--text-tertiary);
  font-size: 12px;
}
.message {
  display: flex;
}
.message.user {
  justify-content: flex-end;
}
.bubble {
  max-width: 86%;
  padding: var(--sp-2) var(--sp-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  background: var(--bg-elevated);
  font-size: 13px;
  line-height: 1.65;
  color: var(--text-primary);
}
.message.user .bubble {
  border-left: 2px solid var(--brand-primary);
}
.content {
  margin: 0 0 6px;
  white-space: pre-wrap;
}
.content:last-child {
  margin-bottom: 0;
}
.thinking {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  color: var(--text-secondary);
}
.ask {
  margin-top: var(--sp-2);
  padding: var(--sp-2);
  border-left: 2px solid var(--accent-amber);
  background: var(--bg-sunken);
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
}
.ask-label {
  margin-right: 6px;
  color: var(--accent-amber);
}
.composer {
  display: flex;
  align-items: flex-end;
  gap: var(--sp-2);
  padding: var(--sp-3);
  border-top: 1px solid var(--border-subtle);
}
</style>
