/**
 * 系列重构浏览器 E2E（Playwright-core + 本机 Chrome）。
 *
 * 前置：
 *   1. backend 运行在 http://127.0.0.1:8010（临时库 + mock LLM）
 *   2. mock LLM 运行在 http://127.0.0.1:8899
 *   3. frontend dev server 运行在 http://127.0.0.1:5174（代理到 8010）
 *
 * 运行：node e2e/series-e2e.mjs
 */
import { chromium } from 'playwright-core'
import fs from 'node:fs/promises'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const BASE = process.env.E2E_BASE_URL || 'http://127.0.0.1:5174'
const SHOT_DIR = path.resolve(__dirname, '../../docs/uiux/screenshots/series-v2')
const CHROME =
  process.env.E2E_CHROME || 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe'

function log(step) {
  console.log(`[e2e] ${step}`)
}

function assert(condition, message) {
  if (!condition) throw new Error(message)
}

async function waitEnabled(locator, timeout = 15000) {
  const deadline = Date.now() + timeout
  while (Date.now() < deadline) {
    if (!(await locator.isDisabled())) return
    await new Promise((resolve) => setTimeout(resolve, 300))
  }
  throw new Error('按钮一直处于禁用状态')
}

async function main() {
  await fs.mkdir(SHOT_DIR, { recursive: true })
  const browser = await chromium.launch({ executablePath: CHROME, headless: true })
  const pageErrors = []
  const context = await browser.newContext({
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
  })
  const page = await context.newPage()
  page.setDefaultTimeout(30000)
  page.on('pageerror', (err) => pageErrors.push(String(err)))

  const name = `E2E验收系列${Date.now().toString().slice(-6)}`
  let seriesId = ''

  try {
    log('打开系列列表并新建系列')
    await page.goto(`${BASE}/series`)
    await page.getByText('系列管理').first().waitFor()
    await page.getByRole('button', { name: '新建系列' }).first().click()
    await page.locator('.create-type-card').filter({ hasText: '系列' }).click()
    await page.locator('input[placeholder="例如：雾港调香师"]').fill(name)
    await page
      .locator('textarea[placeholder="比如：落魄调香师靠气味破案，追查姐姐失踪的真相"]')
      .fill('落魄调香师靠气味追查姐姐失踪的真相')
    await page.getByRole('button', { name: '创建并开始构思' }).click()

    log('进入孵化页，等待方向卡')
    await page.waitForURL(/\/series\/[^/]+\/setup/)
    seriesId = page.url().split('/series/')[1].split('/')[0]
    await page.locator('.direction-card').first().waitFor({ timeout: 60000 })
    assert((await page.locator('.direction-card').count()) === 3, '应返回 3 张方向卡')
    assert((await page.locator('.ask').count()) >= 1, '应展示 AI 追问')

    const confirmButton = page.getByRole('button', { name: '确认设定，开始创作第 1 集' })
    assert(await confirmButton.isDisabled(), '门槛未满足时确认按钮应禁用')

    log('采纳方向卡')
    await page.locator('.direction-card').first().getByRole('button', { name: '选这个' }).click()
    await waitEnabled(confirmButton)
    await page.screenshot({ path: path.join(SHOT_DIR, 'setup-desktop.png'), fullPage: true })

    log('确认设定并进入第 1 集')
    await confirmButton.click()
    await page.waitForURL(new RegExp(`/series/${seriesId}/episodes/1`))
    await page.getByRole('heading', { name: '创作第 1 集' }).waitFor()
    await page.screenshot({ path: path.join(SHOT_DIR, 'episode-idea-desktop.png'), fullPage: true })

    log('生成第 1 集剧本')
    await page.getByRole('button', { name: '生成剧本' }).click()
    const confirmEp1 = page.getByRole('button', { name: '确认第 1 集' })
    await confirmEp1.waitFor({ timeout: 120000 })
    const scriptValue = await page.locator('.editor-column textarea').first().inputValue()
    assert(scriptValue.includes('场景一'), '剧本正文应来自 mock LLM')
    await confirmEp1.click()

    log('等待导演总结')
    await page.getByText('导演总结').first().waitFor({ timeout: 60000 })
    await page.getByRole('button', { name: '续写第 2 集' }).waitFor()
    await page.screenshot({ path: path.join(SHOT_DIR, 'episode-confirmed-desktop.png'), fullPage: true })

    log('续写第 2 集')
    await page.getByRole('button', { name: '续写第 2 集' }).click()
    await page.waitForURL(new RegExp(`/series/${seriesId}/episodes/2`))
    const confirmEp2 = page.getByRole('button', { name: '确认第 2 集' })
    await confirmEp2.waitFor({ timeout: 120000 })
    await confirmEp2.click()
    await page.getByText('导演总结').first().waitFor({ timeout: 60000 })

    log('详情页主操作应为「续写第 3 集」')
    await page.goto(`${BASE}/series/${seriesId}`)
    const primary = page.locator('.detail-head').getByRole('button', { name: '续写第 3 集' })
    await primary.waitFor({ timeout: 30000 })
    await page.screenshot({ path: path.join(SHOT_DIR, 'detail-desktop.png'), fullPage: true })

    log('第 3 集构思页应展示上一集结尾')
    await page.goto(`${BASE}/series/${seriesId}/episodes/3`)
    await page.locator('.prev-block').waitFor({ timeout: 30000 })
    assert((await page.getByRole('button', { name: /确认第/ }).count()) === 0, '空剧集不应出现确认按钮')

    log('非法集号应被拒绝')
    await page.goto(`${BASE}/series/${seriesId}/episodes/9`)
    await page.getByText('集号必须按顺序创作').waitFor({ timeout: 30000 })
    await page.getByRole('button', { name: '去第 3 集' }).waitFor()

    log('修订第 1 集并复核第 2 集')
    await page.goto(`${BASE}/series/${seriesId}/episodes/1`)
    await page.getByRole('button', { name: '修订本集' }).first().click()
    await page.getByText('修订本集的影响分析').first().waitFor()
    await page.getByRole('button', { name: '确认影响，生成修订草稿' }).click()
    const confirmRevision = page.getByRole('button', { name: '确认第 1 集' })
    await confirmRevision.waitFor({ timeout: 60000 })
    await page.getByRole('button', { name: '重新抽取' }).click()
    await page.getByText(/事实：已抽取/).first().waitFor({ timeout: 60000 })
    await confirmRevision.click()
    await page.getByText('导演总结').first().waitFor({ timeout: 60000 })

    await page.goto(`${BASE}/series/${seriesId}/episodes/2`)
    await page.getByText('上游剧集已修订，本集可能需要复核').waitFor({ timeout: 30000 })
    await page.getByRole('button', { name: '保持本集不变，通过复核' }).click()
    await page.getByText('上游剧集已修订，本集可能需要复核').waitFor({ state: 'detached', timeout: 30000 })
    await page.getByText('导演总结').first().waitFor({ timeout: 30000 })

    log('移动端截图')
    const mobile = await browser.newContext({ viewport: { width: 390, height: 844 }, locale: 'zh-CN' })
    const mobilePage = await mobile.newPage()
    mobilePage.setDefaultTimeout(30000)
    await mobilePage.goto(`${BASE}/series/${seriesId}/setup`)
    await mobilePage.getByText('对话').first().waitFor()
    await mobilePage.screenshot({ path: path.join(SHOT_DIR, 'setup-mobile-chat.png'), fullPage: true })
    await mobilePage.getByText('设定卡').first().click()
    await mobilePage.screenshot({ path: path.join(SHOT_DIR, 'setup-mobile-bible.png'), fullPage: true })
    await mobilePage.goto(`${BASE}/series/${seriesId}`)
    await mobilePage.getByText('剧集').first().waitFor()
    await mobilePage.screenshot({ path: path.join(SHOT_DIR, 'detail-mobile.png'), fullPage: true })
    await mobilePage.goto(`${BASE}/series/${seriesId}/episodes/2`)
    await mobilePage.getByText('导演总结').first().waitFor({ timeout: 30000 })
    await mobilePage.screenshot({ path: path.join(SHOT_DIR, 'episode-mobile.png'), fullPage: true })
    await mobile.close()

    assert(pageErrors.length === 0, `页面运行时报错：${pageErrors.join(' | ')}`)
    console.log(`\nE2E PASS：系列 ${seriesId} 全流程通过，截图已保存到 ${SHOT_DIR}`)
    console.log(`系列 ID：${seriesId}`)
  } finally {
    await context.close()
    await browser.close()
  }
}

main().catch((err) => {
  console.error('\nE2E FAIL:', err?.message || err)
  process.exit(1)
})
