<script setup lang="ts">
import { computed } from 'vue'
import { NConfigProvider, NMessageProvider, NDialogProvider, darkTheme, zhCN, dateZhCN } from 'naive-ui'
import AppLayout from '@/components/AppLayout.vue'
import GlobalConfirmDialog from '@/components/ui/GlobalConfirmDialog.vue'
import { buildThemeOverrides, resetTokenCache } from '@/styles/tokens'
import { usePreferencesStore } from '@/stores/preferences'

const prefs = usePreferencesStore()

/**
 * Naive UI 主题覆盖全部来自 global.css 令牌，见 src/styles/tokens.ts。
 * theme 变化时先清空令牌缓存再重建，Naive UI 组件随主题同步切换。
 */
const themeOverrides = computed(() => {
  void prefs.theme
  resetTokenCache()
  return buildThemeOverrides()
})
</script>

<template>
  <n-config-provider
    :theme="darkTheme"
    :theme-overrides="themeOverrides"
    :locale="zhCN"
    :date-locale="dateZhCN"
  >
    <n-message-provider>
      <n-dialog-provider>
        <AppLayout>
          <router-view />
        </AppLayout>
        <GlobalConfirmDialog />
      </n-dialog-provider>
    </n-message-provider>
  </n-config-provider>
</template>
