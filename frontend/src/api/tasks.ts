import { get } from './client'

/** 任务阶段（后端 task_orchestrator.task_payload.stages） */
export interface TaskStageInfo {
  stage_id: string
  stage_index: number
  stage_key: string
  stage_name: string
  status: string
  progress: number
  job_id: string | null
  /** 媒体任务引用（MC3）：音乐 / MV 任务不产生 Job，阶段只挂 ref_type + ref_id */
  ref_type?: string | null
  ref_id?: string | null
}

/** 媒体任务信息（后端 task_payload.media，仅音乐 / MV 任务提供） */
export interface TaskMediaInfo {
  ref_type: string
  ref_id: string
  /** 同类队列中的位次（1 起），非排队状态为 null */
  queue_position: number | null
  /** 预计剩余秒数（后端已把短剧队列算进去，P15） */
  eta_seconds: number | null
}

/** MV 形象资产缩略图（后端 task_payload.media_assets，生成资产阶段展示） */
export interface TaskMediaAsset {
  asset_id: string
  asset_type: string
  name: string
  status: string
  image_url: string | null
}

/** 任务卡片数据（后端 assistant payload.task_card，覆盖 parse/generate/compose/export） */
export interface TaskCardData {
  task_id: string
  task_type: string
  title: string
  status: string
  progress: number
  current_message?: string | null
  /** 任务开始时间（后端 task_payload 提供；解析类任务用它动态计算耗时） */
  started_at?: string | null
  updated_at?: string | null
  /** 后端已推导的耗时秒数（前端自行累加仅作无 started_at 时兜底） */
  elapsed_seconds?: number
  error_code: string | null
  error_msg: string | null
  stages: TaskStageInfo[]
  result: Record<string, unknown> | null
  /** 所属项目：音乐 / MV 任务不绑定项目，可能为 null（P29 / P30） */
  project_id?: string | null
  /** 媒体任务信息：排队位次与预计剩余时间（P15 / P16） */
  media?: TaskMediaInfo | null
  /** MV 形象资产缩略图列表（「生成形象资产」阶段展示） */
  media_assets?: TaskMediaAsset[] | null
}

/** 统一任务事件（/api/tasks/events SSE 与 backfill，seq 严格递增） */
export interface TaskEvent {
  seq: number
  event_type: string
  task_id: string
  status: string | null
  progress: number | null
  updated_at: string | null
  [key: string]: unknown
}

/** 任务详情（GET /api/tasks/{task_id}）：刷新或切换会话后按 task_id 恢复真实进度 */
export interface TaskDetail extends TaskCardData {
  project_id: string | null
  conversation_id: string | null
  message_id: string | null
  current_step: string | null
  current_message: string | null
  started_at: string | null
  updated_at: string | null
  /** 耗时秒数，由后端 started_at 推导，前端不得自行累加 */
  elapsed_seconds: number
}

/** 按 task_id 查询任务真实详情 */
export function getTask(taskId: string) {
  return get<TaskDetail>(`/tasks/${taskId}`)
}

/** 任务事件断线补齐：seq 严格大于给定值，按 seq 升序 */
export function backfillTaskEvents(updatedSinceSeq: number) {
  return get<{ total: number; items: TaskEvent[] }>('/tasks/events/backfill', {
    updated_since_seq: updatedSinceSeq,
  })
}
