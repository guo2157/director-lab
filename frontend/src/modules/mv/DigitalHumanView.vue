<script setup lang="ts">
import { ref } from 'vue'
import { NButton } from 'naive-ui'
import MvToolView from './MvToolView.vue'
import DigitalAvatarPanel from './DigitalAvatarPanel.vue'
import type { AvatarProfile } from '@/api/digitalAvatars'

const selectedAvatar = ref<AvatarProfile | null>(null)

function onSelect(profile: AvatarProfile | null): void {
  selectedAvatar.value = profile
}

function clearAvatar(): void {
  selectedAvatar.value = null
}
</script>

<template>
  <div class="digital-human-view">
    <DigitalAvatarPanel
      :selected-id="selectedAvatar?.id ?? null"
      @select="onSelect"
    />
    <div v-if="selectedAvatar" class="avatar-selected-bar">
      <span class="avatar-selected-text">
        已使用数字人档案：<strong>{{ selectedAvatar.name }}</strong>
      </span>
      <NButton size="small" @click="clearAvatar">取消使用档案 / 改用上传图片</NButton>
    </div>
    <MvToolView
      task-type="digital"
      :avatar-profile-id="selectedAvatar?.id ?? null"
      :avatar-profile-name="selectedAvatar?.name ?? null"
    />
  </div>
</template>

<style scoped>
.avatar-selected-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--sp-3);
  margin-bottom: var(--sp-4);
  padding: var(--sp-3) var(--sp-4);
  border: 1px solid var(--brand-line);
  border-radius: var(--radius-md);
  background: var(--brand-soft);
}

.avatar-selected-text {
  font-size: 13px;
  color: var(--text-primary);
}

.avatar-selected-text strong {
  font-weight: 600;
}
</style>
