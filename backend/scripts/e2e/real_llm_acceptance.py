"""真实 LLM 端到端验收（人工按需执行，会消耗真实 token）。

严格限制：
- 只在临时 SQLite 库上运行，不读写真实业务库；
- 新建独立验收系列，不动任何已有系列与项目；
- LLM 调用预算 50 次（本脚本实际约 5–8 次，含重试）。

运行（必须在 backend 目录下，才能加载 data/runtime_settings.json 里的真实 LLM 配置）：
    .venv\\Scripts\\python.exe scripts\\e2e\\real_llm_acceptance.py

结果写入 docs/series/eval/real-llm-e2e.md。
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path

TEMP_ROOT = Path(tempfile.mkdtemp(prefix="dlab-accept-"))
os.environ["DLAB_DATABASE_URL"] = f"sqlite:///{(TEMP_ROOT / 'accept.db').as_posix()}"
os.environ["DLAB_DATA_DIR"] = str(TEMP_ROOT / "data")
os.environ["DLAB_MEDIA_DIR"] = str(TEMP_ROOT / "media")
os.environ["DLAB_RENDER_MOCK"] = "true"
os.environ["DLAB_WORKER_EMBEDDED"] = "false"
os.environ.setdefault("DLAB_REVIEW_POLICY_NEW_PROJECT_DEFAULT", "false")

from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import SessionLocal  # noqa: E402
from app.integrations.llm import LLMClient  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Job, Series, SeriesEpisode, SeriesScriptVersion  # noqa: E402
from app.worker.series_executor import execute_series_agent_job  # noqa: E402

CALLS: list[dict] = []

_original_chat_json = LLMClient.chat_json


def _counted_chat_json(self, system_prompt, user_prompt, **kwargs):
    started = time.perf_counter()
    try:
        result = _original_chat_json(self, system_prompt, user_prompt, **kwargs)
        CALLS.append(
            {
                "duration": round(time.perf_counter() - started, 1),
                "ok": True,
                "system_head": (system_prompt or "")[:24],
                "chars": len(json.dumps(result, ensure_ascii=False)),
            }
        )
        return result
    except Exception as exc:  # noqa: BLE001
        CALLS.append(
            {
                "duration": round(time.perf_counter() - started, 1),
                "ok": False,
                "system_head": (system_prompt or "")[:24],
                "error": f"{type(exc).__name__}: {exc}"[:300],
            }
        )
        raise


LLMClient.chat_json = _counted_chat_json

PREMISE = (
    "落魄调香师林夏靠气味破案。姐姐三年前失踪，只留下一只没有标签的香水瓶。"
    "林夏在雾港开了一家小店，靠替人修复旧气味维持生计。某天她在一个陌生男人身上"
    "闻到了姐姐最后那瓶香水的味道，决定顺着气味追查下去。"
)

RESULT: dict = {"series_id": None, "steps": [], "calls": CALLS, "errors": []}


def record(step: str, ok: bool, detail: str = "", seconds: float | None = None) -> None:
    RESULT["steps"].append(
        {
            "step": step,
            "ok": ok,
            "detail": detail,
            "seconds": round(seconds, 1) if seconds is not None else None,
        }
    )
    print(f"[{'OK' if ok else 'FAIL'}] {step} {detail}")


def _run_job(series_id: str) -> dict:
    db = SessionLocal()
    try:
        jobs = (
            db.query(Job)
            .filter(Job.job_type == "series_agent")
            .order_by(Job.created_at.desc())
            .all()
        )
        job = next(
            (j for j in jobs if (j.params or {}).get("series_id") == series_id), None
        )
        if job is None:
            raise RuntimeError("找不到 series_agent 任务")
        return execute_series_agent_job(job.id)
    finally:
        db.close()


def _confirm(client: TestClient, series_id: str, episode_id: str, script_id: str) -> dict:
    series = client.get(f"/api/series/{series_id}").json()
    payload = {
        "expected_series_state_version": series["state_version"],
        "allow_empty_facts": True,
        "risk_override": {"reason": "验收场景：了解风险仍继续"},
    }
    response = client.post(
        f"/api/episodes/{episode_id}/scripts/{script_id}/confirm", json=payload
    )
    if response.status_code == 409 and response.json().get("detail", {}).get("code") == "IMPACT_REVIEW_REQUIRED":
        payload["acknowledge_impact"] = True
        response = client.post(
            f"/api/episodes/{episode_id}/scripts/{script_id}/confirm", json=payload
        )
    return {"status": response.status_code, "body": response.json()}


def main() -> int:
    started_at = datetime.now()
    with TestClient(app) as client:
        r = client.post(
            "/api/series",
            json={"name": f"验收系列-重构-{started_at.strftime('%H%M%S')}", "idea": PREMISE},
        )
        if r.status_code != 201:
            RESULT["errors"].append(f"创建系列失败：{r.status_code} {r.text[:300]}")
            return 1
        series_id = r.json()["id"]
        RESULT["series_id"] = series_id
        record("创建验收系列", True, series_id)

        t0 = time.perf_counter()
        turn = client.post(
            f"/api/series/{series_id}/incubation/turns",
            json={"message": PREMISE + "\n请整理成可以开始创作的设定。"},
        )
        record("孵化轮次", turn.status_code == 200, f"HTTP {turn.status_code}", time.perf_counter() - t0)
        if turn.status_code != 200:
            RESULT["errors"].append(turn.text[:500])
            return 1
        turn_body = turn.json()

        ready = turn_body.get("ready")
        if not ready:
            directions = turn_body.get("directions") or []
            if directions:
                ad = client.post(
                    f"/api/series/{series_id}/incubation/directions/{directions[0]['id']}/adopt"
                )
                record("采纳方向卡补齐门槛", ad.status_code == 200, f"HTTP {ad.status_code}")
                ready = ad.status_code == 200 and ad.json().get("ready")
        if not ready:
            # 不额外调用模型：用返回的 patch + 最小补齐字段直接保存草稿
            draft = turn_body.get("bible_draft") or {}
            draft.setdefault("logline", {})["value"] = PREMISE[:80]
            draft["logline"].update({"origin": "user", "locked": True})
            draft.setdefault("core_conflict", {})["value"] = "真相与亲情的冲突"
            draft["core_conflict"].update({"origin": "user", "locked": True})
            if not draft.get("characters"):
                draft["characters"] = [
                    {
                        "key": "c_01",
                        "name": "林夏",
                        "identity": "落魄调香师",
                        "role": "protagonist",
                        "origin": "user",
                        "locked": True,
                    }
                ]
            save = client.put(f"/api/series/{series_id}/bible/draft", json={"content": draft})
            record("保存设定草稿", save.status_code == 200, f"HTTP {save.status_code}")
            ready = save.status_code == 200 and save.json().get("ready")

        confirm_bible = client.post(f"/api/series/{series_id}/bible/confirm", json={})
        record(
            "确认设定",
            confirm_bible.status_code == 200,
            f"HTTP {confirm_bible.status_code}",
        )
        if confirm_bible.status_code != 200:
            RESULT["errors"].append(confirm_bible.text[:500])
            return 1

        t0 = time.perf_counter()
        first = client.post(
            f"/api/series/{series_id}/episodes/first",
            json={"mode": "ai", "idea": "开篇：林夏在雨夜闻到姐姐的香水味。"},
        )
        record("创作第 1 集（受理）", first.status_code == 202, f"HTTP {first.status_code}", time.perf_counter() - t0)
        if first.status_code != 202:
            RESULT["errors"].append(first.text[:500])
            return 1
        first_body = first.json()
        episode1_id = first_body["episode_id"]

        t0 = time.perf_counter()
        job_result = _run_job(series_id)
        record("执行第 1 集生成任务", bool(job_result.get("ok")), json.dumps(job_result)[:200], time.perf_counter() - t0)
        scripts = client.get(f"/api/episodes/{episode1_id}/scripts").json()
        if not scripts:
            RESULT["errors"].append("第 1 集没有生成剧本版本")
            return 1
        script1 = scripts[0]
        validation = script1.get("validation_result") or {}
        events = validation.get("events") or []
        theme_drift = "儿童成长" in (script1.get("content") or "")
        record(
            "第 1 集剧本产出",
            bool(script1.get("content")),
            f"正文 {len(script1.get('content') or '')} 字，事件 {len(events)} 条，题材偏移={theme_drift}",
        )

        confirm1 = _confirm(client, series_id, episode1_id, script1["id"])
        record("确认第 1 集", confirm1["status"] == 200, f"HTTP {confirm1['status']}")

        t0 = time.perf_counter()
        summary1 = client.get(f"/api/episodes/{episode1_id}/director-summary")
        summary1_body = summary1.json() if summary1.status_code == 200 else {}
        record(
            "导演总结（第 1 集）",
            summary1.status_code == 200 and summary1_body.get("status") == "ready",
            f"方向 {len(summary1_body.get('directions') or [])} 个",
            time.perf_counter() - t0,
        )

        direction_id = None
        directions = summary1_body.get("directions") or []
        if directions:
            direction_id = directions[0].get("id")
        next_payload = {"idea": "顺着码头方向推进，结尾留钩子。"}
        if direction_id:
            next_payload["direction_id"] = direction_id
        t0 = time.perf_counter()
        second = client.post(f"/api/series/{series_id}/episodes/next", json=next_payload)
        record("续写第 2 集（受理）", second.status_code == 202, f"HTTP {second.status_code}", time.perf_counter() - t0)
        if second.status_code != 202:
            RESULT["errors"].append(second.text[:500])
            return 1
        episode2_id = second.json()["episode_id"]
        job2 = _run_job(series_id)
        record("执行第 2 集生成任务", bool(job2.get("ok")), json.dumps(job2)[:200])
        scripts2 = client.get(f"/api/episodes/{episode2_id}/scripts").json()
        if not scripts2:
            RESULT["errors"].append("第 2 集没有生成剧本版本")
            return 1
        script2 = scripts2[0]
        events2 = (script2.get("validation_result") or {}).get("events") or []
        record(
            "第 2 集剧本产出",
            bool(script2.get("content")),
            f"正文 {len(script2.get('content') or '')} 字，事件 {len(events2)} 条",
        )
        confirm2 = _confirm(client, series_id, episode2_id, script2["id"])
        record("确认第 2 集", confirm2["status"] == 200, f"HTTP {confirm2['status']}")

        # 结果核对：快照顺序、项目正文、下一集动作
        db = SessionLocal()
        try:
            series = db.get(Series, series_id)
            ep1 = db.get(SeriesEpisode, episode1_id)
            ep2 = db.get(SeriesEpisode, episode2_id)
            snapshots = client.get(f"/api/series/{series_id}/continuity/snapshots").json()
            result = {
                "state_version": series.state_version if series else None,
                "ep1_status": ep1.script_status if ep1 else None,
                "ep2_status": ep2.script_status if ep2 else None,
                "ep1_project": bool(ep1.project_id) if ep1 else None,
                "ep2_project": bool(ep2.project_id) if ep2 else None,
                "snapshot_versions": [s["version"] for s in snapshots],
                "snapshot_episodes": [s["based_on_episode_id"] for s in snapshots],
                "script_versions": db.query(SeriesScriptVersion)
                .filter(SeriesScriptVersion.episode_id.in_([episode1_id, episode2_id]))
                .count(),
            }
        finally:
            db.close()
        action = client.get(f"/api/series/{series_id}/next-action").json()
        result["next_action"] = action.get("action")
        result["next_label"] = action.get("label")
        RESULT["verification"] = result
        project_text = ""
        if db_ep1 := client.get(f"/api/episodes/{episode1_id}").json():
            project_id = db_ep1.get("project_id")
            if project_id:
                project_text = client.get(
                    f"/api/projects/{project_id}/script-versions/current"
                ).json().get("text") or ""
        result["project_script_chars"] = len(project_text)
        record(
            "结果核对",
            action.get("action") == "continue_next"
            and result.get("ep1_project")
            and result.get("ep2_project")
            and result["project_script_chars"] > 0,
            json.dumps(result, ensure_ascii=False)[:500],
        )

    RESULT["calls_total"] = len(CALLS)
    RESULT["duration_seconds"] = round((datetime.now() - started_at).total_seconds(), 1)
    _write_report(started_at)
    print(f"\n验收完成：LLM 调用 {len(CALLS)} 次，耗时 {RESULT['duration_seconds']} 秒")
    return 0 if all(s["ok"] for s in RESULT["steps"]) else 1


def _write_report(started_at: datetime) -> None:
    out = Path(__file__).resolve().parents[3] / "docs" / "series" / "eval" / "real-llm-e2e.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# 真实 LLM 端到端验收（系列重构）",
        "",
        f"- 执行时间：{started_at.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 验收系列：{RESULT.get('series_id')}",
        f"- 隔离方式：临时 SQLite 库（不触碰真实业务库）",
        f"- LLM 调用次数：{RESULT.get('calls_total')}（预算 50）",
        f"- 总耗时：{RESULT.get('duration_seconds')} 秒",
        "",
        "## 步骤",
        "",
        "| 步骤 | 结果 | 说明 | 耗时(s) |",
        "| --- | --- | --- | --- |",
    ]
    for step in RESULT["steps"]:
        lines.append(
            f"| {step['step']} | {'通过' if step['ok'] else '失败'} | "
            f"{str(step['detail']).replace('|', '/')} | {step['seconds'] or '-'} |"
        )
    lines += ["", "## LLM 调用", "", "| # | 耗时(s) | 结果 | 提示词前缀 | 备注 |", "| --- | --- | --- | --- | --- |"]
    for index, call in enumerate(CALLS, start=1):
        lines.append(
            f"| {index} | {call['duration']} | {'成功' if call['ok'] else '失败'} | "
            f"{call.get('system_head')}… | {call.get('error') or str(call.get('chars')) + ' chars'} |"
        )
    if RESULT.get("verification"):
        lines += ["", "## 结果核对", "", "```json", json.dumps(RESULT["verification"], ensure_ascii=False, indent=2), "```"]
    if RESULT["errors"]:
        lines += ["", "## 失败明细", "", "```text", "\n".join(RESULT["errors"]), "```"]
    lines += [
        "",
        "## 未覆盖",
        "",
        "- 图片 / 视频生成：ComfyUI 当前已移除，按要求不恢复，相关步骤标记为「待恢复 ComfyUI 后执行」。",
    ]
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"报告已写入 {out}")


if __name__ == "__main__":
    raise SystemExit(main())
