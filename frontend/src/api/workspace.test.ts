import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'
import { WORKSPACE_EVENT_TYPES } from './workspace'

/**
 * 前后端事件白名单一致性校验（Phase E · E0）
 *
 * 背景：workspace_event outbox 的事件类型受后端 EVENT_TYPES 白名单约束，
 * 前端 api/workspace.ts::WORKSPACE_EVENT_TYPES 是它的镜像。两边任一侧漏改，
 * 都会导致「后端发了前端不认识」或「前端订阅了后端从不发」的静默漂移。
 *
 * 本测试直接读取后端源码解析集合，不做人工维护的第二份清单。
 */

/** 后端白名单文件（相对本测试文件定位，兼容 CI 与本地） */
const BACKEND_SOURCE = fileURLToPath(
  new URL('../../../backend/app/services/workspace_event.py', import.meta.url),
)

/** 从后端源码中解析 EVENT_TYPES 的字符串字面量集合 */
function parseBackendEventTypes(source: string): string[] {
  const anchor = source.indexOf('EVENT_TYPES')
  if (anchor < 0) throw new Error('未在后端源码中找到 EVENT_TYPES 定义')

  // 从 EVENT_TYPES 之后第一个 { 开始，按大括号配平截取集合块
  const blockStart = source.indexOf('{', anchor)
  if (blockStart < 0) throw new Error('EVENT_TYPES 未使用 {...} 集合字面量')
  let depth = 0
  let blockEnd = -1
  for (let i = blockStart; i < source.length; i += 1) {
    const ch = source[i]
    if (ch === '{') depth += 1
    else if (ch === '}') {
      depth -= 1
      if (depth === 0) {
        blockEnd = i
        break
      }
    }
  }
  if (blockEnd < 0) throw new Error('EVENT_TYPES 集合块未闭合')

  // 去掉行注释，避免注释里的示例字符串被当成事件类型
  const cleaned = source
    .slice(blockStart, blockEnd + 1)
    .split('\n')
    .map((line) => line.replace(/#.*$/, ''))
    .join('\n')

  const literals = cleaned.match(/"[^"]+"/g) ?? []
  return literals.map((item) => item.slice(1, -1))
}

describe('工作台事件白名单', () => {
  it('前后端事件类型集合逐字一致', () => {
    const backendTypes = new Set(parseBackendEventTypes(readFileSync(BACKEND_SOURCE, 'utf8')))
    const frontendTypes = new Set<string>(Object.values(WORKSPACE_EVENT_TYPES))

    // 后端发出但前端未登记
    const missingInFrontend = [...backendTypes].filter((t) => !frontendTypes.has(t)).sort()
    // 前端登记但后端从不发出
    const unknownInBackend = [...frontendTypes].filter((t) => !backendTypes.has(t)).sort()

    expect(missingInFrontend).toEqual([])
    expect(unknownInBackend).toEqual([])
  })

  it('包含 Agent 与审核两类事件，共 9 个', () => {
    const values = Object.values(WORKSPACE_EVENT_TYPES)
    const agentTypes = values.filter((t) => t.startsWith('agent.'))
    const reviewTypes = values.filter((t) => t.startsWith('review.'))
    expect(agentTypes).toHaveLength(7)
    expect(reviewTypes).toHaveLength(2)
  })

  it('前端登记的事件类型没有重复值', () => {
    const values = Object.values(WORKSPACE_EVENT_TYPES)
    expect(new Set(values).size).toBe(values.length)
  })
})
