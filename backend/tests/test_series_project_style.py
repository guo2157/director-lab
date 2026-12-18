"""剧集工作空间继承系列画幅比与题材/整体风格。

断点背景：提示词编译只读 Project.settings 的 style_config，系列级 genre/style
若不在 ensure_project 建集时写入，资产图/分镜图/视频提示词会回落默认风格。
"""
from datetime import datetime

import pytest
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.models import Base, Series, SeriesEpisode
from app.models import ids
from app.services import style_config as style_config_svc
from app.services.series import continue_service


@pytest.fixture()
def factory(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'style.db'}")
    Base.metadata.create_all(engine)
    f = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    yield f
    engine.dispose()


def _make_series(db, *, genre=None, style=None, aspect_ratio="16:9") -> Series:
    now = datetime(2026, 12, 17)
    s = Series(
        id=ids.series_id(), name="风格继承测试", language="zh-CN", status="active",
        mainline_id="main", state_version=1, asset_library_version=1,
        genre=genre, style=style, aspect_ratio=aspect_ratio,
        created_at=now, updated_at=now,
    )
    db.add(s)
    db.flush()
    return s


def _make_episode(db, series: Series) -> SeriesEpisode:
    now = datetime(2026, 12, 17)
    ep = SeriesEpisode(
        id=ids.series_episode_id(), series_id=series.id, episode_number=1,
        title="第1集", script_status="draft", production_status="not_started",
        continuity_status="not_checked", mainline_id="main",
        created_at=now, updated_at=now,
    )
    db.add(ep)
    db.flush()
    return ep


def test_ensure_project_inherits_series_style(factory):
    style_key, style_meta = next(iter(style_config_svc.VISUAL_STYLES.items()))
    style_label = style_meta["label"]

    db = factory()
    s = _make_series(db, genre="都市逆袭", style=style_label, aspect_ratio="9:16")
    ep = _make_episode(db, s)
    project = continue_service.ensure_project(db, s, ep)
    db.commit()

    assert project.aspect_ratio == "9:16"
    settings = project.settings
    assert settings["genre_tags"] == ["都市逆袭"]
    # 系列存的是展示名，落库须映射为内部值
    assert settings["visual_style"] == style_key
    assert settings["style_config_version"] == style_config_svc.STYLE_CONFIG_VERSION
    db.close()


def test_ensure_project_defaults_when_series_style_empty(factory):
    db = factory()
    s = _make_series(db)
    ep = _make_episode(db, s)
    project = continue_service.ensure_project(db, s, ep)
    db.commit()

    assert project.aspect_ratio == "16:9"
    assert project.settings["genre_tags"] == []
    assert project.settings["visual_style"] == style_config_svc.DEFAULT_VISUAL_STYLE
    db.close()


def test_ensure_project_reuses_existing_without_overwrite(factory):
    db = factory()
    s = _make_series(db, genre="都市逆袭")
    ep = _make_episode(db, s)
    first = continue_service.ensure_project(db, s, ep)
    db.commit()
    # 已有工作空间后修改系列字段，复用旧 Project，绝不回写覆盖
    s.genre = "玄幻修真"
    second = continue_service.ensure_project(db, s, ep)
    db.commit()

    assert second.id == first.id
    assert second.settings["genre_tags"] == ["都市逆袭"]
    db.close()
