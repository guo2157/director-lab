import type { ReferenceRole } from '@/api/mv'

/** 参考图角色元数据（与 backend/app/mv/references.py 保持一致） */
export const REFERENCE_ROLE_LABELS: Record<ReferenceRole, string> = {
  composite: '完整画面',
  portrait: '人物',
  scene: '场景',
  prop: '道具',
  style: '风格',
}

export const REFERENCE_ROLE_OPTIONS: { label: string; value: ReferenceRole }[] = (
  Object.keys(REFERENCE_ROLE_LABELS) as ReferenceRole[]
).map((role) => ({ label: REFERENCE_ROLE_LABELS[role], value: role }))

/** 每个角色允许出现的张数（composite/portrait/scene/style 唯一，prop 最多 2） */
export const REFERENCE_ROLE_LIMITS: Record<ReferenceRole, number> = {
  composite: 1,
  portrait: 1,
  scene: 1,
  prop: 2,
  style: 1,
}

export interface RoleDraft {
  role: ReferenceRole
  /** 用户是否手动选择过角色；未手动改过的项才自动套默认值 */
  roleManual?: boolean
}

type RoleTaskType = 'mv' | 'digital' | 'sing'

export function maxReferenceCount(taskType: RoleTaskType, mvMax = 3): number {
  if (taskType === 'mv') return mvMax
  return taskType === 'digital' ? 3 : 2
}

/**
 * 追加一张参考图时的默认角色。
 * digital：第 1 张 composite；追加第 2 张时（见 applyPairDefaultOnAppend）第 1 张变 scene、新图 portrait；
 * 第 3 张优先补 prop。sing：1 张 composite，2 张 scene + portrait。
 */
export function defaultRoleForAppend(taskType: RoleTaskType, items: RoleDraft[]): ReferenceRole {
  if (taskType === 'sing') return items.length === 0 ? 'composite' : 'portrait'
  if (taskType === 'digital') {
    if (items.length === 0) return 'composite'
    if (items.length === 1) {
      // 若第一张是未手动修改的 composite，追加时组合为 scene + portrait
      if (!items[0].roleManual && items[0].role === 'composite') return 'portrait'
      return items[0].role === 'portrait' ? 'scene' : 'portrait'
    }
    const roles = items.map((item) => item.role)
    if (!roles.includes('portrait')) return 'portrait'
    if (!roles.includes('scene')) return 'scene'
    if (roles.filter((role) => role === 'prop').length < REFERENCE_ROLE_LIMITS.prop) return 'prop'
    return 'style'
  }
  return 'composite'
}

/** digital / sing 追加第 2 张时，未手动改过的首张 composite 自动变为 scene */
export function applyPairDefaultOnAppend(taskType: RoleTaskType, items: RoleDraft[]): void {
  if (taskType !== 'digital' && taskType !== 'sing') return
  if (items.length !== 1) return
  const first = items[0]
  if (!first.roleManual && first.role === 'composite') first.role = 'scene'
}

/** 移除后只剩 1 张：未手动改过的 scene 回落为 composite，恢复单图默认语义 */
export function applySingleDefaultAfterRemove(taskType: RoleTaskType, items: RoleDraft[]): void {
  if (taskType !== 'digital' && taskType !== 'sing') return
  if (items.length !== 1) return
  const only = items[0]
  if (!only.roleManual && only.role === 'scene') only.role = 'composite'
}

/** 前端校验：返回错误提示文案，合法返回 null（规则与后端 validate_manifest 一致） */
export function validateReferenceRoles(taskType: RoleTaskType, roles: ReferenceRole[]): string | null {
  if (taskType === 'mv') return null
  const count = roles.length
  if (taskType === 'sing') {
    if (count < 1 || count > 2) return '请上传 1–2 张人物 / 场景参考图'
    return null
  }
  if (count === 0) return '请上传参考图：完整画面，或人物参考图（可再带场景 / 道具）'
  if (count > 3) return '参考图最多 3 张'
  const counts: Record<string, number> = {}
  for (const role of roles) {
    if (!(role in REFERENCE_ROLE_LIMITS)) return `参考图角色不支持：${role || '空'}`
    counts[role] = (counts[role] ?? 0) + 1
    if (counts[role] > REFERENCE_ROLE_LIMITS[role]) {
      return `${REFERENCE_ROLE_LABELS[role]}（${role}）最多 ${REFERENCE_ROLE_LIMITS[role]} 张`
    }
  }
  if (counts.composite && count > 1) {
    return '完整画面（composite）需单独一张，不能与人物 / 场景等参考图同时使用'
  }
  if (!counts.composite && !counts.portrait) {
    return '必须包含人物参考图（portrait）；只给场景图无法生成口播母版'
  }
  return null
}
