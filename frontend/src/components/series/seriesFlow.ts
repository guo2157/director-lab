import type { FlowStep } from './SeriesProgressRail.vue'

/** 连续集 4 步流程的唯一配置：导入与章节 → 剧本 → 公共资产出图 → 分析与制作。 */
export const SERIES_FLOW_STEPS: FlowStep[] = [
  { key: 'import', no: '01', label: '导入与章节', routeName: 'series-import' },
  { key: 'scripts', no: '02', label: '剧本', routeName: 'series-scripts' },
  { key: 'assets', no: '03', label: '公共资产出图', routeName: 'series-assets' },
  { key: 'production', no: '04', label: '分析与制作', routeName: 'series-episodes' },
]

export function buildSeriesFlowSteps(
  counts: Partial<Record<string, string | number>> = {},
): FlowStep[] {
  return SERIES_FLOW_STEPS.map((step) => ({ ...step, count: counts[step.key] }))
}
