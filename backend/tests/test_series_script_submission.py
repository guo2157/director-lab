"""用户逐集剧本提交测试（V3）。

覆盖：
- 提交后系列版本与 Project 版本同文同 hash，映射列已填
- 首次提交自动建立该集真实 Project（不造空 Project）
- 同一 client_request_id 重复提交返回同一结果，不重复建版本/Project
- 新版本到达时旧版本分析状态置 stale，正文不被覆盖
- 正文为空 / 超长 / 归档系列返回确定性 4xx
- assert_mapping_consistent 在 hash 或正文不一致时拒绝
"""
import hashlib

import pytest
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.models import (
    Base,
    Project,
    ScriptVersion,
    Series,
    SeriesEpisode,
    SeriesScriptVersion,
)
from app.schemas.series import EpisodeCreate, SeriesCreate
from app.services.series import (
    episode_service,
    script_submission_service,
    series_service,
)


@pytest.fixture()
def db(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'submission.db'}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    yield session
    session.close()
    engine.dispose()


def _new_series(db, name="逐集提交系列") -> Series:
    return series_service.create_series(db, SeriesCreate(name=name))


def _new_episode(db, series: Series, number: int = 1) -> SeriesEpisode:
    return episode_service.create_episode(
        db, series.id, EpisodeCreate(episode_number=number, title=f"第{number}集")
    )


SCRIPT_TEXT = "场景一：雨夜的巷口。林夜把伞递给陌生人。\n场景二：钟楼下。陌生人消失。"


def test_submit_writes_both_versions_with_same_hash(db):
    series = _new_series(db)
    ep = _new_episode(db, series)

    payload = script_submission_service.submit_user_script(
        db, series=series, episode=ep, content=SCRIPT_TEXT, title="雨夜"
    )

    assert payload["reused"] is False
    assert payload["content_hash"] == hashlib.sha256(SCRIPT_TEXT.encode("utf-8")).hexdigest()
    assert payload["project_content_hash"] == payload["content_hash"]

    row = db.get(SeriesScriptVersion, payload["series_script_version_id"])
    assert row.content == SCRIPT_TEXT
    assert row.source_kind == "user_provided"
    assert row.analysis_status == "not_analyzed"
    assert row.project_script_version_id == payload["project_script_version_id"]

    project_version = db.get(ScriptVersion, row.project_script_version_id)
    assert project_version.content_snapshot == SCRIPT_TEXT
    assert project_version.content_hash == row.content_hash

    db.refresh(ep)
    assert ep.project_id == payload["project_id"]
    assert ep.project_episode_no == 1
    assert ep.latest_received_script_version_id == row.id
    assert ep.narrative_status == "received"
    assert ep.title == "雨夜"


def test_first_submit_creates_real_project(db):
    series = _new_series(db)
    ep = _new_episode(db, series)
    assert ep.project_id is None

    payload = script_submission_service.submit_user_script(
        db, series=series, episode=ep, content=SCRIPT_TEXT
    )

    project = db.get(Project, payload["project_id"])
    assert project is not None
    assert project.deleted_at is None
    assert project.name.startswith(series.name)
    # 生产项目必须有审核策略，继承新项目默认值
    assert project.settings


def test_existing_project_is_reused_not_rebuilt(db):
    series = _new_series(db)
    ep = _new_episode(db, series)
    first = script_submission_service.submit_user_script(
        db, series=series, episode=ep, content=SCRIPT_TEXT
    )
    second = script_submission_service.submit_user_script(
        db, series=series, episode=ep, content=SCRIPT_TEXT + "\n场景三：破晓。"
    )
    assert second["project_id"] == first["project_id"]
    assert db.query(Project).count() == 1


def test_client_request_id_is_idempotent(db):
    series = _new_series(db)
    ep = _new_episode(db, series)

    first = script_submission_service.submit_user_script(
        db, series=series, episode=ep, content=SCRIPT_TEXT, client_request_id="req-1"
    )
    second = script_submission_service.submit_user_script(
        db, series=series, episode=ep, content=SCRIPT_TEXT, client_request_id="req-1"
    )

    assert second["reused"] is True
    assert second["series_script_version_id"] == first["series_script_version_id"]
    assert db.query(SeriesScriptVersion).count() == 1
    assert db.query(ScriptVersion).count() == 1


def test_new_version_marks_previous_analysis_stale(db):
    series = _new_series(db)
    ep = _new_episode(db, series)

    first = script_submission_service.submit_user_script(
        db, series=series, episode=ep, content=SCRIPT_TEXT
    )
    first_row = db.get(SeriesScriptVersion, first["series_script_version_id"])
    first_row.analysis_status = "review"
    db.commit()

    second = script_submission_service.submit_user_script(
        db, series=series, episode=ep, content=SCRIPT_TEXT + "\n场景三：破晓。"
    )

    db.refresh(first_row)
    assert first_row.analysis_status == "stale"
    # 历史正文不被覆盖
    assert first_row.content == SCRIPT_TEXT

    second_row = db.get(SeriesScriptVersion, second["series_script_version_id"])
    assert second_row.version == first_row.version + 1
    assert second_row.analysis_status == "not_analyzed"


def test_empty_content_rejected(db):
    series = _new_series(db)
    ep = _new_episode(db, series)
    with pytest.raises(Exception) as exc:
        script_submission_service.submit_user_script(
            db, series=series, episode=ep, content="   \n  "
        )
    assert "series_script_empty" in str(getattr(exc.value, "detail", exc.value))


def test_too_long_content_rejected(db):
    series = _new_series(db)
    ep = _new_episode(db, series)
    too_long = "字" * (script_submission_service.MAX_SCRIPT_CHARS + 1)
    with pytest.raises(Exception) as exc:
        script_submission_service.submit_user_script(
            db, series=series, episode=ep, content=too_long
        )
    assert "series_script_too_long" in str(getattr(exc.value, "detail", exc.value))


def test_archived_series_rejected(db):
    series = _new_series(db)
    ep = _new_episode(db, series)
    series_service.archive_series(db, series.id)
    db.refresh(series)
    with pytest.raises(Exception) as exc:
        script_submission_service.submit_user_script(
            db, series=series, episode=ep, content=SCRIPT_TEXT
        )
    assert "series_archived" in str(getattr(exc.value, "detail", exc.value))


def test_mapping_consistency_detects_hash_drift(db):
    series = _new_series(db)
    ep = _new_episode(db, series)
    payload = script_submission_service.submit_user_script(
        db, series=series, episode=ep, content=SCRIPT_TEXT
    )
    row = db.get(SeriesScriptVersion, payload["series_script_version_id"])

    # 正常情况通过
    script_submission_service.assert_mapping_consistent(db, row)

    # 项目层正文被外部改写 → 必须拒绝
    project_version = db.get(ScriptVersion, row.project_script_version_id)
    project_version.content_snapshot = "被改写的正文"
    project_version.content_hash = hashlib.sha256("被改写的正文".encode("utf-8")).hexdigest()
    db.commit()
    with pytest.raises(Exception) as exc:
        script_submission_service.assert_mapping_consistent(db, row)
    assert "series_script_hash_mismatch" in str(getattr(exc.value, "detail", exc.value))


def test_unmapped_legacy_version_rejected(db):
    """历史版本没有映射：解析前置校验必须拒绝，而不是猜一个版本。"""
    series = _new_series(db)
    ep = _new_episode(db, series)
    legacy = SeriesScriptVersion(
        id="ssv_legacy00001",
        episode_id=ep.id,
        version=1,
        content="历史续写正文",
        status="draft",
        created_at=__import__("datetime").datetime.now().replace(microsecond=0),
        created_by="episode_writing_agent",
        source_kind="legacy_ai_generated",
    )
    db.add(legacy)
    db.commit()
    with pytest.raises(Exception) as exc:
        script_submission_service.assert_mapping_consistent(db, legacy)
    assert "series_script_hash_mismatch" in str(getattr(exc.value, "detail", exc.value))
