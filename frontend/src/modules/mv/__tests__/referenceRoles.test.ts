import { describe, expect, it } from 'vitest'
import type { ReferenceRole } from '@/api/mv'
import {
  applyPairDefaultOnAppend,
  applySingleDefaultAfterRemove,
  defaultRoleForAppend,
  maxReferenceCount,
  validateReferenceRoles,
  type RoleDraft,
} from '../referenceRoles'

function append(taskType: 'digital' | 'sing', items: RoleDraft[]): RoleDraft[] {
  const role = defaultRoleForAppend(taskType, items)
  applyPairDefaultOnAppend(taskType, items)
  items.push({ role, roleManual: false })
  return items
}

describe('参考图角色默认值', () => {
  it('digital：第 1 张 composite，追加第 2 张时变为 scene + portrait', () => {
    const items = append('digital', [])
    expect(items.map((i) => i.role)).toEqual(['composite'])
    append('digital', items)
    expect(items.map((i) => i.role)).toEqual(['scene', 'portrait'])
  })

  it('digital：第 3 张默认补 prop，组合合法', () => {
    const items = append('digital', [])
    append('digital', items)
    append('digital', items)
    expect(items.map((i) => i.role)).toEqual(['scene', 'portrait', 'prop'])
    expect(validateReferenceRoles('digital', items.map((i) => i.role))).toBeNull()
  })

  it('sing：1 张 composite，2 张 scene + portrait', () => {
    const items = append('sing', [])
    expect(items.map((i) => i.role)).toEqual(['composite'])
    append('sing', items)
    expect(items.map((i) => i.role)).toEqual(['scene', 'portrait'])
  })

  it('用户手动改过角色后不再自动套默认值', () => {
    const items: RoleDraft[] = [{ role: 'composite', roleManual: true }]
    append('digital', items)
    expect(items.map((i) => i.role)).toEqual(['composite', 'portrait'])
  })

  it('移除后仅剩未手动修改的 scene 时回落为 composite', () => {
    const items = append('digital', [])
    append('digital', items)
    items.splice(1, 1)
    applySingleDefaultAfterRemove('digital', items)
    expect(items[0].role).toBe('composite')
    // 手动选择过的角色不回落
    const manual: RoleDraft[] = [{ role: 'scene', roleManual: true }]
    applySingleDefaultAfterRemove('digital', manual)
    expect(manual[0].role).toBe('scene')
  })

  it('最大参考图数量：digital 3、sing 2、mv 取 meta', () => {
    expect(maxReferenceCount('digital')).toBe(3)
    expect(maxReferenceCount('sing')).toBe(2)
    expect(maxReferenceCount('mv', 5)).toBe(5)
  })
})

describe('参考图角色校验（与后端 validate_manifest 一致）', () => {
  const v = (roles: ReferenceRole[]) => validateReferenceRoles('digital', roles)

  it('composite 单独一张合法，与其它角色并存报错', () => {
    expect(v(['composite'])).toBeNull()
    expect(v(['composite', 'portrait'])).toContain('单独')
    expect(v(['composite', 'scene'])).toContain('单独')
  })

  it('portrait 可搭配 scene / prop / style', () => {
    expect(v(['portrait'])).toBeNull()
    expect(v(['portrait', 'scene'])).toBeNull()
    expect(v(['portrait', 'scene', 'prop'])).toBeNull()
    expect(v(['portrait', 'style'])).toBeNull()
    expect(v(['prop', 'portrait'])).toBeNull()
  })

  it('只给 scene 或超出上限不合法', () => {
    expect(v(['scene'])).toContain('人物')
    expect(v(['portrait', 'scene', 'prop', 'style'])).toContain('最多')
    expect(v([])).not.toBeNull()
  })

  it('重复角色受张数限制约束', () => {
    expect(v(['portrait', 'portrait'])).toContain('人物')
    expect(v(['portrait', 'scene', 'scene'])).toContain('场景')
    expect(v(['portrait', 'prop', 'prop'])).toBeNull()
    expect(v(['portrait', 'prop', 'prop', 'style'])).toContain('最多')
  })

  it('sing 仅校验 1–2 张', () => {
    expect(validateReferenceRoles('sing', ['composite'])).toBeNull()
    expect(validateReferenceRoles('sing', ['scene', 'portrait'])).toBeNull()
    expect(validateReferenceRoles('sing', [])).not.toBeNull()
    expect(validateReferenceRoles('sing', ['portrait', 'scene', 'prop'])).not.toBeNull()
  })

  it('mv 不做角色校验', () => {
    expect(validateReferenceRoles('mv', [])).toBeNull()
  })
})
