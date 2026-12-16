"""P4 上下文预算测试：预算口径、裁剪顺序、原文与 H3 约束永不裁剪。"""
from datetime import datetime
from types import SimpleNamespace

from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.models import Base, Series, SeriesAsset, SeriesEpisode
from app.services.series import context_budget as cb


def _settings(**over):
    base = dict(
        llm_context_window_tokens=8000,
        llm_input_budget_ratio=0.6,
        llm_cjk_token_factor=1.2,
        llm_other_token_factor=0.3,
        llm_max_tokens=1000,
        llm_model="test-model",
        llm_base_url="",
        llm_api_key="",
    )
    base.update(over)
    return SimpleNamespace(**base)


def test_effective_input_budget_uses_model_capability_min_and_reserves(monkeypatch):
    from app.integrations.model_capability import ModelCapability

    settings = _settings(llm_base_url="http://llm.local", llm_api_key="k")
    monkeypatch.setattr(
        cb, "fetch_capability", lambda *a, **k: ModelCapability(model="m", max_input_tokens=2000)
    )
    budget = cb.effective_input_budget(settings, "m", system_prompt="系统提示" * 50)
    # min(2000, 8000) * 0.6 = 1200; 输出预留 min(1000, 300)=300；再扣系统提示
    assert 0 < budget < 1200 - 300 + 1
    assert budget <= 900

    # 探测失败回落配置窗口：8000*0.6 - 1000? 输出预留 min(1000, 1200)=1000
    monkeypatch.setattr(cb, "fetch_capability", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    fallback = cb.effective_input_budget(settings, "m")
    assert fallback == int(8000 * 0.6) - min(1000, int(8000 * 0.15))


def test_assemble_masks_quoted_entities_and_keeps_chapter(monkeypatch):
    engine = make_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = factory()
    try:
        now = datetime(2026, 12, 1)
        s = Series(id="s1", name="测试", language="zh-CN", status="active", mainline_id="main",
                   state_version=1, asset_library_version=1, book_summary="全书梗概正文。",
                   target_episode_seconds=120, target_shots_min=20, target_shots_max=30,
                   created_at=now, updated_at=now)
        db.add(s)
        db.add(SeriesEpisode(id="e1", series_id="s1", episode_number=1, title="一",
                             chapter_title="第一章", chapter_text="林动在屋里。有人喊“苏婉来了”。",
                             chapter_hash="h1", source_kind="import", content_kind="novel",
                             generation_status="confirmed", generation_round=0, is_stale=False,
                             script_status="draft", production_status="not_started",
                             continuity_status="not_checked", narrative_status="not_submitted",
                             knowledge_status="knowledge_not_started", mainline_id="main",
                             created_at=now, updated_at=now))
        db.add(SeriesAsset(id="sa1", series_id="s1", asset_id=None, created_at=now,
                           asset_type="character", canonical_name="林动", aliases=[],
                           appearance="黑衣少年", lifecycle_status="active", entity_status="confirmed",
                           source_chapters=[1]))
        db.add(SeriesAsset(id="sa2", series_id="s1", asset_id=None, created_at=now,
                           asset_type="character", canonical_name="苏婉", aliases=[],
                           appearance="白衣女子", lifecycle_status="active", entity_status="confirmed",
                           source_chapters=[1]))
        db.commit()
        ep = db.get(SeriesEpisode, "e1")
        settings = _settings()
        # 预算充足：不裁剪
        monkeypatch.setattr(cb, "effective_input_budget", lambda *a, **k: 100000)
        parts, report = cb.assemble_chapter_context(db, ep, settings=settings)
        assert parts["chapter_text"] == ep.chapter_text
        assert "林动" in parts["entities"]
        # 苏婉只出现在引号内台词，不应命中
        assert "苏婉" not in parts["entities"]
        assert parts["h3_constraints"] == cb.H3_CONSTRAINTS
        assert report["trims"] == []
        assert report["over_budget"] is False
        assert "每集目标时长：120 秒" in parts["targets"]
    finally:
        db.close()
        engine.dispose()


def test_trim_order_and_chapter_never_trimmed(monkeypatch):
    engine = make_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = factory()
    try:
        now = datetime(2026, 12, 1)
        s = Series(id="s1", name="测试", language="zh-CN", status="active", mainline_id="main",
                   state_version=1, asset_library_version=1,
                   book_summary="全书梗概第一句。第二句很长很长的内容。",
                   created_at=now, updated_at=now)
        db.add(s)
        for i in range(1, 8):
            db.add(SeriesEpisode(
                id=f"e{i}", series_id="s1", episode_number=i, title=f"第{i}章",
                chapter_title=f"第{i}章",
                chapter_text=f"第{i}章正文，林动出场。" if i == 7 else f"第{i}章正文。",
                chapter_summary=f"第{i}章摘要第一句。第二句细节很多。" if i < 7 else "",
                chapter_hash=f"h{i}", source_kind="import", content_kind="novel",
                generation_status="confirmed", generation_round=0, is_stale=False,
                script_status="draft", production_status="not_started",
                continuity_status="not_checked", narrative_status="not_submitted",
                knowledge_status="knowledge_not_started", mainline_id="main",
                created_at=now, updated_at=now,
            ))
        db.add(SeriesAsset(id="sa1", series_id="s1", asset_id=None, created_at=now,
                           asset_type="character", canonical_name="林动", aliases=["小动"],
                           appearance="黑衣少年，眉目清秀", lifecycle_status="active",
                           entity_status="confirmed", source_chapters=[7]))
        db.commit()
        ep = db.get(SeriesEpisode, "e7")
        settings = _settings()
        # 极小预算：触发全部裁剪步骤
        monkeypatch.setattr(cb, "effective_input_budget", lambda *a, **k: 1)
        parts, report = cb.assemble_chapter_context(db, ep, settings=settings)
        steps = [t["step"] for t in report["trims"]]
        assert steps, "应发生裁剪"
        # 裁剪顺序：distant → entity_non_appearance → low_frequency → recent sentence → book compress
        order = [
            "distant_summary",
            "entity_non_appearance",
            "low_frequency_entity_name_only",
            "recent_summary_sentence",
            "book_summary_compress",
        ]
        positions = [order.index(s) for s in steps]
        assert positions == sorted(positions)
        assert "distant_summary" in steps and "book_summary_compress" in steps
        # 本章原文与 H3 约束永不裁剪
        assert "chapter_text" not in steps and "h3_constraints" not in steps
        assert parts["chapter_text"] == ep.chapter_text
        assert parts["h3_constraints"] == cb.H3_CONSTRAINTS
        assert report["over_budget"] is True
        assert report["suggested_segments"] >= 2
    finally:
        db.close()
        engine.dispose()
