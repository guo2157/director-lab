import { get, post } from './client'
import type {
  UpdateCheckResponse,
  UpdateInfo,
  UpdateInstallResponse,
  UpdateReadiness,
  UpdateStatus,
} from '@/types/update'

/** 当前版本、平台与更新源配置状态 */
export function getUpdateInfo() {
  return get<UpdateInfo>('/update/info')
}

/** 检查更新（后端下载并验证最新清单签名） */
export function checkUpdate() {
  return post<UpdateCheckResponse>('/update/check')
}

/** 开始下载主程序与独立更新器 */
export function startUpdateDownload() {
  return post<{ ok: boolean; state: string; total_bytes?: number }>('/update/download')
}

/** 查询下载/校验/安装准备状态与进度 */
export function getUpdateStatus() {
  return get<UpdateStatus>('/update/status')
}

/** 取消正在进行的下载 */
export function cancelUpdateDownload() {
  return post<{ ok: boolean; cancel_requested: boolean; state: string }>('/update/cancel')
}

/** 安装前环境与活动任务检查 */
export function getUpdateReadiness() {
  return get<UpdateReadiness>('/update/readiness')
}

/** 用户确认后准备数据库备份、启动独立更新器并优雅退出应用 */
export function installUpdate(payload: { confirmed: boolean; force?: boolean; confirm_interrupt?: boolean }) {
  return post<UpdateInstallResponse>('/update/install', payload)
}
