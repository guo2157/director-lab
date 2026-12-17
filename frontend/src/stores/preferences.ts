import { defineStore } from 'pinia'
import { ref, watch } from 'vue'

const STORAGE_KEY = 'director-lab.preferences'

/** 可选的界面主题：「tungsten」暗场胶片·暖钨丝（新） /「cyan」电青·监看室（旧） */
export type AppTheme = 'tungsten' | 'cyan'

const THEMES: AppTheme[] = ['tungsten', 'cyan']

function normalizeTheme(value: unknown): AppTheme {
  return THEMES.includes(value as AppTheme) ? (value as AppTheme) : 'tungsten'
}

interface PreferenceState {
  sidebarCollapsed: boolean
  sidebarAutoCollapseDismissed: boolean
  theme: AppTheme
}

function loadState(): PreferenceState {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    if (raw) {
      const parsed = JSON.parse(raw) as Partial<PreferenceState>
      return {
        sidebarCollapsed: typeof parsed.sidebarCollapsed === 'boolean' ? parsed.sidebarCollapsed : false,
        sidebarAutoCollapseDismissed: parsed.sidebarAutoCollapseDismissed === true,
        theme: normalizeTheme(parsed.theme),
      }
    }
  } catch {
    // 忽略解析失败，使用默认值
  }
  return { sidebarCollapsed: false, sidebarAutoCollapseDismissed: false, theme: 'tungsten' }
}

/** 把主题写到 <html data-theme>，global.css 里的 [data-theme='cyan'] 令牌随之生效 */
export function applyTheme(theme: AppTheme) {
  if (typeof document === 'undefined') return
  document.documentElement.setAttribute('data-theme', theme)
}

/** 启动时同步主题（在挂载前调用，避免首屏闪一下默认配色） */
export function initTheme(): AppTheme {
  const theme = loadState().theme
  applyTheme(theme)
  return theme
}

/**
 * 用户偏好 store（FRONTEND.md：Pinia 只存客户端状态）
 * 侧栏折叠状态与界面主题持久化到 localStorage；<1440px 自动折叠时仅当用户未手动展开过
 */
export const usePreferencesStore = defineStore('preferences', () => {
  const initial = loadState()

  /** 侧栏是否折叠（220px ↔ 64px） */
  const sidebarCollapsed = ref(initial.sidebarCollapsed)

  /** 用户是否手动切换过折叠（手动操作优先于 <1440px 自动折叠） */
  const sidebarManuallyToggled = ref(initial.sidebarAutoCollapseDismissed)

  /** 界面主题：写入 DOM 后由 CSS 令牌与组件样式分支共同响应 */
  const theme = ref<AppTheme>(initial.theme)
  applyTheme(initial.theme)

  /** 切换主题（立即生效并持久化） */
  function setTheme(next: AppTheme) {
    theme.value = normalizeTheme(next)
    applyTheme(theme.value)
  }

  /** 切换侧栏折叠 */
  function toggleSidebar() {
    sidebarCollapsed.value = !sidebarCollapsed.value
    sidebarManuallyToggled.value = true
  }

  /** 设置侧栏折叠（供 <1440px 自动折叠使用，不覆盖用户手动选择） */
  function setSidebarCollapsed(collapsed: boolean) {
    if (!sidebarManuallyToggled.value) {
      sidebarCollapsed.value = collapsed
    }
  }

  /** 重置为跟随自动折叠 */
  function resetSidebarPreference() {
    sidebarManuallyToggled.value = false
  }

  // 持久化
  watch(
    [sidebarCollapsed, sidebarManuallyToggled, theme],
    () => {
      try {
        const state: PreferenceState = {
          sidebarCollapsed: sidebarCollapsed.value,
          sidebarAutoCollapseDismissed: sidebarManuallyToggled.value,
          theme: theme.value,
        }
        localStorage.setItem(STORAGE_KEY, JSON.stringify(state))
      } catch {
        // 存储不可用时静默忽略
      }
    },
  )

  return {
    sidebarCollapsed,
    sidebarManuallyToggled,
    theme,
    setTheme,
    toggleSidebar,
    setSidebarCollapsed,
    resetSidebarPreference,
  }
})
