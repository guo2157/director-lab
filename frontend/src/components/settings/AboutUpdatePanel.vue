<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { NButton, NIcon, NModal, NTag, useMessage } from 'naive-ui'
import {
  AlertCircleOutline,
  CheckmarkCircleOutline,
  CloudDownloadOutline,
  DownloadOutline,
  FilmOutline,
  RefreshOutline,
  ShieldCheckmarkOutline,
} from '@vicons/ionicons5'
import {
  cancelUpdateDownload,
  checkUpdate,
  getUpdateInfo,
  getUpdateReadiness,
  getUpdateStatus,
  installUpdate,
  startUpdateDownload,
} from '@/api/update'
import type {
  UpdateInfo,
  UpdateReadiness,
  UpdateStatus,
} from '@/types/update'

const message = useMessage()

const info = ref<UpdateInfo | null>(null)
const status = ref<UpdateStatus | null>(null)
const readiness = ref<UpdateReadiness | null>(null)
const actionError = ref<string | null>(null)
const installError = ref<string | null>(null)

const loadingInfo = ref(true)
const checking = ref(false)
const downloadStarting = ref(false)
const cancelling = ref(false)
const installLoading = ref(false)
const loadingReadiness = ref(false)

const showInstallModal = ref(false)
const forceMode = ref(false)

let pollTimer: ReturnType<typeof setInterval> | null = null
let notifiedState: string | null = null

const ACTIVE_POLL_STATES = new Set(['downloading', 'verifying', 'preparing', 'installing'])
const BUSY_STATES = new Set(['checking', 'downloading', 'verifying', 'preparing', 'installing'])

const STATE_LABELS: Record<string, string> = {
  idle: '未检查',
  checking: '检查中',
  available: '发现新版本',
  up_to_date: '已是最新',
  downloading: '下载中',
  verifying: '校验中',
  ready_to_install: '已准备安装',
  preparing: '准备安装',
  installing: '安装中',
  succeeded: '更新成功',
  failed: '更新失败',
  canceled: '已取消',
  rolled_back: '已回滚',
  rollback_failed: '回滚失败',
}

function errorText(e: unknown): string {
  if (e instanceof Error && e.message) return e.message
  return String(e)
}

const state = computed(() => status.value?.state || info.value?.state || 'idle')
const stateLabel = computed(() => STATE_LABELS[state.value] || state.value)
const stateTagType = computed<'default' | 'success' | 'info' | 'warning' | 'error'>(() => {
  switch (state.value) {
    case 'up_to_date':
    case 'succeeded':
      return 'success'
    case 'available':
    case 'ready_to_install':
      return 'info'
    case 'checking':
    case 'downloading':
    case 'verifying':
    case 'preparing':
    case 'installing':
      return 'warning'
    case 'failed':
    case 'rollback_failed':
      return 'error'
    case 'rolled_back':
      return 'warning'
    default:
      return 'default'
  }
})

const currentVersion = computed(() => status.value?.current_version || info.value?.current_version || '-')
const latestVersion = computed(() => status.value?.latest_version || null)
const displayName = computed(() => status.value?.display_name || (latestVersion.value ? `Director-Lab ${latestVersion.value}` : ''))
const releaseNotes = computed(() => status.value?.release_notes || [])
const history = computed(() => status.value?.history || [])
const historyOlder = computed(() => history.value.filter((h) => h.version !== latestVersion.value))
const hasUpdate = computed(() => Boolean(status.value?.has_update))
const forceUpdate = computed(() => Boolean(status.value?.force_update))
const isBusy = computed(() => BUSY_STATES.has(state.value))
const isDownloading = computed(() => state.value === 'downloading' || state.value === 'verifying')
const isInstalling = computed(() => state.value === 'preparing' || state.value === 'installing')
const canCheck = computed(() => !isBusy.value)
const canDownload = computed(
  () => hasUpdate.value && !isBusy.value && ['available', 'canceled', 'failed'].includes(state.value)
)
const canInstall = computed(() => state.value === 'ready_to_install' && !isBusy.value)
const hasActiveTasks = computed(() => readiness.value?.has_active_tasks === true)
const installDisabled = computed(
  () => !!readiness.value && (!readiness.value.ready_to_install || readiness.value.has_active_tasks)
)
const securityStageText = computed(() => {
  switch (state.value) {
    case 'ready_to_install':
    case 'preparing':
    case 'installing':
    case 'succeeded':
      return '更新清单已通过 Ed25519 签名验证 · 下载文件已通过大小与 SHA-256 校验'
    case 'downloading':
    case 'verifying':
      return '更新清单已通过 Ed25519 签名验证 · 下载完成后校验大小与 SHA-256'
    case 'available':
    case 'canceled':
      return '更新清单已通过 Ed25519 签名验证'
    default:
      return ''
  }
})
const progressPercent = computed(() => Math.max(0, Math.min(100, Number(status.value?.progress || 0))))
const platformLabel = computed(() => {
  const p = info.value?.platform || ''
  if (p === 'windows-x64') return 'Windows x64'
  return p || '未知平台'
})
const updateSourceLabel = computed(() => {
  if (!info.value) return '读取中'
  if (info.value.update_source_configured && info.value.signature_configured) return '已配置'
  if (!info.value.update_source_configured) return '未配置更新源'
  return '未配置签名公钥'
})
const checkedAtLabel = computed(() => formatDateTime(status.value?.checked_at || info.value?.checked_at))
const targetWritableFalse = computed(
  () => readiness.value?.checks?.target_writable === false && state.value === 'ready_to_install'
)
const manualDownloadHint = computed(() => {
  const base = info.value?.data_dir || ''
  const version = status.value?.target_version || latestVersion.value || '<版本>'
  return base ? `${base}/update/downloads/${version}` : `%APPDATA%/DirectorLab/data/update/downloads/${version}`
})
const installModalTitle = computed(() => (forceMode.value ? '仍有活动任务正在运行' : '确认安装更新'))
const installButtonText = computed(() => (forceMode.value ? '仍然退出并更新' : '重启并安装更新'))
const installBlockedReasons = computed(() => readiness.value?.reasons || [])

function formatBytes(value: number | null | undefined): string {
  const n = Number(value || 0)
  if (!Number.isFinite(n) || n <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB']
  let idx = 0
  let v = n
  while (v >= 1024 && idx < units.length - 1) {
    v /= 1024
    idx += 1
  }
  return `${idx === 0 ? v.toFixed(0) : v.toFixed(1)} ${units[idx]}`
}

function formatSpeed(value: number | null | undefined): string {
  const n = Number(value || 0)
  if (!Number.isFinite(n) || n <= 0) return ''
  return `${formatBytes(n)}/s`
}

function formatDateTime(value?: string | null): string {
  if (!value) return '尚未检查'
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return value
  return d.toLocaleString('zh-CN', { hour12: false })
}

async function loadInfo() {
  loadingInfo.value = true
  try {
    info.value = await getUpdateInfo()
  } catch (e) {
    actionError.value = `读取版本信息失败：${errorText(e)}`
  } finally {
    loadingInfo.value = false
  }
}

async function refreshStatus(silent = true) {
  try {
    const next = await getUpdateStatus()
    status.value = next
    if (!silent) actionError.value = null
  } catch (e) {
    if (isInstalling.value) {
      // 更新器正在重启应用，期间后端会短暂不可达：保持轮询等待新进程恢复
      return
    }
    if (!silent) actionError.value = `读取更新状态失败：${errorText(e)}`
  }
}

async function loadReadiness() {
  loadingReadiness.value = true
  try {
    readiness.value = await getUpdateReadiness()
  } catch (e) {
    readiness.value = null
    actionError.value = `检查安装条件失败：${errorText(e)}`
  } finally {
    loadingReadiness.value = false
  }
}

async function doCheck(silent = false) {
  if (checking.value || isBusy.value) return
  checking.value = true
  actionError.value = null
  try {
    const res = await checkUpdate()
    await refreshStatus(false)
    if (!silent) {
      if (res.has_update) message.success(`发现新版本 v${res.latest_version}`)
      else message.success('当前已是最新版本')
    }
  } catch (e) {
    actionError.value = `无法检查更新：${errorText(e)}`
    if (!silent) message.error(actionError.value)
    await refreshStatus(true)
  } finally {
    checking.value = false
  }
}

async function doDownload() {
  if (downloadStarting.value || isBusy.value) return
  downloadStarting.value = true
  actionError.value = null
  try {
    await startUpdateDownload()
    await refreshStatus(false)
    message.info('已开始下载更新包')
  } catch (e) {
    actionError.value = `开始下载失败：${errorText(e)}`
    message.error(actionError.value)
  } finally {
    downloadStarting.value = false
  }
}

async function doCancel() {
  if (cancelling.value) return
  cancelling.value = true
  try {
    await cancelUpdateDownload()
    await refreshStatus(true)
    message.info('正在取消下载…')
  } catch (e) {
    actionError.value = `取消失败：${errorText(e)}`
    message.error(actionError.value)
  } finally {
    cancelling.value = false
  }
}

async function openInstallDialog(forceRequested = false) {
  installError.value = null
  await loadReadiness()
  if (!readiness.value) return
  if (!readiness.value.ready_to_install) {
    message.warning(readiness.value.message || '当前环境不满足安装条件')
    return
  }
  if (readiness.value.has_active_tasks && !forceRequested) {
    message.warning(readiness.value.message || '仍有任务正在运行或排队，请等待任务完成后再更新')
    return
  }
  forceMode.value = readiness.value.has_active_tasks
  showInstallModal.value = true
}

async function confirmInstall() {
  if (installLoading.value) return
  installLoading.value = true
  installError.value = null
  try {
    await installUpdate({
      confirmed: true,
      force: forceMode.value,
      confirm_interrupt: forceMode.value,
    })
    showInstallModal.value = false
    await refreshStatus(true)
    message.success('更新器已启动，应用即将关闭并重新打开')
  } catch (e) {
    installError.value = errorText(e)
    message.error(installError.value)
    await loadReadiness()
    await refreshStatus(true)
  } finally {
    installLoading.value = false
  }
}

function stopPolling() {
  if (pollTimer !== null) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

function startPolling() {
  if (pollTimer !== null) return
  pollTimer = setInterval(() => {
    if (ACTIVE_POLL_STATES.has(state.value)) {
      void refreshStatus(true)
    } else {
      stopPolling()
    }
  }, 1000)
}

watch(
  () => status.value?.state,
  (nextState) => {
    if (!nextState) return
    if (ACTIVE_POLL_STATES.has(nextState)) startPolling()
    else stopPolling()
    if (nextState === 'ready_to_install') void loadReadiness()
    if (nextState !== notifiedState) {
      notifiedState = nextState
      if (nextState === 'succeeded') {
        message.success(`已成功更新到 v${status.value?.latest_version || currentVersion.value}`)
        void loadInfo()
      } else if (nextState === 'rolled_back') {
        message.warning('更新失败，已自动恢复到旧版本')
        void loadInfo()
      } else if (nextState === 'rollback_failed') {
        message.error('更新失败且自动回滚失败，请查看备份与更新日志')
      }
    }
  }
)

onMounted(async () => {
  await Promise.all([loadInfo(), refreshStatus(false)])
  if (state.value === 'ready_to_install') await loadReadiness()
  if (
    info.value?.update_source_configured &&
    info.value?.signature_configured &&
    ['idle', 'up_to_date'].includes(state.value)
  ) {
    void doCheck(true)
  }
  if (ACTIVE_POLL_STATES.has(state.value)) startPolling()
})

onUnmounted(() => {
  stopPolling()
})
</script>

<template>
  <div class="about-update">
    <h2 class="visually-hidden">关于与更新</h2>

    <!-- 软件信息 -->
    <section class="au-card au-software" aria-labelledby="au-software-title">
      <div class="au-brand-row">
        <div class="au-brand-icon" aria-hidden="true">
          <n-icon :component="FilmOutline" :size="34" />
        </div>
        <div class="au-brand-text">
          <p id="au-software-title" class="au-title">Director-Lab 漫剧生产系统</p>
          <p class="au-subtitle">本地化 AI 短剧生产平台 · Windows 免安装版</p>
        </div>
        <n-tag :bordered="false" :type="stateTagType" size="small" class="au-state-tag">
          {{ stateLabel }}
        </n-tag>
      </div>

      <dl class="au-meta-grid">
        <div class="au-meta-item">
          <dt class="au-meta-label">当前版本</dt>
          <dd class="au-meta-value">v{{ currentVersion }}</dd>
        </div>
        <div class="au-meta-item">
          <dt class="au-meta-label">运行平台</dt>
          <dd class="au-meta-value">{{ platformLabel }}</dd>
        </div>
        <div class="au-meta-item">
          <dt class="au-meta-label">更新通道</dt>
          <dd class="au-meta-value">正式版 · stable</dd>
        </div>
        <div class="au-meta-item">
          <dt class="au-meta-label">更新器版本</dt>
          <dd class="au-meta-value">v{{ info?.updater_version || '-' }}</dd>
        </div>
        <div class="au-meta-item">
          <dt class="au-meta-label">更新源</dt>
          <dd class="au-meta-value">{{ loadingInfo ? '读取中' : updateSourceLabel }}</dd>
        </div>
        <div class="au-meta-item">
          <dt class="au-meta-label">最近检查</dt>
          <dd class="au-meta-value">{{ checkedAtLabel }}</dd>
        </div>
      </dl>
    </section>

    <!-- 版本更新 -->
    <section class="au-card au-update" aria-labelledby="au-update-title">
      <div class="au-section-head">
        <div>
          <h3 id="au-update-title" class="au-section-title">版本更新</h3>
          <p class="au-section-desc">通过 HTTPS 下载并校验官方更新包，由独立更新器替换程序；用户数据保存在 %APPDATA%\DirectorLab，不随更新覆盖。</p>
        </div>
        <div class="au-actions">
          <n-button
            size="small"
            :loading="checking"
            :disabled="!canCheck"
            @click="doCheck(false)"
          >
            <template #icon><n-icon :component="RefreshOutline" /></template>
            检查更新
          </n-button>
          <n-button
            v-if="isDownloading"
            size="small"
            type="error"
            secondary
            :loading="cancelling"
            @click="doCancel"
          >
            <template #icon><n-icon :component="AlertCircleOutline" /></template>
            取消下载
          </n-button>
          <n-button
            v-else-if="canDownload"
            size="small"
            type="primary"
            :loading="downloadStarting"
            @click="doDownload"
          >
            <template #icon><n-icon :component="DownloadOutline" /></template>
            {{ state === 'canceled' || state === 'failed' ? '重新下载并更新' : '下载并更新' }}
          </n-button>
          <n-button
            v-if="canInstall"
            size="small"
            type="primary"
            :disabled="installDisabled"
            :loading="installLoading || loadingReadiness"
            @click="openInstallDialog(false)"
          >
            <template #icon><n-icon :component="CloudDownloadOutline" /></template>
            立即安装
          </n-button>
          <n-button
            v-if="canInstall && hasActiveTasks"
            size="small"
            type="warning"
            secondary
            :loading="installLoading || loadingReadiness"
            @click="openInstallDialog(true)"
          >
            强制退出并更新…
          </n-button>
        </div>
      </div>

      <div v-if="!info?.is_desktop_build" class="au-notice au-notice-info">
        <n-icon :component="AlertCircleOutline" :size="16" aria-hidden="true" />
        <div>
          <p class="au-notice-title">当前不是 Windows 打包版</p>
          <p class="au-notice-text">在线安装与自动替换仅在 Windows 免安装版 <code>DirectorLab.exe</code> 中可用；当前环境可以查看版本信息，但不能执行在线安装。</p>
        </div>
      </div>

      <div v-if="info && (!info.update_source_configured || !info.signature_configured)" class="au-notice au-notice-warn">
        <n-icon :component="AlertCircleOutline" :size="16" aria-hidden="true" />
        <div>
          <p class="au-notice-title">更新源尚未配置完整</p>
          <p class="au-notice-text">
            尚未配置{{ !info.update_source_configured ? '更新源（update_manifest_url）' : '签名公钥（update_public_key）' }}，
            点击「检查更新」会明确提示失败，不会误报为已是最新。
          </p>
        </div>
      </div>

      <div v-if="actionError" class="au-notice au-notice-error" role="alert">
        <n-icon :component="AlertCircleOutline" :size="16" aria-hidden="true" />
        <div class="au-notice-body">
          <p class="au-notice-title">{{ actionError }}</p>
          <n-button size="tiny" secondary @click="doCheck(false)">重试检查</n-button>
        </div>
      </div>

      <div class="au-version-row">
        <div class="au-version-box">
          <span class="au-version-label">当前版本</span>
          <strong class="au-version-num">v{{ currentVersion }}</strong>
        </div>
        <div class="au-version-arrow" aria-hidden="true">→</div>
        <div class="au-version-box" :class="{ 'is-new': hasUpdate && latestVersion }">
          <span class="au-version-label">最新版本</span>
          <strong class="au-version-num">{{ latestVersion ? `v${latestVersion}` : '—' }}</strong>
        </div>
        <div v-if="latestVersion" class="au-version-note">
          <n-tag v-if="state === 'up_to_date'" :bordered="false" type="success" size="small">
            <template #icon><n-icon :component="CheckmarkCircleOutline" /></template>
            已是最新
          </n-tag>
          <n-tag v-else-if="hasUpdate" :bordered="false" type="info" size="small">可更新</n-tag>
          <n-tag v-if="forceUpdate && hasUpdate" :bordered="false" type="warning" size="small">重要更新</n-tag>
          <span v-if="status?.published_at" class="au-published">发布于 {{ formatDateTime(status.published_at) }}</span>
        </div>
      </div>

      <!-- 进度 / 状态 -->
      <p v-if="securityStageText" class="au-security-line">
        <n-icon :component="ShieldCheckmarkOutline" :size="15" aria-hidden="true" />
        <span>{{ securityStageText }}</span>
      </p>

      <div v-if="isDownloading || state === 'ready_to_install' || isInstalling || state === 'succeeded' || state === 'failed' || state === 'canceled' || state === 'rolled_back' || state === 'rollback_failed' || state === 'available' || state === 'up_to_date' || state === 'checking'" class="au-status-panel">
        <div class="au-status-line">
          <span class="au-status-message">{{ status?.message || '等待检查更新' }}</span>
          <span v-if="isDownloading" class="au-status-numbers">
            {{ formatBytes(status?.downloaded_bytes) }} / {{ formatBytes(status?.total_bytes) }}
            <template v-if="formatSpeed(status?.speed_bytes_per_second)"> · {{ formatSpeed(status?.speed_bytes_per_second) }}</template>
          </span>
        </div>
        <div v-if="isDownloading || state === 'ready_to_install'" class="au-progress" role="progressbar" :aria-valuenow="progressPercent" aria-valuemin="0" aria-valuemax="100">
          <div class="au-progress-fill" :style="{ width: `${progressPercent}%` }" />
        </div>
        <div v-if="isDownloading || state === 'ready_to_install'" class="au-progress-meta">
          <span>{{ progressPercent.toFixed(1) }}%</span>
          <span v-if="state === 'verifying'">正在校验文件大小与 SHA-256…</span>
          <span v-else-if="state === 'ready_to_install'">主程序与更新器已通过 SHA-256 与签名校验</span>
          <span v-else>下载完成后自动校验文件大小与 SHA-256</span>
        </div>
        <p v-if="isInstalling" class="au-install-warning">
          正在替换程序，请勿手动关闭更新器或主程序；应用会自动退出并重新启动。
        </p>
        <div v-if="state === 'failed' || state === 'rollback_failed'" class="au-result au-result-error">
          <p><strong>{{ state === 'rollback_failed' ? '更新失败且回滚失败' : '更新失败' }}：</strong>{{ status?.error_message || status?.message }}</p>
        </div>
        <div v-if="state === 'rolled_back'" class="au-result au-result-warn">
          <p><strong>已恢复到旧版本：</strong>{{ status?.message || '更新失败，已恢复旧程序与数据库备份' }}</p>
        </div>
        <div v-if="state === 'succeeded'" class="au-result au-result-success">
          <p><strong>更新成功：</strong>当前已运行 v{{ currentVersion }}</p>
        </div>
        <p v-if="status?.log_file && ['failed', 'rolled_back', 'rollback_failed', 'succeeded'].includes(state)" class="au-path">
          更新日志：<code>{{ status.log_file }}</code>
        </p>
        <p v-if="status?.recovery_needed" class="au-path au-path-warn">
          上次更新未完成，已保留备份：
          <code v-if="status?.backup_exe">{{ status.backup_exe }}</code>
          <code v-if="status?.database_backup">{{ status.database_backup }}</code>
        </p>
      </div>

      <!-- 安装条件检查 -->
      <div v-if="state === 'ready_to_install' && readiness" class="au-readiness">
        <div v-if="readiness.ready" class="au-notice au-notice-success">
          <n-icon :component="ShieldCheckmarkOutline" :size="16" aria-hidden="true" />
          <div>
            <p class="au-notice-title">安装前检查通过</p>
            <p class="au-notice-text">点击「立即安装」后将创建数据库一致性备份并启动独立更新器。</p>
          </div>
        </div>
        <div v-else-if="readiness.has_active_tasks" class="au-notice au-notice-warn">
          <n-icon :component="AlertCircleOutline" :size="16" aria-hidden="true" />
          <div>
            <p class="au-notice-title">还有 {{ readiness.active_total }} 个任务正在运行或排队</p>
            <p class="au-notice-text">建议等待任务完成后再安装；如有需要，可在安装确认中明确选择强制退出，但这可能中断在途任务。</p>
          </div>
        </div>
        <div v-else class="au-notice au-notice-warn">
          <n-icon :component="AlertCircleOutline" :size="16" aria-hidden="true" />
          <div>
            <p class="au-notice-title">{{ readiness.message || '当前环境不满足安装条件' }}</p>
            <ul v-if="installBlockedReasons.length" class="au-reason-list">
              <li v-for="r in installBlockedReasons" :key="r.code">{{ r.message }}</li>
            </ul>
          </div>
        </div>

        <div v-if="targetWritableFalse" class="au-manual">
          <p class="au-manual-title">程序目录无写入权限：手动更新指引</p>
          <ol class="au-manual-steps">
            <li>关闭 Director-Lab（保存好当前工作）。</li>
            <li>打开下载目录：<code>{{ manualDownloadHint }}</code>，保留已下载并校验通过的 <code>DirectorLab.exe</code> 与 <code>DirectorLabUpdater.exe</code>。</li>
            <li>将新版 <code>DirectorLab.exe</code> 手动替换到当前程序目录（如 C:\Program Files\DirectorLab），或将程序移动到有写入权限的目录。</li>
            <li>重新启动新版程序；项目、数据库与媒体文件不会丢失。</li>
          </ol>
        </div>
      </div>
    </section>

    <!-- 更新日志 -->
    <section class="au-card au-notes" aria-labelledby="au-notes-title">
      <div class="au-section-head">
        <div>
          <h3 id="au-notes-title" class="au-section-title">更新日志</h3>
          <p class="au-section-desc">最新版本更新说明与历史版本记录</p>
        </div>
      </div>

      <div v-if="latestVersion" class="au-latest-notes">
        <div class="au-notes-version">
          <strong>{{ displayName || `Director-Lab ${latestVersion}` }}</strong>
          <span v-if="status?.published_at" class="au-notes-date">{{ formatDateTime(status.published_at) }}</span>
        </div>
        <ul v-if="releaseNotes.length" class="au-notes-list">
          <li v-for="(note, idx) in releaseNotes" :key="idx">{{ note }}</li>
        </ul>
        <p v-else class="au-empty-text">该版本未提供更新说明。</p>
        <a
          v-if="status?.release_url"
          class="au-release-link"
          :href="status.release_url"
          target="_blank"
          rel="noopener noreferrer"
        >
          查看完整发布说明 ↗
        </a>
      </div>
      <p v-else class="au-empty-text">检查更新后，这里会显示最新版本与历史版本的更新说明。</p>

      <div v-if="historyOlder.length" class="au-history">
        <p class="au-history-title">历史版本</p>
        <div v-for="item in historyOlder" :key="item.version" class="au-history-item">
          <div class="au-history-head">
            <span class="au-history-version">v{{ item.version }}</span>
            <span class="au-notes-date">{{ formatDateTime(item.published_at || item.checked_at) }}</span>
          </div>
          <ul v-if="item.release_notes?.length" class="au-notes-list">
            <li v-for="(note, idx) in item.release_notes" :key="idx">{{ note }}</li>
          </ul>
        </div>
      </div>
    </section>

    <!-- 安装确认弹窗 -->
    <n-modal
      v-model:show="showInstallModal"
      preset="card"
      :title="installModalTitle"
      style="width: 520px; max-width: 92vw"
      :bordered="false"
      :mask-closable="!installLoading"
      :closable="!installLoading"
    >
      <div v-if="forceMode" class="au-modal-body">
        <div class="au-notice au-notice-warn">
          <n-icon :component="AlertCircleOutline" :size="16" aria-hidden="true" />
          <div>
            <p class="au-notice-title">仍有 {{ readiness?.active_total || 0 }} 个任务正在运行或排队</p>
            <p class="au-notice-text">强制退出可能中断在途任务（如生成中的图片/视频），未完成的任务可能需要重新提交。</p>
          </div>
        </div>
        <ul v-if="readiness?.active_items?.length" class="au-active-list">
          <li v-for="item in readiness.active_items.slice(0, 5)" :key="`${item.kind}-${item.id}`">
            <span class="au-active-type">{{ item.kind === 'task' ? '任务' : item.kind === 'music' ? '音乐' : item.kind === 'mv' ? 'MV' : '作业' }}</span>
            <span class="au-active-title">{{ item.title || item.type }}</span>
            <span class="au-active-status">{{ item.status }}</span>
          </li>
        </ul>
        <p v-if="(readiness?.active_total || 0) > 5" class="au-empty-text">另有 {{ (readiness?.active_total || 0) - 5 }} 个活动任务未列出。</p>
      </div>
      <div v-else class="au-modal-body">
        <p class="au-modal-text">
          即将关闭当前应用并启动独立更新器，将 Director-Lab 更新到 <strong>v{{ latestVersion }}</strong>。
        </p>
        <p class="au-modal-text">
          安装前会自动创建 SQLite 数据库一致性备份并备份旧程序；项目、剧本、媒体文件与用户配置不会丢失。新版启动验证失败时会自动恢复旧程序与数据库备份。
        </p>
        <p class="au-modal-text au-modal-strong">更新期间请勿手动关闭更新器，应用会自动重新启动。</p>
      </div>

      <div v-if="installError" class="au-notice au-notice-error" role="alert">
        <n-icon :component="AlertCircleOutline" :size="16" aria-hidden="true" />
        <p class="au-notice-title">{{ installError }}</p>
      </div>

      <div class="au-modal-actions">
        <n-button quaternary :disabled="installLoading" @click="showInstallModal = false">取消</n-button>
        <n-button
          :type="forceMode ? 'warning' : 'primary'"
          :loading="installLoading"
          @click="confirmInstall"
        >
          {{ installButtonText }}
        </n-button>
      </div>
    </n-modal>
  </div>
</template>

<style scoped>
.about-update {
  display: flex;
  flex-direction: column;
  gap: var(--sp-4);
}
.au-card {
  background: var(--bg-panel);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  padding: var(--sp-5);
  box-shadow: var(--card-sheen);
}
.au-brand-row {
  display: flex;
  align-items: center;
  gap: var(--sp-4);
  flex-wrap: wrap;
}
.au-brand-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 56px;
  height: 56px;
  border-radius: var(--radius-md);
  color: var(--brand-primary);
  background: var(--brand-soft);
  border: 1px solid var(--brand-line);
  flex-shrink: 0;
}
.au-brand-text {
  flex: 1;
  min-width: 200px;
}
.au-title {
  margin: 0;
  font-size: 18px;
  font-weight: 600;
  color: var(--text-primary);
  letter-spacing: 0.01em;
}
.au-subtitle {
  margin: var(--sp-1) 0 0;
  font-size: 13px;
  color: var(--text-secondary);
}
.au-state-tag {
  flex-shrink: 0;
}
.au-meta-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--sp-3) var(--sp-4);
  margin: var(--sp-4) 0 0;
  padding-top: var(--sp-4);
  border-top: 1px solid var(--border-subtle);
}
.au-meta-item {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}
.au-meta-label {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-secondary);
}
.au-meta-value {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
  overflow-wrap: anywhere;
}
.au-section-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-4);
  flex-wrap: wrap;
}
.au-section-title {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
}
.au-section-desc {
  margin: var(--sp-1) 0 0;
  max-width: 68ch;
  font-size: 13px;
  line-height: 1.55;
  color: var(--text-secondary);
}
.au-actions {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.au-notice {
  display: flex;
  align-items: flex-start;
  gap: var(--sp-2);
  margin-top: var(--sp-3);
  padding: var(--sp-3);
  border-radius: var(--radius);
  border: 1px solid var(--neutral-line);
  background: var(--neutral-soft);
  color: var(--text-primary);
}
.au-notice :deep(.n-icon),
.au-notice > .n-icon {
  flex-shrink: 0;
  margin-top: 1px;
}
.au-notice-body {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  align-items: flex-start;
}
.au-notice-info {
  border-color: var(--brand-line);
  background: var(--brand-soft);
}
.au-notice-warn {
  border-color: var(--warning-line);
  background: var(--warning-soft);
}
.au-notice-error {
  border-color: var(--danger-line);
  background: var(--danger-soft);
}
.au-notice-success {
  border-color: var(--success-line);
  background: var(--success-soft);
}
.au-notice-title {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
  line-height: 1.5;
}
.au-notice-text {
  margin: var(--sp-1) 0 0;
  font-size: 13px;
  line-height: 1.55;
  color: var(--text-secondary);
}
.au-notice-text code,
.au-path code,
.au-manual code {
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--text-primary);
  background: var(--bg-sunken);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  padding: 1px 4px;
  word-break: break-all;
}
.au-version-row {
  display: flex;
  align-items: center;
  gap: var(--sp-4);
  flex-wrap: wrap;
  margin-top: var(--sp-4);
}
.au-version-box {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 150px;
  padding: var(--sp-3) var(--sp-4);
  border-radius: var(--radius-md);
  border: 1px solid var(--border-subtle);
  background: var(--bg-sunken);
}
.au-version-box.is-new {
  border-color: var(--brand-line);
  background: var(--brand-soft);
}
.au-version-label {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-secondary);
}
.au-version-num {
  font-family: var(--font-display);
  font-size: 24px;
  font-weight: 600;
  line-height: 1.1;
  color: var(--text-primary);
}
.au-version-arrow {
  font-size: 18px;
  color: var(--text-tertiary);
}
.au-version-note {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.au-published {
  font-size: 13px;
  color: var(--text-secondary);
}
.au-security-line {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  margin: var(--sp-3) 0 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-secondary);
  line-height: 1.5;
}
.au-security-line :deep(.n-icon) {
  color: var(--state-success);
  flex-shrink: 0;
}
.au-status-panel {
  margin-top: var(--sp-4);
  padding: var(--sp-3) var(--sp-4);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  background: var(--bg-sunken);
}
.au-status-line {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  flex-wrap: wrap;
}
.au-status-message {
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
}
.au-status-numbers {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-secondary);
  font-family: var(--font-mono);
}
.au-progress {
  height: 10px;
  margin-top: var(--sp-3);
  border-radius: var(--radius-pill);
  background: var(--bg-elevated);
  border: 1px solid var(--border-subtle);
  overflow: hidden;
}
.au-progress-fill {
  height: 100%;
  border-radius: var(--radius-pill);
  background: var(--brand-gradient-line);
  transition: width var(--transition-base);
}
.au-progress-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  flex-wrap: wrap;
  margin-top: var(--sp-2);
  font-size: 13px;
  color: var(--text-secondary);
  font-weight: 600;
}
.au-install-warning {
  margin: var(--sp-3) 0 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--state-warning);
  line-height: 1.5;
}
.au-result {
  margin-top: var(--sp-3);
  padding: var(--sp-2) var(--sp-3);
  border-radius: var(--radius);
  border: 1px solid var(--neutral-line);
  font-size: 13px;
  line-height: 1.55;
  color: var(--text-primary);
}
.au-result p {
  margin: 0;
}
.au-result-error {
  border-color: var(--danger-line);
  background: var(--danger-soft);
}
.au-result-warn {
  border-color: var(--warning-line);
  background: var(--warning-soft);
}
.au-result-success {
  border-color: var(--success-line);
  background: var(--success-soft);
}
.au-path {
  margin: var(--sp-2) 0 0;
  font-size: 13px;
  color: var(--text-secondary);
  line-height: 1.5;
  word-break: break-all;
}
.au-path-warn {
  color: var(--state-warning);
  font-weight: 600;
}
.au-readiness {
  margin-top: var(--sp-3);
}
.au-reason-list {
  margin: var(--sp-2) 0 0;
  padding-left: 18px;
  font-size: 13px;
  line-height: 1.6;
  color: var(--text-secondary);
}
.au-manual {
  margin-top: var(--sp-3);
  padding: var(--sp-3);
  border: 1px solid var(--border-strong);
  border-radius: var(--radius);
  background: var(--bg-sunken);
}
.au-manual-title {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.au-manual-steps {
  margin: var(--sp-2) 0 0;
  padding-left: 20px;
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  font-size: 13px;
  line-height: 1.6;
  color: var(--text-secondary);
}
.au-latest-notes {
  margin-top: var(--sp-4);
  padding: var(--sp-3) var(--sp-4);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius);
  background: var(--bg-sunken);
}
.au-notes-version {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-3);
  flex-wrap: wrap;
  font-size: 14px;
  color: var(--text-primary);
}
.au-notes-date {
  font-size: 12px;
  color: var(--text-secondary);
}
.au-notes-list {
  margin: var(--sp-2) 0 0;
  padding-left: 20px;
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 13px;
  line-height: 1.6;
  color: var(--text-secondary);
}
.au-release-link {
  display: inline-block;
  margin-top: var(--sp-2);
  font-size: 13px;
  font-weight: 600;
  color: var(--brand-primary);
  text-decoration: none;
}
.au-release-link:hover {
  color: var(--brand-hover);
  text-decoration: underline;
}
.au-empty-text {
  margin: var(--sp-3) 0 0;
  font-size: 13px;
  color: var(--text-secondary);
}
.au-history {
  margin-top: var(--sp-4);
  padding-top: var(--sp-4);
  border-top: 1px solid var(--border-subtle);
}
.au-history-title {
  margin: 0 0 var(--sp-2);
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.au-history-item {
  padding: var(--sp-2) 0;
  border-top: 1px solid var(--border-subtle);
}
.au-history-item:first-of-type {
  border-top: 0;
}
.au-history-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--sp-3);
  flex-wrap: wrap;
}
.au-history-version {
  font-family: var(--font-display);
  font-size: 16px;
  font-weight: 600;
  color: var(--text-primary);
}
.au-modal-body {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.au-modal-text {
  margin: 0;
  font-size: 13px;
  line-height: 1.65;
  color: var(--text-secondary);
}
.au-modal-strong {
  color: var(--text-primary);
  font-weight: 600;
}
.au-active-list {
  margin: var(--sp-1) 0 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
}
.au-active-list li {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: var(--sp-2) var(--sp-3);
  border-radius: var(--radius-sm);
  background: var(--bg-sunken);
  border: 1px solid var(--border-subtle);
  font-size: 13px;
  min-width: 0;
}
.au-active-type {
  color: var(--text-secondary);
  flex-shrink: 0;
}
.au-active-title {
  flex: 1;
  min-width: 0;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.au-active-status {
  color: var(--state-warning);
  font-family: var(--font-mono);
  flex-shrink: 0;
}
.au-modal-actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: var(--sp-2);
  margin-top: var(--sp-4);
}
@media (max-width: 768px) {
  .au-meta-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .au-card {
    padding: var(--sp-4);
  }
  .au-version-row {
    gap: var(--sp-3);
  }
}
@media (max-width: 480px) {
  .au-meta-grid {
    grid-template-columns: minmax(0, 1fr);
  }
  .au-actions {
    width: 100%;
  }
}
</style>
