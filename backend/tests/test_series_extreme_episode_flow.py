"""极端集长场景：第一集正常、第二集远超模型输入预算的连续剧流程。

覆盖用户实际会遇到的两种极端：
1. 单集正文整段超预算 → 预检必须给出拆分方案，直接分析必须被明确拒绝
   （`llm_input_too_long`），且不留下半成品任务；
2. 拆分后每一集都能被单独分析 → 第一段分析成功、后续段可继续，连续性按
   「前序未确认」如实标 provisional。

判定口径与线上一致：token 估算 vs `input_budget`，不是字数。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.main import app
from app.models import Base, Job, SeriesEpisode, SeriesScriptSplit, SeriesScriptVersion, Task
from app.worker.series_analysis_executor import execute_knowledge_job, execute_narrative_job


class _SmallWindowSettings:
    """窗口压到 16k：预算 9600 token ≈ 8000 个中文字，超长集必然触发拆分。"""

    llm_context_window_tokens = 16000
    llm_input_budget_ratio = 0.6
    llm_cjk_token_factor = 1.2
    llm_other_token_factor = 0.3


class _RoomSettings:
    llm_context_window_tokens = 1_000_000
    llm_input_budget_ratio = 0.6
    llm_cjk_token_factor = 1.2
    llm_other_token_factor = 0.3


EP1_SCRIPT = """第一集 雨夜
场景一：老城巷口。夜雨。林夜撑伞走过积水，看见墙根蜷着一个陌生人。
林夜：你还活着吗？
陌生人：别碰我……它们听得见声音。
场景二：钟楼下。林夜回头，陌生人已不见，只剩一枚生锈的铜哨。
林夜把铜哨收进内袋。
"""


def _huge_script(scenes: int = 20, chars_per_scene: int = 400) -> str:
    """超长单集：有明确场次边界，可被安全切开。"""
    blocks = []
    for i in range(1, scenes + 1):
        body = f"林夜走进第 {i} 个场景，环顾四周。他说：" + "话" * chars_per_scene
        blocks.append(f"场景{i} 内景 走廊 夜\n{body}")
    return "\n\n".join(blocks)


class FakeLLM:
    """确定性替身：剧情分析 / 知识提取分别返回结构化 JSON。"""

    def __init__(self, *args, **kwargs):
        self.model = "mock-llm"

    def chat_json(self, system_prompt: str, user_prompt: str) -> dict:
        if "剧本分析助手" in system_prompt:
            return {
                "synopsis": "本集梗概",
                "scenes": [{"name": "走廊", "summary": "林夜走过走廊"}],
                "characters": [{"name": "林夜", "role_in_episode": "主角",
                                "appearance": "", "costume": ""}],
                "props": [],
                "events": [
                    {
                        "event_key": "ev_001",
                        "event_type": "action",
                        "title": "林夜走进场景",
                        "description": "林夜进入走廊",
                        "importance": 3,
                        "source_text": "林夜走进第 1 个场景",
                        "involved_asset_names": ["林夜"],
                    }
                ],
                "plot_thread_updates": [],
                "character_states": [],
                "prop_states": [],
                "scene_states": [],
                "ambiguities": [],
                "self_check": {"no_rewrite": True, "all_events_have_evidence": True},
            }
        return {
            "summary": "本集补充世界观",
            "worldbuilding_proposals": [],
            "character_proposals": [
                {
                    "canonical_name": "林夜",
                    "aliases": [],
                    "identity": "主角",
                    "role_candidate": "protagonist",
                    "appearance_baseline": "",
                    "certainty": "explicit",
                    "confidence_level": "high",
                    "evidence_refs": [{"quote": "林夜走进"}],
                    "is_new": True,
                }
            ],
        }


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'extreme.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)

    import app.worker.series_analysis_executor as exec_mod

    monkeypatch.setattr(exec_mod, "SessionLocal", factory)

    import app.services.series.episode_analysis_service as analysis_mod
    import app.services.series.knowledge_extraction_service as knowledge_mod

    monkeypatch.setattr(analysis_mod, "LLMClient", FakeLLM)
    monkeypatch.setattr(knowledge_mod, "LLMClient", FakeLLM)

    # 本文件只验证「分析能否跑完」，保留待审核状态以便观察分析产物；
    # 自动确认链路由 test_series_v3_e2e.py 覆盖。
    import app.core.config as config_mod

    monkeypatch.setattr(config_mod.get_settings(), "series_narrative_auto_confirm", False)

    client = TestClient(app)
    yield client, factory
    engine.dispose()


def _use_small_window(monkeypatch):
    """预检与编排都读同一配置入口，两处都要换。"""
    monkeypatch.setattr(
        "app.services.series.script_submission_service._settings",
        lambda: _SmallWindowSettings(),
    )
    monkeypatch.setattr(
        "app.services.series.analysis_orchestrator.get_settings",
        lambda: _SmallWindowSettings(),
    )


def _series(client: TestClient, name: str = "极端集长剧") -> str:
    r = client.post("/api/series", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _episode(client: TestClient, series_id: str, number: int) -> str:
    r = client.post(f"/api/series/{series_id}/episodes", json={"episode_number": number})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _submit(client: TestClient, series_id: str, episode_id: str, text: str) -> None:
    r = client.post(
        f"/api/series/{series_id}/episodes/{episode_id}/script-versions",
        json={"content": text},
    )
    assert r.status_code == 201, r.text


def _run_job(factory, job_type: str, episode_id: str) -> None:
    """同步执行该集指定类型的 queued 任务（模拟 worker，不启动调度进程）。"""
    db = factory()
    try:
        from app.models import TaskStage

        stage_key = "narrative" if job_type == "series_narrative_agent" else "knowledge"
        stage = (
            db.query(TaskStage)
            .join(Task, TaskStage.task_id == Task.id)
            .filter(Task.episode_id == episode_id, TaskStage.stage_key == stage_key)
            .order_by(TaskStage.stage_index.desc())
            .first()
        )
        job_id = stage.job_id if stage else None
    finally:
        db.close()
    if not job_id:
        return
    if job_type == "series_narrative_agent":
        execute_narrative_job(job_id)
    else:
        execute_knowledge_job(job_id)


def test_over_budget_episode_is_refused_without_partial_state(env, monkeypatch):
    """第二集整段远超预算：直接分析必须明确拒绝，且不建任务、不改状态。"""
    client, factory = env
    _use_small_window(monkeypatch)
    sid = _series(client)

    ep1 = _episode(client, sid, 1)
    _submit(client, sid, ep1, EP1_SCRIPT)
    pre1 = client.post(
        f"/api/series/{sid}/scripts/precheck", json={"content": EP1_SCRIPT, "episode_id": ep1}
    ).json()
    assert pre1["ok"] is True
    assert pre1["needs_split"] is False

    ep2 = _episode(client, sid, 2)
    huge = _huge_script()
    _submit(client, sid, ep2, huge)

    pre2 = client.post(
        f"/api/series/{sid}/scripts/precheck", json={"content": huge, "episode_id": ep2}
    ).json()
    assert pre2["estimated_tokens"] > pre2["budget"]
    assert pre2["needs_split"] is True
    assert pre2["can_auto_split"] is True

    db = factory()
    try:
        tasks_before = db.query(Task).count()
        jobs_before = db.query(Job).count()
    finally:
        db.close()

    r = client.post(f"/api/episodes/{ep2}/analysis", json={})
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["code"] == "llm_input_too_long"

    db = factory()
    try:
        # 拒绝必须是「干净的」：没有半成品任务/作业，状态不被改成 analyzing
        assert db.query(Task).count() == tasks_before
        assert db.query(Job).count() == jobs_before
        ep = db.get(SeriesEpisode, ep2)
        assert ep.narrative_status != "analyzing"
        assert ep.knowledge_status == "knowledge_not_started"
    finally:
        db.close()


def test_two_episodes_pasted_into_one_box_is_refused(env, monkeypatch):
    """用户把两集粘进一集：按片段看每段都放得下，但实际请求是整段，必须拒绝。"""
    client, _ = env
    _use_small_window(monkeypatch)
    sid = _series(client)
    ep = _episode(client, sid, 1)

    # 每集约 7000 字：单段在预算内（< 8000），整段 14000 字远超预算
    part = "林夜：我们继续。\n" + "话" * 6900
    pasted = f"第1集 甲\n场景1 夜\n{part}\n第2集 乙\n场景1 夜\n{part}"
    _submit(client, sid, ep, pasted)

    r = client.post(f"/api/episodes/{ep}/analysis", json={})
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["code"] == "llm_input_too_long"


@pytest.mark.skip(reason="连续集简化：剧情分析已下线，拆分后仅保留制作解析")
def test_split_segments_are_each_analyzable(env, monkeypatch):
    """拆分后每一段都能被单独分析；第一段分析成功，原文整段留存可回溯。"""
    client, factory = env
    _use_small_window(monkeypatch)
    sid = _series(client)
    ep1 = _episode(client, sid, 1)
    _submit(client, sid, ep1, EP1_SCRIPT)
    assert client.post(f"/api/episodes/{ep1}/analysis", json={}).status_code == 202
    _run_job(factory, "series_narrative_agent", ep1)
    _run_job(factory, "series_knowledge_agent", ep1)

    ep2 = _episode(client, sid, 2)
    huge = _huge_script()
    _submit(client, sid, ep2, huge)
    plan = client.post(
        f"/api/series/{sid}/scripts/precheck", json={"content": huge, "episode_id": ep2}
    ).json()

    r = client.post(
        f"/api/series/{sid}/scripts/split-submit",
        json={"content": huge, "episode_id": ep2, "segment_count": plan["segment_count"]},
    )
    assert r.status_code == 201, r.text
    body = r.json()

    # 每一段单独预检都必须放行，否则「可拆分」就是假承诺
    for item in body["episodes"]:
        cur = client.get(f"/api/episodes/{item['episode_id']}/scripts/current").json()
        pre = client.post(
            f"/api/series/{sid}/scripts/precheck",
            json={"content": cur["content"], "episode_id": item["episode_id"]},
        ).json()
        assert pre["ok"] is True
        assert pre["needs_split"] is False
        assert pre["estimated_tokens"] <= pre["budget"]

    # 第一段可直接分析并产出结果
    first = body["episodes"][0]
    assert client.post(f"/api/episodes/{first['episode_id']}/analysis", json={}).status_code == 202
    _run_job(factory, "series_narrative_agent", first["episode_id"])
    _run_job(factory, "series_knowledge_agent", first["episode_id"])

    db = factory()
    try:
        ep = db.get(SeriesEpisode, first["episode_id"])
        assert ep.narrative_status == "analysis_review"
        assert ep.knowledge_status.startswith("knowledge_")
        batch = db.get(SeriesScriptSplit, body["split_id"])
        assert batch.source_text == huge  # 原文整段留存，一个字都不少
        assert batch.segment_count == body["segment_count"]
        assert (
            db.query(SeriesScriptVersion).filter(SeriesScriptVersion.episode_id == ep2).count()
            >= 2  # 原整段版本 + 第一段版本，历史不覆盖
        )
    finally:
        db.close()

    # 工作台摘要能识别当前该分析哪一集
    summary = client.get(f"/api/series/{sid}/workspace-summary")
    assert summary.status_code == 200, summary.text


@pytest.mark.skip(reason="连续集简化：连续性临时分析已下线")
def test_second_segment_flags_provisional_until_previous_confirmed(env, monkeypatch):
    """后续段可分析，但前序未确认时连续性只能 provisional。"""
    client, factory = env
    _use_small_window(monkeypatch)
    sid = _series(client)
    ep1 = _episode(client, sid, 1)
    ep2 = _episode(client, sid, 2)
    _submit(client, sid, ep1, EP1_SCRIPT)
    _submit(client, sid, ep2, EP1_SCRIPT.replace("第一集", "第二集"))

    assert client.post(f"/api/episodes/{ep2}/analysis", json={}).status_code == 202
    _run_job(factory, "series_narrative_agent", ep2)

    detail = client.get(f"/api/episodes/{ep2}/analysis")
    assert detail.status_code == 200, detail.text
    continuity = detail.json()["analysis"]["continuity"]
    assert continuity["provisional"] is True
    assert continuity["blocked_by_episodes"]
