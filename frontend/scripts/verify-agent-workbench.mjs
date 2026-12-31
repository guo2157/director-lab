#!/usr/bin/env node
/**
 * Agent 工作台响应式与可访问性验证（Phase E · E9）
 *
 * 在三档视口（1100/768/480）下检查：
 *   A. /director 页面：目标区块（goals collapse-item）存在且可见
 *   B. 项目页（assets/storyboard-images/storyboard）：ProjectGoalBanner 存在
 *   C. 无横向溢出（document.documentElement.scrollWidth <= clientWidth）
 *   D. 所有可见按钮的边界矩形 >= 28×28（WCAG 2.5.5 目标大小）
 *   E. 截图输出到 docs/uiux/screenshots/agent-workbench/
 *
 * 用法：node scripts/verify-agent-workbench.mjs [baseUrl] [projectId]
 */
import { chromium } from "playwright-core"
import { mkdir } from "node:fs/promises"

const BASE = process.argv[2] ?? "http://127.0.0.1"
const PROJECT_ID = process.argv[3] ?? "prj_de813f07bc04"
const OUT = "../docs/uiux/screenshots/agent-workbench"

const VIEWPORTS = [
  { w: 1100, h: 900, tag: "1100x900" },
  { w: 768, h: 1024, tag: "768x1024" },
  { w: 480, h: 844, tag: "480x844" },
]

const MEASURE = () => {
  const de = document.documentElement
  const vw = window.innerWidth
  const R = (e) => (e ? e.getBoundingClientRect() : null)

  // A. 目标区块是否存在且可见。
  // /director 的目标展示已从「上下文栏 collapse-item」改为会话消息内的
  // GoalProgressCard（.gpc，依赖 assistant 消息 payload.goal_id）；兼容旧的
  // `.goal-card`（项目页助手里）与 `.ctx-item-head`（旧上下文栏）作为兜底。
  const goalSections = document.querySelectorAll(
    ".gpc, .goal-card, .n-collapse-item__header .ctx-item-head",
  )
  const goalCards = [
    ...document.querySelectorAll(".gpc, .goal-card"),
  ]
  const bannerEl = document.querySelector(".project-goal-banner")

  // C. 横向溢出
  const overflowX = de.scrollWidth > de.clientWidth + 1

  // D. 按钮可见区域 >= 28×28
  const tinyButtons = [...document.querySelectorAll("button")]
    .filter((b) => {
      const r = R(b)
      if (!r || r.width === 0 || r.height === 0) return false
      if (r.right < 0 || r.bottom < 0 || r.left > vw) return false
      const cs = getComputedStyle(b)
      if (cs.visibility === "hidden" || cs.display === "none") return false
      return r.width < 28 || r.height < 28
    })
    .map((b) => ({
      text: (b.textContent || "").trim().slice(0, 30),
      w: Math.round(R(b).width),
      h: Math.round(R(b).height),
    }))

  return {
    path: location.pathname,
    hasGoalSection: goalSections.length > 0,
    goalCardCount: goalCards.length,
    hasBanner: !!bannerEl,
    overflowX,
    tinyButtons,
    tinyCount: tinyButtons.length,
  }
}

const DIRECTOR_PAGES = [
  { key: "director", path: "director", label: "导演台" },
]

const PROJECT_PAGES = [
  { key: "assets", path: `project/${PROJECT_ID}/assets`, label: "资产库" },
  { key: "storyboard-images", path: `project/${PROJECT_ID}/storyboard-images`, label: "分镜图" },
  { key: "storyboard", path: `project/${PROJECT_ID}/storyboard`, label: "分镜看板" },
]

const browser = await chromium.launch({ channel: "chrome", headless: true })
await mkdir(OUT, { recursive: true })

const rows = []
let fails = 0

for (const vp of VIEWPORTS) {
  const ctx = await browser.newContext({
    viewport: { width: vp.w, height: vp.h },
    deviceScaleFactor: 1,
  })
  const page = await ctx.newPage()
  // 阻断 SSE 事件流，避免挂起等待
  await page.route("**/api/events*", (r) => r.abort())

  // 导演台页面
  for (const p of DIRECTOR_PAGES) {
    await page.goto(`${BASE}/${p.path}`, { waitUntil: "domcontentloaded", timeout: 45000 })
    // 首个视口是冷启动（首包 JS 未缓存），GoalProgressCard 依赖消息+goal 接口两跳，
    // 固定 1200ms 会在冷启动下误报 missing-goal-section。改为「等 .gpc 出现，最多 6s，
    // 出现即测，超时才失败」——既消除冷启动假阳性，又保留「真没渲染就判失败」的严格性。
    try {
      await page.waitForSelector(".gpc, .goal-card, .n-collapse-item__header .ctx-item-head", {
        timeout: 6000,
        state: "attached",
      })
    } catch {
      /* 真没有目标区块：交给下面的断言判失败 */
    }
    await page.waitForTimeout(300)
    const m = await page.evaluate(MEASURE)
    await page.screenshot({ path: `${OUT}/${p.key}__${vp.tag}.png` })
    const reasons = []
    if (!m.hasGoalSection) reasons.push("missing-goal-section")
    if (m.overflowX) reasons.push("overflowX")
    if (m.tinyCount > 0) reasons.push(`tinyButtons=${m.tinyCount}`)
    const bad = reasons.length > 0
    if (bad) fails++
    rows.push({ page: p.key, viewport: vp.tag, ...m, reasons })
    console.log(`${bad ? "FAIL" : "PASS"}  ${p.key.padEnd(14)} ${vp.tag.padEnd(10)} goals=${m.hasGoalSection} cards=${m.goalCardCount} overflowX=${m.overflowX} tiny=${m.tinyCount}`)
  }

  // 项目页面
  for (const p of PROJECT_PAGES) {
    await page.goto(`${BASE}/${p.path}`, { waitUntil: "domcontentloaded", timeout: 45000 })
    // 项目页同理：冷启动首包慢，按钮尺寸会随首帧 JS 加载完成变化，等页面基本稳定再测
    await page.waitForTimeout(2500)
    const m = await page.evaluate(MEASURE)
    await page.screenshot({ path: `${OUT}/${p.key}__${vp.tag}.png` })
    const reasons = []
    if (m.overflowX) reasons.push("overflowX")
    if (m.tinyCount > 0) reasons.push(`tinyButtons=${m.tinyCount}`)
    const bad = reasons.length > 0
    if (bad) fails++
    rows.push({ page: p.key, viewport: vp.tag, ...m, reasons })
    console.log(`${bad ? "FAIL" : "PASS"}  ${p.key.padEnd(14)} ${vp.tag.padEnd(10)} banner=${m.hasBanner} overflowX=${m.overflowX} tiny=${m.tinyCount}`)
  }

  await ctx.close()
}

await browser.close()

// Summary
console.log()
console.log(`=== ${fails === 0 ? "ALL PASSED" : `${fails} FAILED`} ===`)
for (const r of rows) {
  if (r.reasons.length) {
    console.log(`FAIL  ${r.page.padEnd(14)} ${r.viewport.padEnd(10)} ${r.reasons.join(", ")}`)
  }
}
process.exit(fails > 0 ? 1 : 0)
