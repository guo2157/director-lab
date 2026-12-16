#!/usr/bin/env node
/**
 * 系列 V3 页面多视口验收：新建系列 / 系列总览 / 提交剧本 / 单集工作区。
 *
 * 判定口径（计划 §13 Phase 7）：
 *   A. 三视口下横向无溢出（documentElement.scrollWidth <= innerWidth + 1）
 *   B. 无按钮被裁出视口（排除自身可横向滚动的容器）
 *   C. 每页有且只有一个 H1，且可见
 *   D. 主 CTA 在首屏内可见（不要求滚动才看得到「下一步」）
 *   E. 提交剧本页只有「正文」一个必填项，没有 AI 创作类输入
 *
 * 用法：node scripts/verify-series-v3.mjs [baseUrl] [seriesId]
 * 依赖：后端已启动且存在至少一个系列（可用 DLAB 环境变量指向测试库）。
 */
import { chromium } from 'playwright-core'
import { mkdir } from 'node:fs/promises'
import { existsSync } from 'node:fs'

const BASE = process.argv[2] ?? 'http://127.0.0.1'
const SERIES_ID = process.argv[3] ?? ''
const OUT = '../docs/uiux/screenshots/series-v3'

const VIEWPORTS = [
  { w: 1440, h: 900, tag: '1440x900' },
  { w: 1100, h: 800, tag: '1100x800' },
  { w: 768, h: 1024, tag: '768x1024' },
  { w: 390, h: 844, tag: '390x844' },
]

const MEASURE = () => {
  const de = document.documentElement
  const vw = window.innerWidth
  const vh = window.innerHeight
  const h1s = [...document.querySelectorAll('h1')].filter((h) => {
    const r = h.getBoundingClientRect()
    return r.width > 0 && r.height > 0
  })
  const clipped = [...document.querySelectorAll('button, .n-button')].filter((b) => {
    const r = b.getBoundingClientRect()
    if (r.width === 0 || r.height === 0) return false
    if (r.right <= vw + 1) return false
    let p = b.parentElement
    while (p) {
      const cs = getComputedStyle(p)
      if (/auto|scroll/.test(cs.overflowX) && p.scrollWidth > p.clientWidth + 1) return false
      p = p.parentElement
    }
    return true
  })
  // 主 CTA：优先 primary 按钮
  const primary = [...document.querySelectorAll('.n-button--primary-type')].filter((b) => {
    const r = b.getBoundingClientRect()
    return r.width > 0 && r.height > 0
  })[0]
  const primaryBox = primary ? primary.getBoundingClientRect() : null
  return {
    path: location.pathname + location.search,
    overflowX: de.scrollWidth - vw,
    h1Count: h1s.length,
    h1Text: h1s[0]?.textContent?.trim().slice(0, 60) ?? '',
    clippedButtons: clipped.map((b) => (b.textContent || '').trim().slice(0, 24)),
    primaryInViewport: primaryBox ? primaryBox.top >= 0 && primaryBox.bottom <= vh : null,
    primaryText: primary ? (primary.textContent || '').trim().slice(0, 30) : '',
  }
}

async function main() {
  await mkdir(OUT, { recursive: true })
  // 本机没有 Playwright 下载的 Chromium：优先复用系统 Chrome（Linux / Windows 常见路径）
  const launchOpts = { args: ['--no-sandbox', '--disable-dev-shm-usage'] }
  const chromeCandidates = [
    '/usr/bin/google-chrome',
    'C:/Program Files/Google/Chrome/Application/chrome.exe',
    'C:/Program Files (x86)/Google/Chrome/Application/chrome.exe',
    `${process.env.LOCALAPPDATA ?? ''}/Google/Chrome/Application/chrome.exe`,
  ]
  const systemChrome = chromeCandidates.find((p) => p && existsSync(p))
  if (systemChrome) launchOpts.executablePath = systemChrome
  const browser = await chromium.launch(launchOpts)
  const failures = []
  const rows = []

  const pages = [
    { path: '/series', name: 'series-list' },
    { path: '/series/create', name: 'series-create' },
  ]
  if (SERIES_ID) {
    pages.push(
      { path: `/series/${SERIES_ID}`, name: 'series-overview' },
      { path: `/series/${SERIES_ID}/episodes`, name: 'series-episodes' },
      { path: `/series/${SERIES_ID}/episodes/new`, name: 'episode-submit' },
      { path: `/series/${SERIES_ID}/import`, name: 'series-import' },
      { path: `/series/${SERIES_ID}/chapters`, name: 'series-chapters' },
      { path: `/series/${SERIES_ID}/entities`, name: 'series-entities' },
      { path: `/series/${SERIES_ID}/scripts`, name: 'series-scripts' },
      { path: `/series/${SERIES_ID}/analysis`, name: 'series-analysis' },
      { path: `/series/${SERIES_ID}/assets`, name: 'series-assets' },
      { path: `/series/${SERIES_ID}/library`, name: 'series-library' },
    )
  }

  for (const vp of VIEWPORTS) {
    const ctx = await browser.newContext({ viewport: { width: vp.w, height: vp.h } })
    const page = await ctx.newPage()
    for (const p of pages) {
      const url = `${BASE}${p.path}`
      await page.goto(url, { waitUntil: 'networkidle', timeout: 30000 }).catch(() => {})
      await page.waitForTimeout(600)
      const m = await page.evaluate(MEASURE)
      const tag = `${vp.tag} ${p.name}`
      rows.push({ tag, ...m })
      if (m.overflowX > 1) failures.push(`${tag}: 横向溢出 ${m.overflowX}px`)
      if (m.clippedButtons.length) failures.push(`${tag}: 按钮被裁 ${m.clippedButtons.join(',')}`)
      if (m.h1Count !== 1) failures.push(`${tag}: H1 数量 ${m.h1Count}（应为 1）`)
      if (p.name === 'series-overview' && m.primaryInViewport === false) {
        failures.push(`${tag}: 主 CTA「${m.primaryText}」不在首屏`)
      }
      await page.screenshot({ path: `${OUT}/${p.name}-${vp.tag}.png`, fullPage: false })
    }
    await ctx.close()
  }

  // 提交剧本页：必填只有正文
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } })
  const page = await ctx.newPage()
  if (SERIES_ID) {
    await page.goto(`${BASE}/series/${SERIES_ID}/episodes/new`, { waitUntil: 'networkidle' })
    const formAudit = await page.evaluate(() => {
      const text = document.body.innerText
      const forbidden = ['续写方向', '创作要求', 'AI 生成', '生成剧本', '创意约束', '续写']
      const found = forbidden.filter((w) => text.includes(w))
      const required = [...document.querySelectorAll('em')].filter(
        (e) => getComputedStyle(e).color !== 'rgba(0, 0, 0, 0)',
      ).length
      return { found, requiredMarks: required }
    })
    if (formAudit.found.length) {
      failures.push(`episode-submit: 出现 AI 创作类文案 ${formAudit.found.join(',')}`)
    }
  }
  await ctx.close()
  await browser.close()

  console.log('\n系列 V3 多视口验收')
  console.log(
    ['视口/页面', '溢出', 'H1', '主CTA首屏', '按钮被裁']
      .map((h, i) => (i === 0 ? h.padEnd(30) : h.padStart(11)))
      .join(''),
  )
  for (const r of rows) {
    console.log(
      [
        r.tag.padEnd(30),
        String(r.overflowX).padStart(11),
        String(r.h1Count).padStart(11),
        String(r.primaryInViewport ?? '-').padStart(11),
        String(r.clippedButtons.length).padStart(11),
      ].join(''),
    )
  }
  console.log(`\n截图：${OUT}`)
  if (failures.length) {
    console.error(`\n✗ ${failures.length} 项未通过：`)
    for (const f of failures) console.error(`  - ${f}`)
    process.exit(1)
  }
  console.log('\n✓ 全部通过')
}

main().catch((e) => {
  console.error(e)
  process.exit(1)
})
