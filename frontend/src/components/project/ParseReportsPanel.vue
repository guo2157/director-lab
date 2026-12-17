<script setup lang="ts">
import type { ScriptReports } from '@/types/script'

/**
 * 解析质检报告（剧本质量 / 解析完整性 / 制作可行性）。
 * - variant="side"：暖钨丝主题放在解析页右侧监看栏，纵向堆叠；
 * - variant="inline"：电青主题放在解析结果面板内，三列横排。
 */
defineProps<{
  loading: boolean
  reports: ScriptReports | null
  variant?: 'side' | 'inline'
}>()

function reportStatusLabel(s: string): string {
  const m: Record<string, string> = { passed: '通过', partial: '部分通过', failed: '未通过', skipped: '未评估' }
  return m[s] ?? s
}
function reportStatusClass(s: string): string {
  if (s === 'passed' || s === 'skipped') return 'status-pass'
  if (s === 'partial') return 'status-warn'
  return 'status-fail'
}
</script>

<template>
  <section class="reports-block" :class="`is-${variant ?? 'side'}`">
    <header class="side-head">
      <h2 class="side-title">质检报告</h2>
      <span v-if="loading && !reports" class="spinner" aria-hidden="true" />
    </header>
    <div v-if="loading && !reports" class="report-loading">报告数据加载中…</div>
    <template v-if="reports">
      <article class="report-card">
        <header class="report-top">
          <h3 class="report-title">剧本质量</h3>
          <span class="report-status" :class="reportStatusClass(reports.quality_report.status)">
            {{ reportStatusLabel(reports.quality_report.status) }}
          </span>
        </header>
        <p class="report-summary">{{ reports.quality_report.summary }}</p>
        <div v-if="reports.quality_report.status !== 'skipped'" class="report-metrics">
          <span>评分 {{ reports.quality_report.items.overall_score }}/10</span>
          <span>问题 {{ reports.quality_report.items.issues_count }} 个</span>
          <span v-if="reports.quality_report.items.severity.critical" class="metric-critical">严重 {{ reports.quality_report.items.severity.critical }}</span>
        </div>
      </article>
      <article class="report-card">
        <header class="report-top">
          <h3 class="report-title">解析完整性</h3>
          <span class="report-status" :class="reportStatusClass(reports.integrity_report.status)">
            {{ reportStatusLabel(reports.integrity_report.status) }}
          </span>
        </header>
        <p class="report-summary">{{ reports.integrity_report.summary }}</p>
        <div v-if="reports.integrity_report.status !== 'skipped'" class="report-metrics">
          <span v-if="reports.integrity_report.items.completion_status" :class="reports.integrity_report.items.completion_status === 'complete' ? 'metric-ok' : 'metric-warn'">
            完成度 {{ reports.integrity_report.items.completion_status }}
          </span>
          <span v-if="reports.integrity_report.items.parsed_episodes != null">
            解析 {{ reports.integrity_report.items.parsed_episodes }}/{{ reports.integrity_report.items.expected_episodes ?? '?' }} 集
          </span>
          <span v-if="reports.integrity_report.items.successful_batches != null">
            成功批次 {{ reports.integrity_report.items.successful_batches }}
          </span>
          <span v-if="reports.integrity_report.items.failed_batches" class="metric-critical">失败批次 {{ reports.integrity_report.items.failed_batches }}</span>
          <span v-if="reports.integrity_report.items.coverage?.dialogues">
            对白匹配 {{ reports.integrity_report.items.coverage.dialogues.matched }}/{{ reports.integrity_report.items.coverage.dialogues.source }}
          </span>
        </div>
      </article>
      <article class="report-card">
        <header class="report-top">
          <h3 class="report-title">制作可行性</h3>
          <span class="report-status" :class="reportStatusClass(reports.feasibility_report.status)">
            {{ reportStatusLabel(reports.feasibility_report.status) }}
          </span>
        </header>
        <p class="report-summary">{{ reports.feasibility_report.summary }}</p>
        <div v-if="reports.feasibility_report.items.total_alerts" class="report-metrics">
          <span :class="reports.feasibility_report.items.total_alerts > 5 ? 'metric-critical' : ''">
            风险项 {{ reports.feasibility_report.items.total_alerts }} 条
          </span>
        </div>
      </article>
    </template>
  </section>
</template>

<style scoped>
.reports-block {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
}
.side-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 0 2px;
}
.side-title {
  margin: 0;
  font-family: var(--font-display);
  font-size: 14px;
  font-weight: 600;
  letter-spacing: 0.05em;
  color: var(--text-secondary);
}
.spinner {
  width: 12px;
  height: 12px;
  border: 1.5px solid var(--brand-line);
  border-top-color: var(--brand-primary);
  border-radius: 50%;
  animation: reports-spin 0.8s linear infinite;
  display: inline-block;
}
@keyframes reports-spin {
  to {
    transform: rotate(360deg);
  }
}
@media (prefers-reduced-motion: reduce) {
  .spinner {
    animation: none;
  }
}
.report-loading {
  font-size: 12px;
  color: var(--text-tertiary);
}
.report-card {
  padding: 12px 14px;
  background: var(--bg-panel);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  min-width: 0;
}
.report-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.report-title {
  margin: 0;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-primary);
}
.report-status {
  flex: none;
  padding: 0 7px;
  font-size: 11px;
  line-height: 18px;
  border-radius: var(--radius-pill);
  border: 1px solid transparent;
  white-space: nowrap;
}
.report-status.status-pass {
  color: var(--state-success);
  background: var(--success-soft);
  border-color: var(--success-line);
}
.report-status.status-warn {
  color: var(--state-warning);
  background: var(--warning-soft);
  border-color: var(--warning-line);
}
.report-status.status-fail {
  color: var(--danger-text);
  background: var(--danger-soft);
  border-color: var(--danger-line);
}
.report-summary {
  margin: 6px 0 0;
  font-size: 12px;
  line-height: 1.65;
  color: var(--text-secondary);
  word-break: break-word;
}
.report-metrics {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 10px;
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--border-subtle);
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-tertiary);
  font-variant-numeric: tabular-nums;
}
.metric-ok {
  color: var(--state-success);
}
.metric-warn {
  color: var(--state-warning);
}
.metric-critical {
  color: var(--danger-text);
}

/* 电青主题：嵌在解析结果面板内，三列横排（旧版报告区） */
.reports-block.is-inline {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--sp-3);
  padding: 0 var(--sp-4) var(--sp-4);
  border-radius: var(--radius-lg);
}
.reports-block.is-inline .side-head {
  display: none;
}
.reports-block.is-inline .report-loading {
  grid-column: 1 / -1;
}
.reports-block.is-inline .report-card {
  background: var(--bg-sunken);
}
@media (max-width: 1100px) {
  .reports-block.is-inline {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
