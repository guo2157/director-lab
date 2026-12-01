<script setup lang="ts">
/**
 * Agent 运行统计看板（Phase F · F3）
 *
 * 展示 GET /api/agent/metrics 的 16 项指标，按类别分组为卡片。
 * 数据只来自后端查询接口，不依赖 SSE 事件。
 */
import { computed, onMounted, ref } from 'vue'
import { NButton, NIcon, NSpin, NTag, NCard } from 'naive-ui'
import { RefreshOutline, TrendingUpOutline } from '@vicons/ionicons5'
import { getAgentMetrics } from '@/api/agentGoal'
import type { AgentMetricsResponse } from '@/api/agentGoal'

const metrics = ref<AgentMetricsResponse | null>(null)
const loading = ref(false)
const error = ref('')

async function refresh(): Promise<void> {
  loading.value = true
  error.value = ''
  try {
    metrics.value = await getAgentMetrics()
  } catch (e) {
    error.value = e instanceof Error ? e.message : '加载失败'
  } finally {
    loading.value = false
  }
}

const computedAt = computed(() => {
  if (!metrics.value?.computed_at) return '—'
  return new Date(metrics.value.computed_at).toLocaleString('zh-CN')
})

const lifecycleTags = computed(() => {
  const byLife = metrics.value?.goals.by_lifecycle ?? {}
  return Object.entries(byLife).filter(([, v]) => v > 0)
})

onMounted(() => void refresh())
</script>

<template>
  <section class="metrics-dashboard">
    <header class="metrics-head">
      <h2 class="metrics-title">
        <NIcon :component="TrendingUpOutline" :size="20" aria-hidden="true" />
        Agent 运行统计
      </h2>
      <div class="metrics-head-actions">
        <span v-if="metrics" class="metrics-time">刷新于 {{ computedAt }}</span>
        <NButton size="small" :loading="loading" @click="refresh">
          <template #icon><NIcon :component="RefreshOutline" :size="14" /></template>
          刷新
        </NButton>
      </div>
    </header>

    <div v-if="loading && !metrics" class="metrics-state">
      <NSpin size="medium" />
      <p>正在加载指标…</p>
    </div>

    <p v-else-if="error" class="metrics-error">
      加载失败：{{ error }}
      <a href="#" @click.prevent="refresh">重试</a>
    </p>

    <template v-else-if="metrics">
      <div class="metrics-grid">
        <!-- 目标 -->
        <NCard title="目标" size="small" class="metrics-card">
          <dl class="metrics-dl">
            <div class="metrics-item">
              <dt>总数</dt>
              <dd class="metrics-val">{{ metrics.goals.total }}</dd>
            </div>
            <div class="metrics-item">
              <dt>活跃</dt>
              <dd class="metrics-val">{{ metrics.goals.active }}</dd>
            </div>
            <div class="metrics-item">
              <dt>最近 24h 创建</dt>
              <dd class="metrics-val">{{ metrics.goals.created_last_24h }}</dd>
            </div>
          </dl>
          <div v-if="lifecycleTags.length" class="metrics-tags">
            <NTag
              v-for="[label, count] in lifecycleTags"
              :key="label"
              size="tiny"
              :bordered="false"
            >
              {{ label }}：{{ count }}
            </NTag>
          </div>
        </NCard>

        <!-- 计划 -->
        <NCard title="计划" size="small" class="metrics-card">
          <dl class="metrics-dl">
            <div class="metrics-item">
              <dt>总数</dt>
              <dd class="metrics-val">{{ metrics.plans.total }}</dd>
            </div>
            <div class="metrics-item">
              <dt>平均修订/目标</dt>
              <dd class="metrics-val">
                {{ metrics.plans.avg_revisions_per_goal ?? '—' }}
              </dd>
            </div>
          </dl>
        </NCard>

        <!-- 步骤 -->
        <NCard title="步骤" size="small" class="metrics-card">
          <dl class="metrics-dl">
            <div class="metrics-item">
              <dt>总数</dt>
              <dd class="metrics-val">{{ metrics.steps.total }}</dd>
            </div>
            <div class="metrics-item">
              <dt>成功</dt>
              <dd class="metrics-val ok">{{ metrics.steps.succeeded }}</dd>
            </div>
            <div class="metrics-item">
              <dt>失败</dt>
              <dd class="metrics-val fail">{{ metrics.steps.failed }}</dd>
            </div>
            <div class="metrics-item">
              <dt>成功率</dt>
              <dd class="metrics-val">
                {{ metrics.steps.success_rate_pct != null ? metrics.steps.success_rate_pct + '%' : '—' }}
              </dd>
            </div>
            <div class="metrics-item">
              <dt>平均步骤/目标</dt>
              <dd class="metrics-val">
                {{ metrics.steps.avg_steps_per_goal ?? '—' }}
              </dd>
            </div>
          </dl>
        </NCard>

        <!-- 执行 -->
        <NCard title="执行与 LLM" size="small" class="metrics-card">
          <dl class="metrics-dl">
            <div class="metrics-item">
              <dt>执行日志总数</dt>
              <dd class="metrics-val">{{ metrics.execution.total }}</dd>
            </div>
            <div class="metrics-item">
              <dt>平均耗时</dt>
              <dd class="metrics-val">
                {{ metrics.execution.avg_duration_ms != null ? metrics.execution.avg_duration_ms + ' ms' : '—' }}
              </dd>
            </div>
            <div class="metrics-item">
              <dt>LLM 调用次数</dt>
              <dd class="metrics-val">{{ metrics.execution.llm_calls_total }}</dd>
            </div>
            <div class="metrics-item">
              <dt>Prompt Token 合计</dt>
              <dd class="metrics-val">{{ metrics.execution.llm_prompt_tokens_sum }}</dd>
            </div>
            <div class="metrics-item">
              <dt>Completion Token 合计</dt>
              <dd class="metrics-val">{{ metrics.execution.llm_completion_tokens_sum }}</dd>
            </div>
            <div class="metrics-item">
              <dt>最近 24h 执行</dt>
              <dd class="metrics-val">{{ metrics.execution.executed_last_24h }}</dd>
            </div>
          </dl>
        </NCard>

        <!-- 等待 -->
        <NCard title="等待与审批" size="small" class="metrics-card">
          <dl class="metrics-dl">
            <div class="metrics-item">
              <dt>等待中步骤</dt>
              <dd class="metrics-val warn">{{ metrics.waiting.waiting_steps }}</dd>
            </div>
            <div class="metrics-item">
              <dt>等待审批步骤</dt>
              <dd class="metrics-val warn">{{ metrics.waiting.approval_steps }}</dd>
            </div>
          </dl>
        </NCard>
      </div>
    </template>
  </section>
</template>

<style scoped>
.metrics-dashboard {
  max-width: 1200px;
  margin: 0 auto;
  padding: var(--sp-4);
}

.metrics-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  margin-bottom: var(--sp-4);
}

.metrics-title {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  font-size: 18px;
  font-weight: 600;
  margin: 0;
  color: var(--text-primary);
}

.metrics-head-actions {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
}

.metrics-time {
  font-size: 12px;
  color: var(--text-tertiary);
}

.metrics-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: var(--sp-3);
  padding: var(--sp-8) 0;
  color: var(--text-secondary);
}

.metrics-error {
  color: var(--state-danger);
  padding: var(--sp-4);
  background: var(--bg-soft);
  border-radius: var(--radius-md);
}

.metrics-error a {
  color: var(--brand-primary);
  margin-left: var(--sp-2);
}

.metrics-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: var(--sp-3);
}

.metrics-card {
  min-width: 0;
}

.metrics-dl {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: var(--sp-2);
  margin: 0;
}

.metrics-item {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.metrics-item dt {
  font-size: 12px;
  color: var(--text-tertiary);
  margin: 0;
}

.metrics-val {
  font-size: 18px;
  font-weight: 600;
  color: var(--text-primary);
  margin: 0;
  font-variant-numeric: tabular-nums;
}

.metrics-val.ok {
  color: var(--state-success);
}

.metrics-val.fail {
  color: var(--state-danger);
}

.metrics-val.warn {
  color: var(--state-warning);
}

.metrics-tags {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-1);
  margin-top: var(--sp-2);
}
</style>
