<script setup lang="ts">
import { computed, ref } from 'vue'
import MvToolView from './MvToolView.vue'
import DigitalAvatarPanel from './DigitalAvatarPanel.vue'
import { avatarImageUrl } from '@/api/digitalAvatars'
import type { AvatarProfile } from '@/api/digitalAvatars'

const selectedAvatar = ref<AvatarProfile | null>(null)

const selectedAvatarThumbUrl = computed(() => {
  const profile = selectedAvatar.value
  if (!profile) return null
  const slot = profile.has_composite
    ? 'composite'
    : profile.has_portrait
      ? 'portrait'
      : profile.has_default_scene
        ? 'default_scene'
        : null
  return slot ? avatarImageUrl(profile.id, slot) : null
})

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
    <MvToolView
      task-type="digital"
      :avatar-profile-id="selectedAvatar?.id ?? null"
      :avatar-profile-name="selectedAvatar?.name ?? null"
      :avatar-profile-voice-id="selectedAvatar?.voice_library_id ?? null"
      :avatar-profile-visual-prompt="selectedAvatar?.visual_prompt ?? null"
      :avatar-profile-thumb-url="selectedAvatarThumbUrl"
      @clear-avatar="clearAvatar"
    />
  </div>
</template>

<style scoped>
.digital-human-view {
  min-width: 0;
}
</style>
