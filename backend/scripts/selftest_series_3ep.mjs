#!/usr/bin/env node
/**
 * 系列三集自测：提交 3 集剧本 → 启动分析 → 轮询到三路终态，输出耗时与完成度。
 *
 * 用法：
 *   node scripts/selftest_series_3ep.mjs [baseUrl]
 *   baseUrl 默认 http://127.0.0.1:8000/api
 *
 * 说明：
 * - 只调用真实 HTTP 接口，不 mock LLM；耗时包含真实模型往返。
 * - 每集超时默认 20 分钟，超时记录为 timeout 并继续下一集。
 * - 输出为 JSON 摘要 + 逐集明细，便于写进验收报告。
 */
const BASE = (process.argv[2] ?? 'http://127.0.0.1:8000/api').replace(/\/$/, '')
const EPISODE_TIMEOUT_MS = 20 * 60 * 1000
const POLL_MS = 5000
// 可选：解析完成后再走一次「确认制作解析」，验证 coverage/gate 不再误拦
const CONFIRM_PARSE = process.env.SELFTEST_CONFIRM === '1'
// 可选：SELFTEST_NOVEL=1 时改跑「小说前置层」全流程（导入 → 切章 → 实体表 → 生成剧本 → 确认 → 批量分析 → 出图请求）
const NOVEL_MODE = process.env.SELFTEST_NOVEL === '1'

const SCRIPTS = [
  `第一集 雨夜
场景一：老城巷口。夜雨。林夜撑伞走过积水，看见墙根蜷着一个陌生人。
林夜：你还活着吗？
陌生人：别碰我……它们听得见声音。
场景二：钟楼下。林夜回头，陌生人已不见，只剩一枚生锈的铜哨。
林夜把铜哨收进内袋。
`,
  `第二集 铜哨
场景一：老城巷口。清晨。林夜换上黑色风衣，再次来到巷口。
林夜吹响铜哨，巷子深处的感染者同时抬头。
林夜：原来它们真的听得见。
场景二：钟楼顶层。守夜人老周出现，自称认得这枚铜哨。
老周：这哨子是你父亲留下的，他当年也是守夜人。
`,
  `第三集 钟楼
场景一：钟楼底层。林夜随老周进入钟楼，墙上钉满巡查记录。
老周：守夜人只剩三个，我是最年轻的。
场景二：钟楼顶层。老周展开一张手绘地图，标出城中七处感染者聚集点。
老周：你父亲画过这张图，他最后一次巡查没回来。
林夜：那我就走一遍他没走完的路。
`,
]

const TERMINAL = {
  project_parse: new Set(['review', 'confirmed', 'failed']),
  narrative: new Set(['analysis_review', 'confirmed', 'failed', 'stale']),
  knowledge: new Set([
    'knowledge_review',
    'knowledge_provisional',
    'knowledge_confirmed',
    'knowledge_failed',
    'knowledge_stale',
  ]),
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

async function api(path, options = {}) {
  const res = await fetch(`${BASE}${path}`, {
    headers: { 'content-type': 'application/json' },
    ...options,
  })
  const text = await res.text()
  let body = null
  try {
    body = text ? JSON.parse(text) : null
  } catch {
    body = { raw: text }
  }
  if (!res.ok) {
    throw new Error(`${options.method ?? 'GET'} ${path} -> ${res.status} ${text.slice(0, 300)}`)
  }
  return body
}

function fmt(ms) {
  if (ms == null) return '-'
  const sec = Math.round(ms / 1000)
  return sec >= 60 ? `${Math.floor(sec / 60)}m${String(sec % 60).padStart(2, '0')}s` : `${sec}s`
}

async function waitForEpisode(episodeId, label) {
  const startedAt = Date.now()
  const stageDoneAt = {}
  let last = null
  while (Date.now() - startedAt < EPISODE_TIMEOUT_MS) {
    const view = await api(`/episodes/${episodeId}/analysis`)
    last = view
    const r = view.readiness ?? {}
    for (const stage of ['project_parse', 'narrative', 'knowledge']) {
      const status = r[stage]?.status
      if (!stageDoneAt[stage] && TERMINAL[stage].has(status)) {
        stageDoneAt[stage] = Date.now() - startedAt
        console.log(`  [${label}] ${stage} 终态=${status} 用时 ${fmt(stageDoneAt[stage])}`)
      }
    }
    const allDone = ['project_parse', 'narrative', 'knowledge'].every(
      (stage) => TERMINAL[stage].has(r[stage]?.status),
    )
    if (allDone) break
    await sleep(POLL_MS)
  }
  const elapsed = Date.now() - startedAt
  const timedOut = Object.keys(stageDoneAt).length < 3
  return { view: last, elapsed, stageDoneAt, timedOut }
}


const JOB_TERMINAL = new Set(['succeeded', 'failed', 'cancelled'])

async function waitForSeriesJob(seriesId, jobId, timeoutMs = 30 * 60 * 1000) {
  const startedAt = Date.now()
  let last = null
  while (Date.now() - startedAt < timeoutMs) {
    last = await api(`/series/${seriesId}/jobs/${jobId}`)
    if (JOB_TERMINAL.has(last.status)) return last
    await sleep(POLL_MS)
  }
  return last
}

async function novelFlow() {
  const startedAt = new Date()
  console.log(`小说前置层自测开始：${startedAt.toLocaleString('zh-CN')}  base=${BASE}`)
  const series = await api('/series', {
    method: 'POST',
    body: JSON.stringify({ name: `小说前置层自测·${startedAt.toISOString().slice(5, 16).replace('T', ' ')}` }),
  })
  console.log(`系列已创建：${series.id} ${series.name}`)
  const novel = `第一章 雨夜山门
林动站在山门下，雨声很密。苏婉提灯走来。
林动：你就是来接我的人？
苏婉：是我。跟我进山门吧。
第二章 客栈交锋
林动与苏婉住进客栈，遇见腰挂铜哨的李明。
李明：这枚铜哨，我认得。
林动：你从哪里见过它？
第三章 离别
清晨，李明把地图交给林动，苏婉送到山下。
苏婉：后面的路，你要自己走。
林动：等我回来。`
  const chapters = novel.split(/\n(?=第[一二三]章)/).map((text) => ({
    title: (text.split('\n')[0] || '').trim(),
    text: text.trim(),
  }))
  const imported = await api(`/series/${series.id}/chapters/import`, {
    method: 'POST',
    body: JSON.stringify({ chapters, filename: 'novel-selftest.txt', encoding: 'utf-8', split_rule: 'auto', raw_text: novel }),
  })
  console.log(`已导入 ${imported.episodes.length} 章，batch=${imported.batch_id}`)
  const episodeIds = imported.episodes.map((e) => e.id)
  const extractSubmit = await api(`/series/${series.id}/entities/extract`, {
    method: 'POST',
    body: JSON.stringify({ episode_ids: episodeIds }),
  })
  const extractJob = await waitForSeriesJob(series.id, extractSubmit.job_id)
  console.log(`实体提取任务：${extractJob.status} 成功=${extractJob.progress.succeeded} 失败=${extractJob.progress.failed}`)
  const entities = await api(`/series/${series.id}/entities`)
  const confirmed = await api(`/series/${series.id}/entities/confirm`, { method: 'POST', body: JSON.stringify({}) })
  console.log(`实体表：${entities.total} 个，确认 ${confirmed.confirmed} 个，全书梗概=${Boolean(confirmed.book_summary)}`)
  const genSubmit = await api(`/series/${series.id}/scripts/generate`, {
    method: 'POST',
    body: JSON.stringify({ episode_ids: episodeIds }),
  })
  const genJob = await waitForSeriesJob(series.id, genSubmit.job_id)
  console.log(`剧本生成任务：${genJob.status} 成功=${genJob.progress.succeeded} 失败=${genJob.progress.failed}`)
  const passIds = genJob.items.filter((i) => i.status === 'succeeded').map((i) => i.episode_id)
  const scriptConfirm = await api(`/series/${series.id}/scripts/confirm`, {
    method: 'POST',
    body: JSON.stringify({ episode_ids: passIds }),
  })
  console.log(`剧本确认：updated=${scriptConfirm.updated.length} skipped=${scriptConfirm.skipped.length}`)
  const analysisSubmit = await api(`/series/${series.id}/analysis/batch`, {
    method: 'POST',
    body: JSON.stringify({ episode_ids: passIds }),
  })
  const analysisJob = await waitForSeriesJob(series.id, analysisSubmit.job_id)
  console.log(`批量分析任务：${analysisJob.status} 成功=${analysisJob.progress.succeeded} 跳过=${analysisJob.progress.skipped}`)
  let render = null
  try {
    const entityIds = entities.items.filter((e) => e.entity_status === 'confirmed').map((e) => e.id)
    render = await api(`/series/${series.id}/assets/render`, {
      method: 'POST',
      body: JSON.stringify({ series_asset_ids: entityIds }),
    })
    console.log(`按实体出图已入队：job=${render.job_id} items=${render.item_count}（若 ComfyUI 不可用需恢复后执行）`)
  } catch (err) {
    render = { error: String(err?.message ?? err), note: '待恢复 ComfyUI 后执行' }
    console.log(`按实体出图未执行：${render.note}`)
  }
  const summary = {
    mode: 'novel',
    series_id: series.id,
    series_name: series.name,
    started_at: startedAt.toISOString(),
    finished_at: new Date().toISOString(),
    total_ms: Date.now() - startedAt.getTime(),
    imported_episodes: episodeIds.length,
    extract_job: { status: extractJob.status, progress: extractJob.progress },
    entities_total: entities.total,
    entities_confirmed: confirmed.confirmed,
    book_summary_generated: Boolean(confirmed.book_summary),
    generate_job: { status: genJob.status, progress: genJob.progress },
    scripts_confirmed: scriptConfirm.updated.length,
    analysis_job: { status: analysisJob.status, progress: analysisJob.progress },
    render,
  }
  console.log('\n===== 小说前置层汇总（JSON）=====')
  console.log(JSON.stringify(summary, null, 2))
}

async function main() {
  if (NOVEL_MODE) {
    await novelFlow()
    return
  }
  const startedAt = new Date()
  console.log(`系列三集自测开始：${startedAt.toLocaleString('zh-CN')}  base=${BASE}`)
  const series = await api('/series', {
    method: 'POST',
    body: JSON.stringify({ name: `自测三集·${startedAt.toISOString().slice(5, 16).replace('T', ' ')}` }),
  })
  console.log(`系列已创建：${series.id} ${series.name}`)

  const episodes = []
  for (let i = 0; i < SCRIPTS.length; i += 1) {
    const number = i + 1
    const ep = await api(`/series/${series.id}/episodes`, {
      method: 'POST',
      body: JSON.stringify({ episode_number: number, title: `自测第${number}集` }),
    })
    const submitStart = Date.now()
    const submitted = await api(`/series/${series.id}/episodes/${ep.id}/script-versions`, {
      method: 'POST',
      body: JSON.stringify({
        content: SCRIPTS[i],
        title: `自测第${number}集`,
        client_request_id: `selftest-${series.id}-${number}-${Date.now()}`,
      }),
    })
    const submitMs = Date.now() - submitStart
    console.log(`\n第 ${number} 集：剧本已保存（${SCRIPTS[i].length} 字，${fmt(submitMs)}），hash=${submitted.content_hash?.slice(0, 12)}`)

    const analysisStart = Date.now()
    const started = await api(`/episodes/${ep.id}/analysis`, {
      method: 'POST',
      body: JSON.stringify({}),
    })
    console.log(`  analysis task=${started.task_id} jobs=${JSON.stringify(started.jobs)}`)

    const { view, elapsed, stageDoneAt, timedOut } = await waitForEpisode(ep.id, `第${number}集`)
    const proposals = await api(`/episodes/${ep.id}/asset-proposals`)
    const actions = proposals.proposals.reduce((acc, p) => {
      acc[p.proposed_action] = (acc[p.proposed_action] ?? 0) + 1
      return acc
    }, {})
    const r = view?.readiness ?? {}
    const epView = view?.episode ?? {}
    let parseConfirm = null
    if (CONFIRM_PARSE && r.project_parse?.status === 'review'
        && epView.project_id && epView.project_parse_version_id) {
      const confirmStart = Date.now()
      try {
        const out = await api(
          `/projects/${epView.project_id}/parse-versions/${epView.project_parse_version_id}/confirm`,
          { method: 'POST', body: JSON.stringify({ current_parse_version_id: null }) },
        )
        parseConfirm = {
          ok: true,
          ms: Date.now() - confirmStart,
          status: out.status,
          gate: out.gate ?? null,
        }
        console.log(`  [第${number}集] 确认制作解析成功 ${fmt(parseConfirm.ms)} status=${out.status}`)
      } catch (err) {
        parseConfirm = { ok: false, ms: Date.now() - confirmStart, error: String(err?.message ?? err) }
        console.log(`  [第${number}集] 确认制作解析失败：${parseConfirm.error}`)
      }
    }
    episodes.push({
      episode_number: number,
      episode_id: ep.id,
      project_id: epView.project_id ?? null,
      project_parse_version_id: epView.project_parse_version_id ?? null,
      parse_confirm: parseConfirm,
      content_chars: SCRIPTS[i].length,
      submit_ms: submitMs,
      analysis_ms: elapsed,
      stage_ms: stageDoneAt,
      timed_out: timedOut,
      statuses: {
        project_parse: r.project_parse?.status,
        narrative: r.narrative?.status,
        knowledge: r.knowledge?.status,
        continuity: view?.episode?.continuity_status,
      },
      readiness: {
        parse_ready: r.project_parse?.ready,
        narrative_ready: r.narrative?.ready,
        knowledge_ready: r.knowledge?.ready,
        knowledge_provisional: r.knowledge?.is_provisional,
      },
      knowledge_proposals: view?.knowledge_proposals?.length ?? 0,
      asset_proposals: proposals.proposals.length,
      asset_actions: actions,
      asset_matching_status: proposals.matching?.status,
    })
    console.log(
      `  完成：总耗时 ${fmt(elapsed)}${timedOut ? '（超时）' : ''} · 剧情=${r.narrative?.status} · 资料=${r.knowledge?.status} · 制作解析=${r.project_parse?.status} · 资产提案=${proposals.proposals.length}`,
    )
    void analysisStart
  }

  const best = episodes.filter((e) => !e.timed_out)
  const summary = {
    series_id: series.id,
    series_name: series.name,
    started_at: startedAt.toISOString(),
    finished_at: new Date().toISOString(),
    total_ms: Date.now() - startedAt.getTime(),
    episodes,
    average_analysis_ms: best.length
      ? Math.round(best.reduce((sum, e) => sum + e.analysis_ms, 0) / best.length)
      : null,
    all_completed: episodes.every((e) => !e.timed_out),
  }
  console.log('\n===== 汇总（JSON）=====')
  console.log(JSON.stringify(summary, null, 2))
}

main().catch((err) => {
  console.error('自测失败：', err?.message ?? err)
  process.exit(1)
})
