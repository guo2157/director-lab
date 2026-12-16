"""系列 V3 端到端测试：逐集用户剧本 → 三路分析 → 三类独立确认。

mock 纪律：只替换 LLM 客户端，Context Builder、连续性检查、StateCommitService、
知识合并全部走真实实现，验证的是真实链路而不是桩。

覆盖计划 §13 Phase 7 的端到端验收案例：
- 创建系列只填名称（不要求世界观/人物）
- 提交第 1 集用户剧本，系列与项目双写同 hash
- 分析本集：三子任务绑定同一 script version/hash，且**不生成剧本**
- 世界观/人物候选带原文证据与 certainty
- 确认知识 → Bible v1；拒绝的推断不进正式档案
- 确认剧情事实
- 第 1 集视频 running 时仍可提交并分析第 2 集
- 第 2 集读取第 1 集已确认 Bible，只提增量
- 第 2 集不覆盖第 1 集已确认内容
- 前序剧情未确认时第 2 集连续性为 provisional
- 第 2 集不能早于第 1 集写入正式剧情
"""
import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.skip(
    reason="连续集简化：剧情分析 / 世界观人物 / 连续性 / 资产匹配提案已下线，仅保留制作解析与公共素材库"
)
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.main import app
from app.models import Base, Job, SeriesBibleVersion, SeriesEpisode
from app.worker.series_analysis_executor import (
    execute_knowledge_job,
    execute_narrative_job,
)

EP1_SCRIPT = """第一集 雨夜
场景一：老城巷口。夜雨。林夜撑伞走过积水，看见墙根蜷着一个陌生人。
林夜：你还活着吗？
陌生人：别碰我……它们听得见声音。
场景二：钟楼下。林夜回头，陌生人已不见，只剩一枚生锈的铜哨。
林夜把铜哨收进内袋。
"""

EP2_SCRIPT = """第二集 铜哨
场景一：老城巷口。清晨。林夜吹响铜哨，巷子深处的感染者同时抬头。
林夜：原来它们真的听得见。
场景二：钟楼顶层。守夜人老周出现，自称认得这枚铜哨。
老周：这哨子是你父亲留下的，他当年也是守夜人。
"""

EP3_SCRIPT = """第三集 钟楼
场景一：钟楼底层。林夜随老周进入钟楼，墙上钉满巡查记录。
老周：守夜人只剩三个，我是最年轻的。
场景二：钟楼顶层。老周展开一张手绘地图，标出城中七处感染者聚集点。
老周：你父亲画过这张图，他最后一次巡查没回来。
林夜：那我就走一遍他没走完的路。
"""


class FakeLLM:
    """确定性替身：按提示词类型返回不同结构，模拟真实分析输出。"""

    def __init__(self, *args, **kwargs):
        self.model = "mock-llm"

    def chat_json(self, system_prompt: str, user_prompt: str) -> dict:
        if "世界观" in system_prompt or "系列资料整理" in system_prompt:
            # 第三集：只补守夜人规模与地图线索，不重复已确认内容
            if "钟楼底层" in user_prompt or "巡查记录" in user_prompt:
                return {
                    "summary": "第三集补充守夜人组织规模与巡查地图",
                    "worldbuilding_proposals": [
                        {
                            "field_path": "worldbuilding.social_system.night_watch",
                            "change_type": "update",
                            "proposed_value": "守夜人组织仅剩三人，老周为最年轻者",
                            "certainty": "explicit",
                            "confidence_level": "high",
                            "evidence_refs": [{"quote": "守夜人只剩三个，我是最年轻的"}],
                        }
                    ],
                    "character_proposals": [
                        {
                            "canonical_name": "老周",
                            "aliases": [],
                            "identity": "守夜人中最年轻者",
                            "role_candidate": "supporting",
                            "appearance_baseline": "钟楼顶层的年长男子",
                            "certainty": "explicit",
                            "confidence_level": "high",
                            "evidence_refs": [{"quote": "我是最年轻的"}],
                            "is_new": False,
                        }
                    ],
                }
            if "第二集" in user_prompt or "铜哨" in user_prompt and "父亲" in user_prompt:
                return {
                    "summary": "第二集补充守夜人组织与铜哨来源",
                    "worldbuilding_proposals": [
                        {
                            "field_path": "worldbuilding.world_rules.sound_lure",
                            "change_type": "add",
                            "proposed_value": "感染者对声音敏感，会被哨声吸引",
                            "certainty": "explicit",
                            "confidence_level": "high",
                            "evidence_refs": [{"quote": "巷子深处的感染者同时抬头"}],
                        },
                        {
                            "field_path": "worldbuilding.social_system.night_watch",
                            "change_type": "add",
                            "proposed_value": "存在守夜人组织，负责在城中巡查感染者",
                            "certainty": "inferred",
                            "confidence_level": "medium",
                            "evidence_refs": [{"quote": "他当年也是守夜人"}],
                        },
                    ],
                    "character_proposals": [
                        {
                            "canonical_name": "老周",
                            "aliases": [],
                            "identity": "守夜人",
                            "role_candidate": "supporting",
                            "appearance_baseline": "钟楼顶层的年长男子",
                            "certainty": "explicit",
                            "confidence_level": "high",
                            "evidence_refs": [{"quote": "守夜人老周出现"}],
                            "is_new": True,
                        }
                    ],
                }
            return {
                "summary": "第一集建立末日城市与主角林夜",
                "worldbuilding_proposals": [
                    {
                        "field_path": "worldbuilding.era.modern_decay",
                        "change_type": "add",
                        "proposed_value": "现代都市衰败背景，老城仍有积水巷口与钟楼",
                        "certainty": "explicit",
                        "confidence_level": "high",
                        "evidence_refs": [{"quote": "老城巷口。夜雨。"}],
                    },
                    {
                        "field_path": "worldbuilding.world_rules.infection",
                        "change_type": "add",
                        "proposed_value": "存在被称作「它们」的感染者，对声音敏感",
                        "certainty": "explicit",
                        "confidence_level": "high",
                        "evidence_refs": [{"quote": "它们听得见声音"}],
                    },
                    {
                        # 无证据的推断：引用无法在原文定位 → certainty 必须被降级
                        "field_path": "worldbuilding.power_system.levels",
                        "change_type": "add",
                        "proposed_value": "感染者分五个等级",
                        "certainty": "explicit",
                        "confidence_level": "low",
                        "evidence_refs": [{"quote": "感染者分五个等级"}],
                    },
                ],
                "character_proposals": [
                    {
                        "canonical_name": "林夜",
                        "aliases": [],
                        "identity": "夜间出行的年轻人",
                        "role_candidate": "protagonist",
                        "appearance_baseline": "撑伞，穿深色外套",
                        "personality": ["谨慎"],
                        "goals_and_motivation": ["寻找父亲的过去"],
                        "certainty": "explicit",
                        "confidence_level": "high",
                        "evidence_refs": [{"quote": "林夜撑伞走过积水"}],
                        "is_new": True,
                    },
                    {
                        "canonical_name": "陌生人",
                        "aliases": [],
                        "role_candidate": "unnamed",
                        "identity": "身份不明，被感染者追赶",
                        "certainty": "inferred",
                        "confidence_level": "low",
                        "evidence_refs": [{"quote": "墙根蜷着一个陌生人"}],
                        "is_new": True,
                    },
                ],
            }
        # 剧情分析
        if "钟楼底层" in user_prompt or "巡查记录" in user_prompt:
            return {
                "synopsis": "林夜随老周进入钟楼，得知守夜人仅剩三人并接下父亲的巡查地图。",
                "scenes": [{"name": "钟楼底层", "summary": "巡查记录与守夜人现状"}],
                "characters": [{"name": "林夜"}, {"name": "老周"}],
                "props": [{"name": "巡查地图"}],
                "events": [
                    {
                        "event_key": "ev_night_watch_three",
                        "event_type": "revelation",
                        "title": "守夜人仅剩三人",
                        "description": "老周说明守夜人只剩三个，自己是最年轻的",
                        "importance": 4,
                        "source_text": "守夜人只剩三个，我是最年轻的",
                        "involved_asset_names": ["老周"],
                    },
                    {
                        "event_key": "ev_map_inherited",
                        "event_type": "prop_acquired",
                        "title": "林夜接过父亲的巡查地图",
                        "description": "地图标出七处感染者聚集点，是父亲遗物",
                        "importance": 5,
                        "source_text": "你父亲画过这张图",
                        "involved_asset_names": ["巡查地图"],
                    },
                ],
                "plot_thread_updates": [
                    {"title": "父亲的过去", "action": "advance", "note": "巡查未归"}
                ],
                "character_states": [],
                "prop_states": [],
                "scene_states": [],
                "ambiguities": [],
                "self_check": {"no_rewrite": True, "all_events_have_evidence": True},
            }
        if "铜哨" in user_prompt and "老周" in user_prompt:
            return {
                "synopsis": "林夜验证铜哨能吸引感染者，并遇到认识铜哨的守夜人老周。",
                "scenes": [{"name": "老城巷口", "summary": "清晨吹哨引来感染者"}],
                "characters": [{"name": "林夜"}, {"name": "老周"}],
                "props": [{"name": "铜哨"}],
                "events": [
                    {
                        "event_key": "ev_whistle_works",
                        "event_type": "revelation",
                        "title": "铜哨能吸引感染者",
                        "description": "林夜吹响铜哨后感染者同时抬头",
                        "importance": 5,
                        "source_text": "巷子深处的感染者同时抬头",
                        "involved_asset_names": ["铜哨"],
                    },
                    {
                        "event_key": "ev_zhou_appears",
                        "event_type": "character_appearance",
                        "title": "守夜人老周出现",
                        "description": "老周自称认得铜哨",
                        "importance": 4,
                        "source_text": "守夜人老周出现",
                        "involved_asset_names": ["老周"],
                    },
                ],
                "plot_thread_updates": [
                    {"title": "铜哨的来历", "action": "advance", "note": "指向父亲"}
                ],
                "character_states": [],
                "prop_states": [],
                "scene_states": [],
                "ambiguities": [],
                "self_check": {"no_rewrite": True, "all_events_have_evidence": True},
            }
        return {
            "synopsis": "林夜在雨夜巷口遇到一个陌生人，得到一枚铜哨。",
            "scenes": [{"name": "老城巷口", "summary": "雨夜遇见陌生人"}],
            "characters": [{"name": "林夜"}, {"name": "陌生人"}],
            "props": [{"name": "铜哨"}],
            "events": [
                {
                    "event_key": "ev_meet_stranger",
                    "event_type": "character_appearance",
                    "title": "林夜遇到陌生人",
                    "description": "墙根蜷着陌生人，警告别碰他",
                    "importance": 4,
                    "source_text": "墙根蜷着一个陌生人",
                    "involved_asset_names": ["陌生人"],
                },
                {
                    "event_key": "ev_get_whistle",
                    "event_type": "prop_acquired",
                    "title": "林夜得到铜哨",
                    "description": "陌生人消失后留下生锈铜哨，林夜收起",
                    "importance": 5,
                    "source_text": "只剩一枚生锈的铜哨",
                    "involved_asset_names": ["铜哨"],
                },
            ],
            "plot_thread_updates": [
                {"title": "铜哨的来历", "action": "advance", "note": "陌生人留下"}
            ],
            "character_states": [],
            "prop_states": [],
            "scene_states": [],
            "ambiguities": [
                {"kind": "identity", "detail": "陌生人的身份未说明", "candidates": []}
            ],
            "self_check": {"no_rewrite": True, "all_events_have_evidence": True},
        }


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'v3.db'}")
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

    # 这些用例覆盖的是「提案 / 分析结果进入人工审核」的链路；自动确认由
    # test_knowledge_auto_confirm_merges_without_review 与
    # test_narrative_auto_confirm_writes_official_facts 单独覆盖。
    import app.core.config as config_mod

    monkeypatch.setattr(config_mod.get_settings(), "series_knowledge_auto_confirm", False)
    monkeypatch.setattr(config_mod.get_settings(), "series_narrative_auto_confirm", False)

    client = TestClient(app)
    yield client, factory
    engine.dispose()


def _run_jobs(factory, job_type: str, episode_id: str | None = None) -> None:
    """同步执行指定类型的 queued 任务（模拟 worker）。

    多集并存时按 `episode_id` 精确定位：Job 本身不带集号，归属在 Task 上，
    经 TaskStage.job_id 反查。不指定时取最新一条（兼容单集用例）。
    """
    db = factory()
    try:
        q = db.query(Job).filter(Job.job_type == job_type, Job.status == "queued")
        job_id = None
        if episode_id is not None:
            from app.models import Task, TaskStage

            stage_key = (
                "narrative"
                if job_type == "series_narrative_agent"
                else "knowledge"
                if job_type == "series_knowledge_agent"
                else None
            )
            q2 = (
                db.query(TaskStage)
                .join(Task, TaskStage.task_id == Task.id)
                .filter(Task.episode_id == episode_id)
            )
            if stage_key:
                q2 = q2.filter(TaskStage.stage_key == stage_key)
            stages = q2.order_by(TaskStage.stage_index.asc()).all()
            stage_job_ids = {s.job_id for s in stages if s.job_id}
            job = (
                q.filter(Job.id.in_(stage_job_ids))
                .order_by(Job.created_at.desc())
                .first()
                if stage_job_ids
                else None
            )
        else:
            job = q.order_by(Job.created_at.desc()).first()
        job_id = job.id if job else None
    finally:
        db.close()
    if job_id is None:
        return
    if job_type == "series_narrative_agent":
        execute_narrative_job(job_id)
    elif job_type == "series_knowledge_agent":
        execute_knowledge_job(job_id)


def _create_series(client: TestClient, name: str = "铜哨纪事") -> str:
    r = client.post("/api/series", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _submit(client: TestClient, series_id: str, number: int, text: str) -> dict:
    r = client.post(
        f"/api/series/{series_id}/episodes",
        json={"episode_number": number, "title": f"第{number}集"},
    )
    assert r.status_code == 201, r.text
    episode_id = r.json()["id"]
    r = client.post(
        f"/api/series/{series_id}/episodes/{episode_id}/script-versions",
        json={"content": text, "client_request_id": f"req-{number}"},
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_create_series_only_needs_name(env):
    client, _ = env
    r = client.post("/api/series", json={"name": "只填名称"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["name"] == "只填名称"
    assert body["description"] is None
    # 创建即建立空 Bible v1，但不要求用户填写世界观
    r = client.get(f"/api/series/{body['id']}/knowledge")
    assert r.status_code == 200
    assert r.json()["bible_version"] == 1
    assert r.json()["character_profiles"] == []


def test_workspace_summary_points_to_submit_first_episode(env):
    client, _ = env
    series_id = _create_series(client)
    r = client.get(f"/api/series/{series_id}/workspace-summary")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["recommended_action"]["type"] == "submit_script"
    assert body["recommended_action"]["episode_number"] == 1
    assert body["episode_counts"]["script_received"] == 0
    assert body["knowledge"]["character_count"] == 0
    assert body["knowledge"]["status"] == "未建立"


def test_workspace_summary_recommends_analysis_after_submit(env):
    """刚提交剧本时不能推荐「确认剧情」——那时还没有分析结果可确认。"""
    client, _ = env
    series_id = _create_series(client)
    payload = _submit(client, series_id, 1, EP1_SCRIPT)
    body = client.get(f"/api/series/{series_id}/workspace-summary").json()
    assert body["recommended_action"]["type"] == "analyze_episode"
    assert body["recommended_action"]["episode_id"] == payload["episode_id"]
    assert body["episode_counts"]["script_received"] == 1


def test_workspace_summary_recommends_review_after_analysis(env):
    client, factory = env
    series_id = _create_series(client)
    payload = _submit(client, series_id, 1, EP1_SCRIPT)
    client.post(f"/api/episodes/{payload['episode_id']}/analysis", json={})
    _run_jobs(factory, "series_narrative_agent")
    _run_jobs(factory, "series_knowledge_agent")

    body = client.get(f"/api/series/{series_id}/workspace-summary").json()
    assert body["recommended_action"]["type"] == "review_episode_analysis"
    assert body["episode_counts"]["analysis_review"] == 1
    assert any(i["kind"] == "knowledge_review" for i in body["attention_items"])


def test_workspace_summary_ignores_production_status(env):
    """第 1 集制作失败不影响「可以提交第 2 集」的推荐。"""
    client, factory = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, EP1_SCRIPT)
    client.post(f"/api/episodes/{ep1['episode_id']}/analysis", json={})
    _run_jobs(factory, "series_narrative_agent")
    _run_jobs(factory, "series_knowledge_agent")

    # 确认剧情 + 知识，然后让制作失败
    proposal = client.get(f"/api/episodes/{ep1['episode_id']}/knowledge-proposals").json()["proposals"][0]
    knowledge = client.get(f"/api/series/{series_id}/knowledge").json()
    client.post(
        f"/api/episodes/{ep1['episode_id']}/knowledge-proposals/{proposal['proposal_id']}/confirm",
        json={"expected_bible_version_id": knowledge["bible_version_id"]},
    )
    analysis = client.get(f"/api/episodes/{ep1['episode_id']}/analysis").json()
    client.post(
        f"/api/episodes/{ep1['episode_id']}/scripts/{analysis['analysis']['series_script_version_id']}/confirm",
        json={"expected_series_state_version": analysis["series_state_version"]},
    )

    db = factory()
    try:
        row = db.get(SeriesEpisode, ep1["episode_id"])
        row.production_status = "failed"
        db.commit()
    finally:
        db.close()

    body = client.get(f"/api/series/{series_id}/workspace-summary").json()
    assert body["episode_counts"]["production_failed"] == 1
    # 失败任务优先处理，但推荐动作绝不能因为制作失败而阻断第 2 集
    assert body["recommended_action"]["type"] in ("start_production", "submit_script")
    assert any(i["kind"] == "production_failed" for i in body["attention_items"])
    assert body["next_episode_number"] == 2


def test_submit_episode_writes_both_versions_same_hash(env):
    client, _ = env
    series_id = _create_series(client)
    payload = _submit(client, series_id, 1, EP1_SCRIPT)
    assert payload["content_hash"] == payload["project_content_hash"]
    assert payload["source_kind"] == "user_provided"
    assert payload["narrative_status"] == "received"

    r = client.get(f"/api/episodes/{payload['episode_id']}/scripts/current")
    body = r.json()
    assert body["exists"] is True
    assert body["content"] == EP1_SCRIPT.strip()
    assert body["hash_consistent"] is True


def test_analysis_runs_three_stages_and_never_produces_script(env):
    client, factory = env
    series_id = _create_series(client)
    payload = _submit(client, series_id, 1, EP1_SCRIPT)
    episode_id = payload["episode_id"]

    r = client.post(f"/api/episodes/{episode_id}/analysis", json={})
    assert r.status_code == 202, r.text
    started = r.json()
    assert set(started["jobs"].keys()) == {"project_parse", "narrative", "knowledge"}
    assert started["content_hash"] == payload["content_hash"]

    # 三个 Job 都绑定真实 Project 且同一 script version
    db = factory()
    try:
        jobs = db.query(Job).filter(Job.id.in_(started["jobs"].values())).all()
        assert len(jobs) == 3
        assert {j.project_id for j in jobs} == {payload["project_id"]}
        for job in jobs:
            assert job.params["series_script_version_id"] == payload["series_script_version_id"]
    finally:
        db.close()

    _run_jobs(factory, "series_narrative_agent")
    _run_jobs(factory, "series_knowledge_agent")

    r = client.get(f"/api/episodes/{episode_id}/analysis")
    assert r.status_code == 200, r.text
    body = r.json()
    analysis = body["analysis"]
    assert analysis is not None
    # 分析绝不产出替代剧本
    assert analysis["narrative"]["produces_script"] is False
    assert "script" not in analysis["narrative"]
    assert len(analysis["events"]) == 2
    assert {e["fact_status"] for e in analysis["events"]} == {"proposed"}
    # 证据可定位
    assert all(e["evidence_located"] for e in analysis["events"])
    assert body["readiness"]["narrative"]["ready"] is True


def test_knowledge_proposal_has_evidence_and_downgrades_fake_quotes(env):
    client, factory = env
    series_id = _create_series(client)
    payload = _submit(client, series_id, 1, EP1_SCRIPT)
    episode_id = payload["episode_id"]

    client.post(f"/api/episodes/{episode_id}/analysis", json={})
    _run_jobs(factory, "series_knowledge_agent")

    r = client.get(f"/api/episodes/{episode_id}/knowledge-proposals")
    assert r.status_code == 200, r.text
    proposals = r.json()["proposals"]
    assert len(proposals) == 1
    proposal = proposals[0]
    assert proposal["status"] == "proposed"
    wb = {p["field_path"]: p for p in proposal["worldbuilding_proposals"]}
    assert "worldbuilding.era.modern_decay" in wb
    assert wb["worldbuilding.era.modern_decay"]["certainty"] == "explicit"
    # 伪造证据的那条：引用无法定位 → certainty 必须降级为 inferred
    fake = wb["worldbuilding.power_system.levels"]
    assert fake["certainty"] == "inferred"
    assert fake["evidence_refs"][0]["located"] is False
    # 正式 Bible 未被改动
    r = client.get(f"/api/series/{series_id}/knowledge")
    assert r.json()["character_profiles"] == []


def test_confirm_knowledge_creates_bible_version(env):
    client, factory = env
    series_id = _create_series(client)
    payload = _submit(client, series_id, 1, EP1_SCRIPT)
    episode_id = payload["episode_id"]
    client.post(f"/api/episodes/{episode_id}/analysis", json={})
    _run_jobs(factory, "series_knowledge_agent")

    proposal = client.get(f"/api/episodes/{episode_id}/knowledge-proposals").json()["proposals"][0]
    knowledge = client.get(f"/api/series/{series_id}/knowledge").json()

    r = client.post(
        f"/api/episodes/{episode_id}/knowledge-proposals/{proposal['proposal_id']}/confirm",
        json={"expected_bible_version_id": knowledge["bible_version_id"]},
    )
    assert r.status_code == 200, r.text
    result = r.json()
    assert result["status"] == "confirmed"
    assert result["bible_version"] == 2
    assert len(result["changes"]) > 0

    after = client.get(f"/api/series/{series_id}/knowledge").json()
    assert after["bible_version"] == 2
    names = {c["canonical_name"] for c in after["character_profiles"]}
    assert names == {"林夜", "陌生人"}
    assert after["worldbuilding"]["era"]["modern_decay"]["value"].startswith("现代都市")
    # 历史版本保留
    versions = [v["version"] for v in after["versions"]]
    assert versions == [2, 1]


def test_knowledge_auto_confirm_merges_without_review(env, monkeypatch):
    """开启自动确认后：提取完成即并入正式 Bible，不再留下待审提案。"""
    client, factory = env
    import app.core.config as config_mod

    monkeypatch.setattr(config_mod.get_settings(), "series_knowledge_auto_confirm", True)

    series_id = _create_series(client)
    payload = _submit(client, series_id, 1, EP1_SCRIPT)
    episode_id = payload["episode_id"]
    client.post(f"/api/episodes/{episode_id}/analysis", json={})
    _run_jobs(factory, "series_knowledge_agent")

    proposal = client.get(f"/api/episodes/{episode_id}/knowledge-proposals").json()["proposals"][0]
    assert proposal["status"] == "confirmed"

    knowledge = client.get(f"/api/series/{series_id}/knowledge").json()
    assert knowledge["bible_version"] == 2
    assert {c["canonical_name"] for c in knowledge["character_profiles"]} == {"林夜", "陌生人"}
    assert knowledge["pending_proposals"] == []
    assert knowledge["summary"]["pending_proposals"] == 0


def test_narrative_auto_confirm_writes_official_facts(env, monkeypatch):
    """开启自动确认后：分析完成即写入正式剧情事件与快照，不再停在待审核。"""
    client, factory = env
    import app.core.config as config_mod

    monkeypatch.setattr(config_mod.get_settings(), "series_narrative_auto_confirm", True)

    from app.models import ContinuitySnapshot, StoryEvent

    series_id = _create_series(client)
    payload = _submit(client, series_id, 1, EP1_SCRIPT)
    episode_id = payload["episode_id"]
    client.post(f"/api/episodes/{episode_id}/analysis", json={})
    _run_jobs(factory, "series_narrative_agent")

    db = factory()
    try:
        ep = db.get(SeriesEpisode, episode_id)
        assert ep.script_status == "confirmed"
        assert ep.narrative_status == "confirmed"
        assert ep.confirmed_script_version_id == payload["series_script_version_id"]
        events = (
            db.query(StoryEvent)
            .filter(
                StoryEvent.episode_id == episode_id,
                StoryEvent.fact_status == "confirmed",
            )
            .all()
        )
        assert len(events) == 2
        snapshots = (
            db.query(ContinuitySnapshot)
            .filter(ContinuitySnapshot.series_id == series_id)
            .all()
        )
        assert len(snapshots) == 1
    finally:
        db.close()

    body = client.get(f"/api/episodes/{episode_id}/analysis").json()
    assert body["readiness"]["narrative"]["confirmed"] is True


def test_rejected_proposal_never_enters_bible(env):
    client, factory = env
    series_id = _create_series(client)
    payload = _submit(client, series_id, 1, EP1_SCRIPT)
    episode_id = payload["episode_id"]
    client.post(f"/api/episodes/{episode_id}/analysis", json={})
    _run_jobs(factory, "series_knowledge_agent")
    proposal = client.get(f"/api/episodes/{episode_id}/knowledge-proposals").json()["proposals"][0]

    r = client.post(
        f"/api/episodes/{episode_id}/knowledge-proposals/{proposal['proposal_id']}/reject",
        json={"reason": "推断不采纳"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "rejected"

    knowledge = client.get(f"/api/series/{series_id}/knowledge").json()
    assert knowledge["bible_version"] == 1
    assert knowledge["character_profiles"] == []


def test_accepting_subset_only_merges_accepted_items(env):
    client, factory = env
    series_id = _create_series(client)
    payload = _submit(client, series_id, 1, EP1_SCRIPT)
    episode_id = payload["episode_id"]
    client.post(f"/api/episodes/{episode_id}/analysis", json={})
    _run_jobs(factory, "series_knowledge_agent")
    proposal = client.get(f"/api/episodes/{episode_id}/knowledge-proposals").json()["proposals"][0]
    knowledge = client.get(f"/api/series/{series_id}/knowledge").json()

    # 只接受第一集世界观的一条 + 只接受林夜
    wb_id = next(
        p["proposal_id"]
        for p in proposal["worldbuilding_proposals"]
        if p["field_path"] == "worldbuilding.world_rules.infection"
    )
    char_id = next(
        p["proposal_id"]
        for p in proposal["character_proposals"]
        if p["canonical_name"] == "林夜"
    )
    r = client.post(
        f"/api/episodes/{episode_id}/knowledge-proposals/{proposal['proposal_id']}/confirm",
        json={
            "expected_bible_version_id": knowledge["bible_version_id"],
            "accepted_worldbuilding": [wb_id],
            "accepted_characters": [char_id],
        },
    )
    assert r.status_code == 200, r.text

    after = client.get(f"/api/series/{series_id}/knowledge").json()
    names = {c["canonical_name"] for c in after["character_profiles"]}
    assert names == {"林夜"}
    era = after["worldbuilding"].get("era")
    assert era is None  # 未接受的维度不得进入正式档案
    assert after["worldbuilding"]["world_rules"]["infection"]["value"].startswith("存在被称作")


def test_stale_base_bible_conflict_returns_409(env):
    client, factory = env
    series_id = _create_series(client)
    payload = _submit(client, series_id, 1, EP1_SCRIPT)
    episode_id = payload["episode_id"]
    client.post(f"/api/episodes/{episode_id}/analysis", json={})
    _run_jobs(factory, "series_knowledge_agent")
    proposal = client.get(f"/api/episodes/{episode_id}/knowledge-proposals").json()["proposals"][0]

    r = client.post(
        f"/api/episodes/{episode_id}/knowledge-proposals/{proposal['proposal_id']}/confirm",
        json={"expected_bible_version_id": "sbv_不存在的版本"},
    )
    assert r.status_code == 409, r.text
    assert "series_knowledge_base_conflict" in r.text


def test_narrative_confirm_writes_official_facts(env):
    client, factory = env
    series_id = _create_series(client)
    payload = _submit(client, series_id, 1, EP1_SCRIPT)
    episode_id = payload["episode_id"]
    client.post(f"/api/episodes/{episode_id}/analysis", json={})
    _run_jobs(factory, "series_narrative_agent")

    analysis = client.get(f"/api/episodes/{episode_id}/analysis").json()
    script_id = analysis["analysis"]["series_script_version_id"]
    state_version = analysis["series_state_version"]

    r = client.post(
        f"/api/episodes/{episode_id}/scripts/{script_id}/confirm",
        json={"expected_series_state_version": state_version},
    )
    assert r.status_code == 200, r.text
    confirmed = r.json()
    assert confirmed["script_status"] == "confirmed"
    assert confirmed["committed_event_count"] == 2

    events = client.get(f"/api/series/{series_id}/story-events").json()
    assert {e["fact_status"] for e in events} == {"confirmed"}
    assert {e["event_key"] for e in events} == {"ev_meet_stranger", "ev_get_whistle"}


def test_second_episode_allowed_while_first_production_running(env):
    """第 1 集视频正在生成/失败，都不阻断第 2 集提交与分析。"""
    client, factory = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, EP1_SCRIPT)

    db = factory()
    try:
        row = db.get(SeriesEpisode, ep1["episode_id"])
        row.production_status = "running"
        db.commit()
    finally:
        db.close()

    ep2 = _submit(client, series_id, 2, EP2_SCRIPT)
    assert ep2["episode_number"] == 2

    r = client.post(f"/api/episodes/{ep2['episode_id']}/analysis", json={})
    assert r.status_code == 202, r.text

    # 再试 failed 状态同样不阻断
    db = factory()
    try:
        row = db.get(SeriesEpisode, ep1["episode_id"])
        row.production_status = "failed"
        db.commit()
    finally:
        db.close()
    r = client.post(f"/api/episodes/{ep2['episode_id']}/analysis/retry", json={"stage": "narrative"})
    assert r.status_code == 202, r.text


def test_second_episode_provisional_when_first_unconfirmed(env):
    client, factory = env
    series_id = _create_series(client)
    _submit(client, series_id, 1, EP1_SCRIPT)
    ep2 = _submit(client, series_id, 2, EP2_SCRIPT)

    client.post(f"/api/episodes/{ep2['episode_id']}/analysis", json={})
    _run_jobs(factory, "series_narrative_agent")

    body = client.get(f"/api/episodes/{ep2['episode_id']}/analysis").json()
    continuity = body["analysis"]["continuity"]
    assert continuity["status"] == "provisional"
    assert continuity["provisional"] is True
    assert continuity["blocked_by_episodes"][0]["episode_number"] == 1
    # 绝不能显示为「一致性通过」
    assert body["episode"]["continuity_status"] == "provisional"


def test_second_episode_cannot_commit_before_first(env):
    client, factory = env
    series_id = _create_series(client)
    _submit(client, series_id, 1, EP1_SCRIPT)
    ep2 = _submit(client, series_id, 2, EP2_SCRIPT)
    client.post(f"/api/episodes/{ep2['episode_id']}/analysis", json={})
    _run_jobs(factory, "series_narrative_agent")

    analysis = client.get(f"/api/episodes/{ep2['episode_id']}/analysis").json()
    script_id = analysis["analysis"]["series_script_version_id"]
    r = client.post(
        f"/api/episodes/{ep2['episode_id']}/scripts/{script_id}/confirm",
        json={"expected_series_state_version": analysis["series_state_version"]},
    )
    assert r.status_code == 409, r.text
    assert "series_episode_order_conflict" in r.text

    # 正式剧情仍为空
    events = client.get(f"/api/series/{series_id}/story-events").json()
    assert events == []


def test_second_episode_reads_confirmed_bible_and_only_adds_delta(env):
    client, factory = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, EP1_SCRIPT)
    client.post(f"/api/episodes/{ep1['episode_id']}/analysis", json={})
    _run_jobs(factory, "series_narrative_agent")
    _run_jobs(factory, "series_knowledge_agent")

    proposal = client.get(
        f"/api/episodes/{ep1['episode_id']}/knowledge-proposals"
    ).json()["proposals"][0]
    knowledge = client.get(f"/api/series/{series_id}/knowledge").json()
    client.post(
        f"/api/episodes/{ep1['episode_id']}/knowledge-proposals/{proposal['proposal_id']}/confirm",
        json={"expected_bible_version_id": knowledge["bible_version_id"]},
    )
    # 第 1 集剧情也确认
    analysis1 = client.get(f"/api/episodes/{ep1['episode_id']}/analysis").json()
    client.post(
        f"/api/episodes/{ep1['episode_id']}/scripts/{analysis1['analysis']['series_script_version_id']}/confirm",
        json={"expected_series_state_version": analysis1["series_state_version"]},
    )

    ep2 = _submit(client, series_id, 2, EP2_SCRIPT)
    client.post(f"/api/episodes/{ep2['episode_id']}/analysis", json={})
    _run_jobs(factory, "series_narrative_agent")
    _run_jobs(factory, "series_knowledge_agent")

    # 确认第 1 集知识后激活版本已推进，第 2 集提案必须基于**最新**激活版本
    confirmed_bible = client.get(f"/api/series/{series_id}/knowledge").json()
    assert confirmed_bible["bible_version"] == 2

    p2 = client.get(f"/api/episodes/{ep2['episode_id']}/knowledge-proposals").json()["proposals"][0]
    assert p2["base_bible_version_id"] == confirmed_bible["bible_version_id"]
    # 只提增量：不重复提交第一集已有的 infection 规则
    paths = {p["field_path"] for p in p2["worldbuilding_proposals"]}
    assert "worldbuilding.world_rules.sound_lure" in paths
    assert "worldbuilding.world_rules.infection" not in paths

    # 确认后形成新版本，且第 1 集内容不被覆盖
    r = client.post(
        f"/api/episodes/{ep2['episode_id']}/knowledge-proposals/{p2['proposal_id']}/confirm",
        json={"expected_bible_version_id": confirmed_bible["bible_version_id"]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["bible_version"] == 3

    after = client.get(f"/api/series/{series_id}/knowledge").json()
    names = {c["canonical_name"] for c in after["character_profiles"]}
    assert {"林夜", "陌生人", "老周"} <= names
    assert after["worldbuilding"]["world_rules"]["infection"]["value"].startswith("存在被称作")
    assert after["worldbuilding"]["world_rules"]["sound_lure"]["value"].startswith("感染者对声音")


def test_knowledge_order_guard_blocks_second_episode(env):
    """第 1 集知识未确认时，第 2 集知识不能并入正式 Bible。"""
    client, factory = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, EP1_SCRIPT)
    client.post(f"/api/episodes/{ep1['episode_id']}/analysis", json={})
    _run_jobs(factory, "series_knowledge_agent")

    ep2 = _submit(client, series_id, 2, EP2_SCRIPT)
    client.post(f"/api/episodes/{ep2['episode_id']}/analysis", json={})
    _run_jobs(factory, "series_knowledge_agent")

    p2 = client.get(f"/api/episodes/{ep2['episode_id']}/knowledge-proposals").json()["proposals"][0]
    assert p2["is_provisional"] is True

    knowledge = client.get(f"/api/series/{series_id}/knowledge").json()
    r = client.post(
        f"/api/episodes/{ep2['episode_id']}/knowledge-proposals/{p2['proposal_id']}/confirm",
        json={"expected_bible_version_id": knowledge["bible_version_id"]},
    )
    assert r.status_code == 409, r.text
    assert "series_episode_order_conflict" in r.text


def test_retry_only_reruns_requested_stage(env):
    client, factory = env
    series_id = _create_series(client)
    payload = _submit(client, series_id, 1, EP1_SCRIPT)
    episode_id = payload["episode_id"]

    first = client.post(f"/api/episodes/{episode_id}/analysis", json={}).json()
    _run_jobs(factory, "series_knowledge_agent")

    r = client.post(
        f"/api/episodes/{episode_id}/analysis/retry",
        json={"stage": "knowledge", "series_script_version_id": payload["series_script_version_id"]},
    )
    assert r.status_code == 202, r.text
    retried = r.json()
    # 只重建 knowledge 一个阶段
    assert set(retried["stages"]) == {"knowledge"}
    assert retried["jobs"]["knowledge"] != first["jobs"]["knowledge"]


def test_resubmit_marks_previous_analysis_stale(env):
    client, factory = env
    series_id = _create_series(client)
    payload = _submit(client, series_id, 1, EP1_SCRIPT)
    client.post(f"/api/episodes/{payload['episode_id']}/analysis", json={})
    _run_jobs(factory, "series_narrative_agent")

    r = client.post(
        f"/api/series/{series_id}/episodes/{payload['episode_id']}/script-versions",
        json={"content": EP1_SCRIPT + "\n场景三：林夜回到家。"},
    )
    assert r.status_code == 201, r.text

    db = factory()
    try:
        from app.models import SeriesScriptVersion

        old = db.get(SeriesScriptVersion, payload["series_script_version_id"])
        assert old.analysis_status == "stale"
        assert old.content == EP1_SCRIPT.strip()  # 原文不被覆盖
    finally:
        db.close()


def test_asset_candidates_read_v3_narrative_names(env):
    """资产匹配建议必须能从 V3 分析结果里取到名称（对象数组的 name 字段）。"""
    client, factory = env
    series_id = _create_series(client)
    payload = _submit(client, series_id, 1, EP1_SCRIPT)
    client.post(f"/api/episodes/{payload['episode_id']}/analysis", json={})
    _run_jobs(factory, "series_narrative_agent")

    r = client.post(f"/api/episodes/{payload['episode_id']}/assets/resolve")
    assert r.status_code == 200, r.text
    body = r.json()
    # 第一集分析给出 林夜 / 陌生人 / 铜哨 / 老城巷口
    assert "林夜" in body["candidates"]
    assert "陌生人" in body["candidates"]
    assert "铜哨" in body["candidates"]
    # 名称匹配只作提示，不自动合并
    assert "人工确认" in body["note"]


def test_continuity_recheck_clears_provisional_after_previous_confirm(env):
    """Phase 5-4：前序剧情确认后，本集 continuity 可从 provisional 重检为正式结果。"""
    client, factory = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, EP1_SCRIPT)
    ep2 = _submit(client, series_id, 2, EP2_SCRIPT)

    # 两集都分析；此时第 1 集剧情未确认 → 第 2 集连续性为 provisional
    for payload in (ep1, ep2):
        client.post(f"/api/episodes/{payload['episode_id']}/analysis", json={})
        _run_jobs(factory, "series_narrative_agent", payload["episode_id"])

    r = client.post(f"/api/episodes/{ep2['episode_id']}/continuity/recheck")
    assert r.status_code == 200, r.text
    assert r.json()["provisional"] is True
    assert r.json()["blocked_by_episodes"]

    # 确认第 1 集剧情后再重检 → 不再是 provisional
    analysis1 = client.get(f"/api/episodes/{ep1['episode_id']}/analysis").json()
    r = client.post(
        f"/api/episodes/{ep1['episode_id']}/scripts/"
        f"{analysis1['analysis']['series_script_version_id']}/confirm",
        json={"expected_series_state_version": analysis1["series_state_version"]},
    )
    assert r.status_code == 200, r.text

    r = client.post(f"/api/episodes/{ep2['episode_id']}/continuity/recheck")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["rechecked"] is True
    assert body["provisional"] is False
    assert body["continuity_status"] != "provisional"
    assert body["blocked_by_episodes"] == []
    # 重检不得重跑制作解析
    assert "未重跑制作解析" in body["note"]


def test_continuity_recheck_without_analysis_is_noop(env):
    client, _ = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, EP1_SCRIPT)
    r = client.post(f"/api/episodes/{ep1['episode_id']}/continuity/recheck")
    assert r.status_code == 200, r.text
    assert r.json()["rechecked"] is False


def test_three_episode_full_flow(env):
    """计划 §13 Phase 7 端到端案例：三集逐集提交，第 1 集视频失败也不阻断第 3 集。"""
    client, factory = env
    series_id = _create_series(client)

    # ---- 第 1 集：提交 → 分析 → 确认知识 → 确认剧情
    ep1 = _submit(client, series_id, 1, EP1_SCRIPT)
    assert client.post(f"/api/episodes/{ep1['episode_id']}/analysis", json={}).status_code == 202
    _run_jobs(factory, "series_narrative_agent")
    _run_jobs(factory, "series_knowledge_agent")

    k1 = client.get(f"/api/series/{series_id}/knowledge").json()
    prop1 = client.get(f"/api/episodes/{ep1['episode_id']}/knowledge-proposals").json()["proposals"][0]
    r = client.post(
        f"/api/episodes/{ep1['episode_id']}/knowledge-proposals/{prop1['proposal_id']}/confirm",
        json={"expected_bible_version_id": k1["bible_version_id"]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["bible_version"] == 2

    a1 = client.get(f"/api/episodes/{ep1['episode_id']}/analysis").json()
    r = client.post(
        f"/api/episodes/{ep1['episode_id']}/scripts/"
        f"{a1['analysis']['series_script_version_id']}/confirm",
        json={"expected_series_state_version": a1["series_state_version"]},
    )
    assert r.status_code == 200, r.text

    # ---- 第 1 集视频进入失败态，绝不能阻断后续集
    db = factory()
    try:
        db.get(SeriesEpisode, ep1["episode_id"]).production_status = "failed"
        db.commit()
    finally:
        db.close()

    # ---- 第 2 集：读取已确认 Bible v2，只提增量
    ep2 = _submit(client, series_id, 2, EP2_SCRIPT)
    assert client.post(f"/api/episodes/{ep2['episode_id']}/analysis", json={}).status_code == 202
    _run_jobs(factory, "series_narrative_agent", ep2["episode_id"])
    _run_jobs(factory, "series_knowledge_agent", ep2["episode_id"])

    k2 = client.get(f"/api/series/{series_id}/knowledge").json()
    assert k2["bible_version"] == 2
    prop2 = client.get(f"/api/episodes/{ep2['episode_id']}/knowledge-proposals").json()["proposals"][0]
    assert prop2["base_bible_version_id"] == k2["bible_version_id"]
    r = client.post(
        f"/api/episodes/{ep2['episode_id']}/knowledge-proposals/{prop2['proposal_id']}/confirm",
        json={"expected_bible_version_id": k2["bible_version_id"]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["bible_version"] == 3

    a2 = client.get(f"/api/episodes/{ep2['episode_id']}/analysis").json()
    r = client.post(
        f"/api/episodes/{ep2['episode_id']}/scripts/"
        f"{a2['analysis']['series_script_version_id']}/confirm",
        json={"expected_series_state_version": a2["series_state_version"]},
    )
    assert r.status_code == 200, r.text

    # ---- 第 3 集：第 1 集视频失败仍在，第 3 集照常提交与分析
    ep3 = _submit(client, series_id, 3, EP3_SCRIPT)
    r = client.post(f"/api/episodes/{ep3['episode_id']}/analysis", json={})
    assert r.status_code == 202, r.text
    _run_jobs(factory, "series_narrative_agent", ep3["episode_id"])
    _run_jobs(factory, "series_knowledge_agent", ep3["episode_id"])

    k3 = client.get(f"/api/series/{series_id}/knowledge").json()
    prop3 = client.get(f"/api/episodes/{ep3['episode_id']}/knowledge-proposals").json()["proposals"][0]
    r = client.post(
        f"/api/episodes/{ep3['episode_id']}/knowledge-proposals/{prop3['proposal_id']}/confirm",
        json={"expected_bible_version_id": k3["bible_version_id"]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["bible_version"] == 4

    a3 = client.get(f"/api/episodes/{ep3['episode_id']}/analysis").json()
    r = client.post(
        f"/api/episodes/{ep3['episode_id']}/scripts/"
        f"{a3['analysis']['series_script_version_id']}/confirm",
        json={"expected_series_state_version": a3["series_state_version"]},
    )
    assert r.status_code == 200, r.text

    # ---- 终态：三集剧情全部确认，Bible 迭代到 v4，制作失败不影响剧情维度
    summary = client.get(f"/api/series/{series_id}/workspace-summary").json()
    assert len(summary["episodes"]) == 3
    assert summary["episode_counts"]["narrative_confirmed"] == 3
    assert summary["episode_counts"]["production_failed"] == 1
    assert summary["knowledge"]["bible_version"] == 4
    assert summary["knowledge"]["character_count"] == 3  # 林夜 / 陌生人 / 老周


# ---------------------------------------------- Phase 6：资产映射与生产衔接


def _make_asset(factory, project_id: str, name: str, asset_type: str, version: int = 1) -> str:
    from app.models import Asset

    db = factory()
    try:
        row = Asset(
            project_id=project_id,
            asset_type=asset_type,
            name=name,
            version=version,
            validity="current",
        )
        db.add(row)
        db.commit()
        return row.id
    finally:
        db.close()


def test_asset_sync_registers_project_assets(env):
    """Phase 6-1：本集 Project 自有资产登记为系列资产 + 本集使用记录。"""
    client, factory = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, EP1_SCRIPT)
    project_id = ep1["project_id"]

    _make_asset(factory, project_id, "林夜", "character")
    _make_asset(factory, project_id, "老城巷口", "scene")
    _make_asset(factory, project_id, "铜哨", "prop")
    # 镜头级产物不跨集共享
    _make_asset(factory, project_id, "shot_001_keyframe", "keyframe")

    r = client.post(f"/api/episodes/{ep1['episode_id']}/assets/sync")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["registered_series_assets"] == 3
    assert body["registered_episode_refs"] == 3
    assert body["skipped"] == 1
    assert body["total_project_assets"] == 4

    # 幂等：再同步一次不新增
    r = client.post(f"/api/episodes/{ep1['episode_id']}/assets/sync")
    assert r.json()["registered_series_assets"] == 0
    assert r.json()["registered_episode_refs"] == 0


def test_asset_sync_never_merges_by_name(env):
    """同名资产不自动合并：两个 Project 各有「林夜」，系列里是两个独立资产。"""
    client, factory = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, EP1_SCRIPT)
    ep2 = _submit(client, series_id, 2, EP2_SCRIPT)

    a1 = _make_asset(factory, ep1["project_id"], "林夜", "character")
    a2 = _make_asset(factory, ep2["project_id"], "林夜", "character")
    assert a1 != a2

    client.post(f"/api/episodes/{ep1['episode_id']}/assets/sync")
    client.post(f"/api/episodes/{ep2['episode_id']}/assets/sync")

    r = client.get(f"/api/series/{series_id}/assets")
    assert r.status_code == 200, r.text
    lin_ye = [a for a in r.json() if a["asset_name"] == "林夜"]
    # 两个不同 asset_id 都在系列里，没有被并成一个
    assert len({a["asset_id"] for a in lin_ye}) == 2


def test_asset_candidates_then_manual_bind(env):
    """Phase 6-2：候选只提示，必须人工确认 asset_id 才绑定。"""
    client, factory = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, EP1_SCRIPT)
    ep2 = _submit(client, series_id, 2, EP2_SCRIPT)

    # 第 1 集产出「林夜」，登记进系列
    lin_ye = _make_asset(factory, ep1["project_id"], "林夜", "character")
    client.post(f"/api/episodes/{ep1['episode_id']}/assets/sync")

    # 第 2 集分析后出现同名实体 → 只给候选，不自动绑定
    client.post(f"/api/episodes/{ep2['episode_id']}/analysis", json={})
    _run_jobs(factory, "series_narrative_agent", ep2["episode_id"])

    r = client.get(f"/api/episodes/{ep2['episode_id']}/assets/candidates")
    assert r.status_code == 200, r.text
    body = r.json()
    assert "林夜" in body["candidates"]
    assert body["candidates"]["林夜"][0]["asset_id"] == lin_ye
    assert body["candidates"]["林夜"][0]["requires_manual_confirm"] is True
    assert "林夜" in body["unresolved"]
    assert "林夜" not in body["bound_names"]

    # 人工确认绑定
    r = client.post(
        f"/api/episodes/{ep2['episode_id']}/assets/bind",
        json={"asset_id": lin_ye, "usage_type": "character", "is_required": True},
    )
    assert r.status_code == 200, r.text
    assert r.json()["asset_id"] == lin_ye

    r = client.get(f"/api/episodes/{ep2['episode_id']}/assets/candidates")
    assert "林夜" in r.json()["bound_names"]
    assert "林夜" not in r.json()["unresolved"]

    # 撤销人工绑定
    r = client.delete(f"/api/episodes/{ep2['episode_id']}/assets/{lin_ye}")
    assert r.status_code == 200, r.text
    assert r.json()["removed"] == 1

    r = client.get(f"/api/episodes/{ep2['episode_id']}/assets/candidates")
    assert "林夜" not in r.json()["bound_names"]


def test_asset_sync_does_not_touch_narrative_status(env):
    """Phase 6 纪律：资产同步只动生产维度，绝不改剧情/知识状态与 state_version。"""
    client, factory = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, EP1_SCRIPT)
    _make_asset(factory, ep1["project_id"], "林夜", "character")

    before = client.get(f"/api/episodes/{ep1['episode_id']}/analysis").json()
    client.post(f"/api/episodes/{ep1['episode_id']}/assets/sync")
    after = client.get(f"/api/episodes/{ep1['episode_id']}/analysis").json()

    assert after["episode"]["narrative_status"] == before["episode"]["narrative_status"]
    assert after["episode"]["knowledge_status"] == before["episode"]["knowledge_status"]
    assert after["episode"]["script_status"] == before["episode"]["script_status"]
    assert after["series_state_version"] == before["series_state_version"]


def test_production_progress_reports_real_counts(env):
    """Phase 6-5：生产进度为真实查询，无镜头时 video_ratio 为 None 而非 0。"""
    client, factory = env
    series_id = _create_series(client)
    ep1 = _submit(client, series_id, 1, EP1_SCRIPT)

    r = client.get(f"/api/series/{series_id}/production-progress")
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["episodes"]) == 1
    ep = body["episodes"][0]
    assert ep["production_status"] == "not_started"
    assert ep["shot_total"] == 0
    assert ep["video_ratio"] is None  # 不是 0，不冒充「0% 进度」
    assert ep["asset_count"] == 0
