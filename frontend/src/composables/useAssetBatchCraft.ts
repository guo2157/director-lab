/** 资产批量提交：并发发起、逐项收集结果（成功/失败原因）。
 *
 * 从 AssetsView 抽出的原因：批量提交是最容易膨胀的一段逻辑（并发控制、
 * 结果分类、失败明细），放在视图里既难复用也难测试。视图只负责选哪些项、
 * 成功后如何提示；这里保证「每项独立成败、不因一项失败中断整批」。
 */
import { ref } from 'vue'

export interface BatchCraftItem {
  id: string
  name: string
  kind: string
}

export interface BatchCraftResult extends BatchCraftItem {
  unit: string
  ok: boolean
  error?: string
}

/** 批量提交结果分类：成功项、成功任务 ID、失败项 */
export interface BatchCraftOutcome {
  okItems: BatchCraftItem[]
  jobIds: string[]
  failed: BatchCraftResult[]
}

export const ASSET_UNIT_BY_KIND: Record<string, string> = {
  character: '定妆图',
  scene: '基准图',
  prop: '锚定图',
}

function errorText(reason: unknown): string {
  if (reason instanceof Error) return reason.message
  return typeof reason === 'string' ? reason : '提交失败'
}

export function useAssetBatchCraft(
  submit: (item: BatchCraftItem) => Promise<unknown>,
  unitOf: (kind: string) => string = (kind) => ASSET_UNIT_BY_KIND[kind] ?? '',
) {
  /** 最近一次批量提交的逐项结果（工具栏展开明细用） */
  const results = ref<BatchCraftResult[]>([])
  const submitting = ref(false)

  async function submitAll(items: BatchCraftItem[]): Promise<BatchCraftOutcome> {
    submitting.value = true
    try {
      const settled = await Promise.allSettled(items.map((it) => submit(it)))
      const okItems: BatchCraftItem[] = []
      const jobIds: string[] = []
      results.value = settled.map((r, i) => {
        const it = items[i]
        if (r.status === 'fulfilled') {
          okItems.push(it)
          const jobId = (r.value as { job?: { id?: string } } | undefined)?.job?.id
          if (jobId) jobIds.push(jobId)
          return { id: it.id, name: it.name, kind: it.kind, unit: unitOf(it.kind), ok: true }
        }
        return {
          id: it.id,
          name: it.name,
          kind: it.kind,
          unit: unitOf(it.kind),
          ok: false,
          error: errorText(r.reason),
        }
      })
      return { okItems, jobIds, failed: results.value.filter((r) => !r.ok) }
    } finally {
      submitting.value = false
    }
  }

  return { results, submitting, submitAll }
}
