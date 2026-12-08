"""MC2b：短剧「下一步」按钮（计划 §7.5 / D12）。

覆盖范围：
- 按钮数据：action / project_id / expected_stage / label / executable，分镜阶段带数量与耗时；
- expected_stage 防重复点击：阶段不一致时只刷新按钮、不执行；
- 阶段映射：compose 仍走审批（只建确认卡，不直接建任务）；estimate 等无动作阶段给指引；
- 批量阶段复用对话内直生成口径（资产 / 分镜）；
- Runtime 开关打开与关闭时结果一致（按钮不打开 Runtime）；
- 端点：action=next_step 允许空 content 直达；无 action 的空 content 仍 422。
"""
from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app

    engine = db_mod.make_engine(f"sqlite:///{tmp_path / 'next_step.db'}")
    from app.models import Base

    Base.metadata.create_all(engine)
    monkeypatch.setattr(db_mod, 'engine', engine)
    monkeypatch.setattr(
        db_mod,
        'SessionLocal',
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    clear_settings_cache()
    yield TestClient(app)
    clear_settings_cache()


@pytest.fixture()
def db(client):
    import app.core.database as db_mod

    session = db_mod.SessionLocal()
    yield session
    session.close()


def _make_project(db, name: str = '下一步项目'):
    from app.models import Project, ids

    now = datetime.now()
    project = Project(
        id=ids.project_id(),
        name=name,
        aspect_ratio='9:16',
        creation_type='script',
        status='active',
        created_at=now,
        updated_at=now,
    )
    db.add(project)
    db.commit()
    return project


def _make_session(client, db, project_id: str | None):
    from app.models import AgentSession

    resp = client.post(
        '/api/agent/sessions',
        json={'title': '下一步会话', 'project_id': project_id},
    )
    assert resp.status_code == 201, resp.text
    return db.get(AgentSession, resp.json()['id'])


@pytest.fixture()
def stage_of(monkeypatch):
    """把项目当前阶段固定为指定值（绕过数据构造）。"""

    def _set(stage: str, shot_total: int = 0, shot_done: int = 0) -> None:
        import app.services.progress as progress_mod

        monkeypatch.setattr(
            progress_mod,
            'derive_progress',
            lambda db, project: (shot_total, shot_done, stage),
        )

    return _set


def _no_batch(*args, **kwargs):
    raise AssertionError('阶段不一致时不应执行批量生成')


class TestNextStepButton:
    def test_未关联项目时没有按钮(self, client, db):
        from app.services.chat.next_step import next_step_button

        session = _make_session(client, db, None)
        assert next_step_button(db, session) is None

    def test_按钮带动作项目与阶段(self, client, db, stage_of):
        from app.services.chat.next_step import next_step_button

        stage_of('characters')
        project = _make_project(db)
        session = _make_session(client, db, project.id)
        button = next_step_button(db, session)
        assert button is not None
        assert button['action'] == 'next_step'
        assert button['project_id'] == project.id
        assert button['expected_stage'] == 'characters'
        assert button['label'] == '生成资产图'
        assert button['executable'] is True

    def test_分镜阶段带数量与预计耗时(self, client, db, stage_of):
        from app.services.chat.next_step import next_step_button

        stage_of('keyframes', shot_total=10, shot_done=2)
        project = _make_project(db)
        session = _make_session(client, db, project.id)
        button = next_step_button(db, session)
        assert button is not None
        assert button['count'] == 8
        assert button['eta_minutes'] >= 1

    def test_无动作阶段的按钮不可执行(self, client, db, stage_of):
        from app.services.chat.next_step import next_step_button

        stage_of('estimate')
        project = _make_project(db)
        session = _make_session(client, db, project.id)
        button = next_step_button(db, session)
        assert button is not None
        assert button['executable'] is False
        assert button['expected_stage'] == 'estimate'


class TestExpectedStageGuard:
    def test_阶段不一致时只刷新按钮(self, client, db, stage_of, monkeypatch):
        import app.api.v1.agent as agent_mod
        from app.services.chat.next_step import handle_next_step

        stage_of('characters')
        project = _make_project(db)
        session = _make_session(client, db, project.id)
        monkeypatch.setattr(agent_mod, '_try_batch_generate_assets', _no_batch)
        result = handle_next_step(
            db, session, session.id, expected_stage='scenes', project_id=project.id
        )
        assert result.payload['reason'] == 'stage_changed'
        assert result.payload['next_step']['stage'] == 'characters'
        assert '已变化' in result.reply

    def test_项目不一致时不执行(self, client, db, stage_of, monkeypatch):
        import app.api.v1.agent as agent_mod
        from app.services.chat.next_step import handle_next_step

        stage_of('characters')
        project = _make_project(db)
        session = _make_session(client, db, project.id)
        monkeypatch.setattr(agent_mod, '_try_batch_generate_assets', _no_batch)
        result = handle_next_step(
            db, session, session.id, expected_stage='characters', project_id='p_other'
        )
        assert result.payload['reason'] == 'project_mismatch'

    def test_未关联项目时不执行(self, client, db):
        from app.services.chat.next_step import handle_next_step

        session = _make_session(client, db, None)
        result = handle_next_step(db, session, session.id, expected_stage='characters')
        assert result.payload['reason'] == 'no_project'


class TestStageActions:
    def test_资产阶段复用批量资产(self, client, db, stage_of, monkeypatch):
        import app.api.v1.agent as agent_mod
        from app.services.chat.next_step import handle_next_step

        stage_of('characters')
        project = _make_project(db)
        session = _make_session(client, db, project.id)
        calls: list[str] = []

        def _fake(db_, session_, session_id_, text_):
            calls.append(text_)
            return ('已开始生成资产', {'ok': True, 'job_ids': ['j1']})

        monkeypatch.setattr(agent_mod, '_try_batch_generate_assets', _fake)
        result = handle_next_step(
            db, session, session.id, expected_stage='characters', project_id=project.id
        )
        assert result.reply == '已开始生成资产'
        assert result.payload['ok'] is True
        assert calls == ['生成全部资产']
        assert result.payload['next_step'] is not None

    def test_分镜视频阶段传入视频指令(self, client, db, stage_of, monkeypatch):
        import app.api.v1.agent as agent_mod
        from app.services.chat.next_step import handle_next_step

        stage_of('clips', shot_total=3, shot_done=0)
        project = _make_project(db)
        session = _make_session(client, db, project.id)
        calls: list[str] = []

        def _fake(db_, session_, session_id_, text_):
            calls.append(text_)
            return ('已开始生成分镜视频', {'ok': True})

        monkeypatch.setattr(agent_mod, '_try_batch_generate_shots', _fake)
        result = handle_next_step(
            db, session, session.id, expected_stage='clips', project_id=project.id
        )
        assert result.reply == '已开始生成分镜视频'
        assert calls == ['生成全部分镜视频']

    def test_没有可批量目标时提示(self, client, db, stage_of, monkeypatch):
        import app.api.v1.agent as agent_mod
        from app.services.chat.next_step import handle_next_step

        stage_of('keyframes', shot_total=2, shot_done=0)
        project = _make_project(db)
        session = _make_session(client, db, project.id)
        monkeypatch.setattr(agent_mod, '_try_batch_generate_shots', lambda *a, **k: None)
        result = handle_next_step(
            db, session, session.id, expected_stage='keyframes', project_id=project.id
        )
        assert result.payload['reason'] == 'no_targets'

    def test_合成阶段仍然只建审批卡(self, client, db, stage_of):
        from app.models import AgentConfirmation, Job
        from app.services.chat.next_step import handle_next_step

        stage_of('compose', shot_total=2, shot_done=2)
        project = _make_project(db)
        session = _make_session(client, db, project.id)
        result = handle_next_step(
            db, session, session.id, expected_stage='compose', project_id=project.id
        )
        db.commit()
        assert '审批' in result.reply
        assert result.payload.get('confirmation_id')
        assert db.query(AgentConfirmation).count() == 1
        assert db.query(Job).count() == 0

    def test_无动作阶段只给指引(self, client, db, stage_of):
        from app.services.chat.next_step import handle_next_step

        stage_of('estimate')
        project = _make_project(db)
        session = _make_session(client, db, project.id)
        result = handle_next_step(
            db, session, session.id, expected_stage='estimate', project_id=project.id
        )
        assert result.payload['reason'] == 'no_action'
        assert '剧本' in result.reply


class TestRuntimeIndependence:
    def test_开关打开与关闭结果一致(self, client, db, stage_of, monkeypatch):
        import app.api.v1.agent as agent_mod
        import app.core.config as config_mod
        from app.services.chat.next_step import handle_next_step

        stage_of('characters')
        project = _make_project(db)
        session = _make_session(client, db, project.id)
        monkeypatch.setattr(
            agent_mod,
            '_try_batch_generate_assets',
            lambda *a, **k: ('已开始生成资产', {'ok': True}),
        )

        class _Settings:
            def __init__(self, enabled: bool):
                self.agent_runtime_chat_enabled = enabled
                self.agent_media_chat_enabled = False

        results = []
        for enabled in (False, True):
            monkeypatch.setattr(config_mod, 'get_settings', lambda e=enabled: _Settings(e))
            results.append(
                handle_next_step(
                    db, session, session.id, expected_stage='characters', project_id=project.id
                )
            )
        assert results[0].reply == results[1].reply
        assert results[0].payload.get('ok') == results[1].payload.get('ok')


class TestEndpoint:
    def test_空content带动作可直达(self, client, db, stage_of, monkeypatch):
        import app.api.v1.agent as agent_mod

        stage_of('characters')
        project = _make_project(db)
        session = _make_session(client, db, project.id)
        monkeypatch.setattr(
            agent_mod,
            '_try_batch_generate_assets',
            lambda *a, **k: ('已开始生成资产', {'ok': True}),
        )
        resp = client.post(
            f'/api/agent/sessions/{session.id}/chat',
            json={
                'action': 'next_step',
                'project_id': project.id,
                'expected_stage': 'characters',
            },
        )
        assert resp.status_code == 200, resp.text
        payload = (resp.json().get('assistant_message') or {}).get('payload') or {}
        assert payload.get('route_action') == 'next_step'
        assert payload.get('ok') is True
        assert (resp.json().get('assistant_message') or {}).get('content') == '已开始生成资产'

    def test_空content无动作仍然拒绝(self, client, db):
        session = _make_session(client, db, None)
        resp = client.post(
            f'/api/agent/sessions/{session.id}/chat', json={'content': '   '}
        )
        assert resp.status_code == 422, resp.text
