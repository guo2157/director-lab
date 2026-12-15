"""超长单集剧本的预检与自动拆分测试。

覆盖用户实际会遇到的三个问题：
1. 保存前就能知道「这一集模型读不下」，而不是保存后分析静默失败；
2. 超预算时用户可以选择拆成多集，拆分不改写原文、不覆盖已有剧集；
3. 预算足够时预检不能误拦，正常单集仍然一次保存 + 一次分析。

阈值口径：判定依据是 token 估算 vs `input_budget`（窗口 × 输入占比），
不是字数；字数只用于提示文案。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.main import app
from app.models import Base, SeriesEpisode, SeriesScriptSplit, SeriesScriptVersion


class _TightSettings:
    """预算极小：任何像样的剧本都超限，且拆分后仍能验证边界。"""

    llm_context_window_tokens = 2000
    llm_input_budget_ratio = 1.0
    llm_cjk_token_factor = 1.2
    llm_other_token_factor = 0.3


class _RoomSettings:
    llm_context_window_tokens = 1_000_000
    llm_input_budget_ratio = 0.6
    llm_cjk_token_factor = 1.2
    llm_other_token_factor = 0.3


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'split.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)

    client = TestClient(app)
    yield client, factory
    engine.dispose()


def _series(client: TestClient, name: str = "拆分测试剧") -> str:
    r = client.post("/api/series", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _long_script(scenes: int = 24, chars_per_scene: int = 220) -> str:
    """按场次边界拼出一集超长正文（有明确的段落边界，可被安全切开）。"""
    blocks = []
    for i in range(1, scenes + 1):
        body = "林昭走进第 %d 个场景，环顾四周，确认没有其他人。" % i
        body += "他说：" + "话" * chars_per_scene
        blocks.append(f"场景{i} 内景 走廊 夜\n{body}")
    return "\n\n".join(blocks)


def test_precheck_flags_over_budget_without_writing(env, monkeypatch):
    """超预算：预检返回不可行 + 拆分方案，且不建任何剧集/版本。"""
    client, factory = env
    monkeypatch.setattr(
        "app.services.series.script_submission_service._settings",
        lambda: _TightSettings(),
    )
    sid = _series(client)
    text = _long_script()

    r = client.post(f"/api/series/{sid}/scripts/precheck", json={"content": text})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["estimated_tokens"] > body["budget"]
    assert body["needs_split"] is True
    assert body["segment_count"] >= 2
    assert body["start_episode_number"] == 1
    assert body["end_episode_number"] == body["start_episode_number"] + body["segment_count"] - 1
    # 每段都必须落在预算内，否则「可拆分」就是假承诺
    assert all(seg["estimated_tokens"] <= body["budget"] for seg in body["segments"])
    assert body["can_auto_split"] is True

    db = factory()
    try:
        assert db.query(SeriesEpisode).count() == 0
        assert db.query(SeriesScriptVersion).count() == 0
    finally:
        db.close()


def test_precheck_passes_short_script(env, monkeypatch):
    """对照组：预算充足时预检放行，不诱导用户拆分。"""
    client, _ = env
    monkeypatch.setattr(
        "app.services.series.script_submission_service._settings",
        lambda: _RoomSettings(),
    )
    sid = _series(client)

    r = client.post(
        f"/api/series/{sid}/scripts/precheck",
        json={"content": "第1集 开场\n林昭：走吧。"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["needs_split"] is False
    assert body["segment_count"] == 0


def test_split_submit_creates_consecutive_episodes_with_original_text(env, monkeypatch):
    """拆分落库：集号连续、正文拼接后与原文一致（不改写一个字）。"""
    client, factory = env
    monkeypatch.setattr(
        "app.services.series.script_submission_service._settings",
        lambda: _TightSettings(),
    )
    sid = _series(client)
    text = _long_script()

    plan = client.post(f"/api/series/{sid}/scripts/precheck", json={"content": text}).json()
    r = client.post(
        f"/api/series/{sid}/scripts/split-submit",
        json={"content": text, "segment_count": plan["segment_count"]},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["segment_count"] == plan["segment_count"]
    assert body["split_id"]

    numbers = [ep["episode_number"] for ep in body["episodes"]]
    assert numbers == list(range(1, len(numbers) + 1))
    assert body["first_episode_id"] == body["episodes"][0]["episode_id"]

    db = factory()
    try:
        rows = (
            db.query(SeriesScriptVersion)
            .order_by(SeriesScriptVersion.version.asc())
            .all()
        )
        joined = "".join(row.content for row in rows)
        # 切分只在空白处断开：去掉所有空白后必须完全一致
        assert "".join(joined.split()) == "".join(text.split())
        # 每个版本都映射到同 hash 的项目版本
        assert all(row.project_script_version_id for row in rows)
        assert all(row.analysis_status == "not_analyzed" for row in rows)

        # 溯源：批次原样保存整段原文，各集按段号对位
        batch = db.query(SeriesScriptSplit).filter(SeriesScriptSplit.id == body["split_id"]).one()
        assert batch.source_text == text
        assert batch.source_chars == len(text)
        assert batch.segment_count == plan["segment_count"]
        episodes = (
            db.query(SeriesEpisode)
            .filter(SeriesEpisode.split_id == body["split_id"])
            .order_by(SeriesEpisode.split_index.asc())
            .all()
        )
        assert [e.split_index for e in episodes] == list(range(1, plan["segment_count"] + 1))
        assert [e.episode_number for e in episodes] == numbers
    finally:
        db.close()


def test_split_detail_returns_original_text_and_mapping(env, monkeypatch):
    """溯源接口：能取回整段原文与各集对应关系。"""
    client, _ = env
    monkeypatch.setattr(
        "app.services.series.script_submission_service._settings",
        lambda: _TightSettings(),
    )
    sid = _series(client)
    text = _long_script()

    plan = client.post(f"/api/series/{sid}/scripts/precheck", json={"content": text}).json()
    submitted = client.post(
        f"/api/series/{sid}/scripts/split-submit",
        json={"content": text, "segment_count": plan["segment_count"]},
    ).json()

    r = client.get(f"/api/series/{sid}/scripts/splits/{submitted['split_id']}")
    assert r.status_code == 200, r.text
    detail = r.json()
    assert detail["source_text"] == text
    assert detail["segment_count"] == plan["segment_count"]
    assert [e["split_index"] for e in detail["episodes"]] == list(
        range(1, plan["segment_count"] + 1)
    )

    # 其他系列不得读到该批次
    other = _series(client, "另一个系列")
    r = client.get(f"/api/series/{other}/scripts/splits/{submitted['split_id']}")
    assert r.status_code == 409, r.text


def test_split_submit_refuses_when_later_episodes_exist(env, monkeypatch):
    """手动指定起点集号且其后已有剧集：拒绝拆分，绝不覆盖已有剧集。"""
    client, factory = env
    monkeypatch.setattr(
        "app.services.series.script_submission_service._settings",
        lambda: _TightSettings(),
    )
    sid = _series(client)
    r = client.post(f"/api/series/{sid}/episodes", json={"episode_number": 2})
    assert r.status_code == 201, r.text

    text = _long_script()
    # 用户手动把起点定在第 1 集：拆分区间会撞上已存在的第 2 集
    plan = client.post(
        f"/api/series/{sid}/scripts/precheck",
        json={"content": text, "episode_number": 1},
    ).json()
    assert plan["can_auto_split"] is False
    assert plan["blockers"]

    r = client.post(
        f"/api/series/{sid}/scripts/split-submit",
        json={"content": text, "episode_number": 1, "segment_count": plan["segment_count"]},
    )
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "series_script_split_conflict"

    db = factory()
    try:
        assert db.query(SeriesEpisode).count() == 1
        assert db.query(SeriesScriptVersion).count() == 0
    finally:
        db.close()


def test_split_count_too_small_reports_remaining_over_budget(env, monkeypatch):
    """用户指定的集数不够时如实报错，不偷偷多拆或硬塞超长段。"""
    client, _ = env
    monkeypatch.setattr(
        "app.services.series.script_submission_service._settings",
        lambda: _TightSettings(),
    )
    sid = _series(client)
    text = _long_script()

    r = client.post(
        f"/api/series/{sid}/scripts/precheck",
        json={"content": text, "segment_count": 2},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is False
    assert body["can_auto_split"] is False
    assert "token" in body["message"]


def test_split_into_existing_empty_episode_reuses_it(env, monkeypatch):
    """给已存在的空剧集补超预算剧本：该集承载第一段，不重复建集、不误判冲突。"""
    client, factory = env
    monkeypatch.setattr(
        "app.services.series.script_submission_service._settings",
        lambda: _TightSettings(),
    )
    sid = _series(client)
    ep = client.post(f"/api/series/{sid}/episodes", json={"episode_number": 1}).json()
    text = _long_script()

    plan = client.post(
        f"/api/series/{sid}/scripts/precheck",
        json={"content": text, "episode_id": ep["id"]},
    ).json()
    assert plan["start_episode_number"] == 1
    assert plan["blockers"] == []
    assert plan["can_auto_split"] is True

    r = client.post(
        f"/api/series/{sid}/scripts/split-submit",
        json={
            "content": text,
            "episode_id": ep["id"],
            "segment_count": plan["segment_count"],
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["episodes"][0]["episode_id"] == ep["id"]
    assert body["segment_count"] == plan["segment_count"]

    db = factory()
    try:
        numbers = [
            row.episode_number
            for row in db.query(SeriesEpisode)
            .filter(SeriesEpisode.series_id == sid)
            .order_by(SeriesEpisode.episode_number.asc())
            .all()
        ]
        assert numbers == list(range(1, plan["segment_count"] + 1))
    finally:
        db.close()
