<script setup lang="ts">
import { ref } from 'vue'
import { useRouter } from 'vue-router'
import { useMutation } from '@tanstack/vue-query'
import { NButton, NForm, NFormItem, NInput, useMessage } from 'naive-ui'
import type { FormInst, FormRules } from 'naive-ui'
import { createSeries } from '@/api/series'

/**
 * 新建系列：只要求系列名称。
 * 简介、题材、风格、世界观、人物一律不在这里填 —— 世界观与人物档案由
 * 逐集剧本分析自动归纳（计划 §3.3），这里多问一句就是把创作门槛推回给用户。
 */
const router = useRouter()
const message = useMessage()
const formRef = ref<FormInst | null>(null)

const form = ref({ name: '' })

const rules: FormRules = {
  name: [
    { required: true, message: '请输入连续集名称', trigger: ['input', 'blur'] },
    { max: 200, message: '名称不能超过 200 个字符', trigger: ['input', 'blur'] },
  ],
}

const mutation = useMutation({
  mutationFn: (name: string) => createSeries({ name }),
  onSuccess: (data) => {
    message.success('连续集已创建，下一步导入小说或手写章节')
    void router.push({ name: 'series-import', params: { id: data.id } })
  },
  onError: (err: any) => message.error(err?.message ?? '创建失败'),
})

async function onSubmit() {
  try {
    await formRef.value?.validate()
  } catch {
    return
  }
  mutation.mutate(form.value.name.trim())
}

function goBack() {
  void router.push({ name: 'projects' })
}
</script>

<template>
  <div class="series-create-page">
    <div class="create-card">
      <p class="eyebrow">新建连续集</p>
      <h1 class="page-title">先给这部连续剧起个名字</h1>
      <p class="page-sub">
        只需要一个名字。创建后进入导入与章节页面；剧本、公共资产出图、分析与制作流程依次完成。
      </p>

      <n-form ref="formRef" :model="form" :rules="rules" label-placement="top">
        <n-form-item label="连续集名称" path="name" required>
          <n-input
            v-model:value="form.name"
            size="large"
            placeholder="例如：铜哨纪事"
            maxlength="200"
            show-count
            @keyup.enter="onSubmit"
          />
        </n-form-item>

        <p class="hint">
          导入小说或手写章节后，系统会逐章生成剧本并自动提取、确认实体表；原文导入时只做换行与缩进清洗，不改写正文。
        </p>

        <div class="actions">
          <n-button quaternary @click="goBack">取消</n-button>
          <n-button type="primary" size="large" :loading="mutation.isPending.value" @click="onSubmit">
            创建并导入小说
          </n-button>
        </div>
      </n-form>
    </div>
  </div>
</template>

<style scoped>
.series-create-page {
  display: flex;
  align-items: flex-start;
  justify-content: center;
  min-height: calc(100vh - var(--app-header-height) - 80px);
  padding: var(--sp-10) var(--sp-4) var(--sp-16);
}
.create-card {
  position: relative;
  width: min(560px, 100%);
  padding: var(--sp-8);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-xl);
  background:
    radial-gradient(120% 80% at 0% 0%, var(--brand-soft) 0%, transparent 58%) padding-box,
    linear-gradient(180deg, var(--overlay-hover) 0%, transparent 40%) padding-box,
    var(--bg-panel) padding-box;
  box-shadow: var(--card-sheen);
  overflow: hidden;
}
.eyebrow {
  margin: 0;
  font-family: var(--font-mono);
  font-size: 10.5px;
  letter-spacing: 0.16em;
  text-transform: uppercase;
  color: var(--brand-hover);
}
.page-title {
  margin: var(--sp-2) 0 0;
  font-family: var(--font-display);
  font-size: 26px;
  line-height: 1.25;
  font-weight: 700;
  letter-spacing: -0.02em;
  color: var(--text-primary);
}
.page-sub {
  margin: var(--sp-3) 0 var(--sp-6);
  font-size: 13px;
  line-height: 1.7;
  color: var(--text-secondary);
}
.hint {
  margin: var(--sp-4) 0 0;
  padding: var(--sp-3) var(--sp-4);
  border-left: 2px solid var(--border-strong);
  font-size: 12px;
  line-height: 1.7;
  color: var(--text-tertiary);
}
.actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--sp-3);
  margin-top: var(--sp-6);
  padding-top: var(--sp-4);
  border-top: 1px solid var(--border-subtle);
}

@media (max-width: 768px) {
  .series-create-page {
    padding: var(--sp-6) var(--sp-4) var(--sp-12);
  }
  .create-card {
    padding: var(--sp-5);
  }
  .page-title {
    font-size: 22px;
  }
  .actions {
    flex-direction: column-reverse;
  }
  .actions :deep(.n-button) {
    width: 100%;
  }
}
</style>
