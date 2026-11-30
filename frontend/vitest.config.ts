import { fileURLToPath, URL } from 'node:url'
import { defineConfig } from 'vitest/config'

/**
 * 单元测试配置（Agent Runtime Phase E · E0）
 *
 * 只做纯逻辑单测：environment = node，不引入 jsdom / @vue/test-utils。
 * 组件挂载测试需要真实 DOM 与样式变量，成本高且容易与视觉门禁脱节，留待后续按需评估。
 * @ 别名必须与 vite.config.ts 保持一致，否则被测模块之间的 '@/...' 导入会解析失败。
 */
export default defineConfig({
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  test: {
    environment: 'node',
    include: ['src/**/*.{test,spec}.ts'],
  },
})
