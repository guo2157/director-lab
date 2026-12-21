export interface UpdateHistoryItem {
  version: string
  published_at?: string | null
  release_notes: string[]
  checked_at?: string | null
}

export interface UpdateInfo {
  current_version: string
  updater_version: string
  platform: string
  is_desktop_build: boolean
  app_path: string | null
  channel: string
  update_source_configured: boolean
  signature_configured: boolean
  state: string
  checked_at?: string | null
  data_dir?: string
}

export interface UpdateCheckResponse {
  current_version: string
  latest_version: string | null
  has_update: boolean
  state: string
  channel: string
  display_name?: string | null
  published_at?: string | null
  release_notes: string[]
  release_url?: string | null
  force_update: boolean
  min_updater_version?: string | null
  updater_upgrade_required: boolean
  checked_at?: string | null
  history: UpdateHistoryItem[]
}

export interface UpdateDownloadedAsset {
  file_name?: string | null
  size?: number | null
  sha256?: string | null
  ready: boolean
}

export interface UpdateStatus {
  state: string
  phase?: string | null
  message: string
  error_code?: string | null
  error_message?: string | null
  current_version: string
  updater_version: string
  latest_version?: string | null
  target_version?: string | null
  has_update: boolean
  display_name?: string | null
  published_at?: string | null
  release_notes: string[]
  release_url?: string | null
  force_update: boolean
  checked_at?: string | null
  downloaded_bytes: number
  total_bytes: number
  progress: number
  speed_bytes_per_second: number
  downloaded: Record<string, UpdateDownloadedAsset>
  run_id?: string | null
  backup_exe?: string | null
  database_backup?: string | null
  log_file?: string | null
  target_exe?: string | null
  recovery_needed: boolean
  updated_at?: string | null
  history: UpdateHistoryItem[]
}

export interface UpdateReadiness {
  ready: boolean
  ready_to_install: boolean
  requires_force_confirmation: boolean
  active_tasks: number
  active_jobs: number
  active_total: number
  has_active_tasks: boolean
  active_items: Array<{ kind: string; id: string; type: string; status: string; title: string }>
  checks: Record<string, boolean>
  reasons: Array<{ code: string; message: string; check?: string }>
  disk_free_bytes?: number | null
  disk_required_bytes?: number | null
  message: string
  current_version: string
  target_version?: string | null
  state: string
}

export interface UpdateInstallResponse {
  ok: boolean
  state: string
  run_id: string
  target_version: string
  message: string
  log_file?: string | null
  backup_exe?: string | null
  database_backup?: string | null
}
