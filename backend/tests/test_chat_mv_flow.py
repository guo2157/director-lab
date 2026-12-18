"""MC5：MV 对话（计划 §7.2）。

覆盖范围：
- 缺音频 → mv_need_audio；
- 上传音频缺歌词/画面风格 → 追问歌词或画面风格；
- 音频加画面风格加歌词 → mv_params 参数确认卡；
- 参数卡通过 → create_task_from_paths(commit=False) 并挂统一任务阶段（MC3 桥接）；
- 历史记录已满 → mv_overwrite 覆盖确认卡；
- 关键帧卡通过 / 取消；
- mv_tool_enabled 关闭 → mv_tool_disabled。

LLM 与 ffmpeg 链路全部替换为确定性假实现，测试不依赖外部服务。
"""
from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app

    # 附件与 MV 临时文件都落在本轮临时目录，避免污染仓库数据
    monkeypatch.setenv('DLAB_MEDIA_DIR', str(tmp_path / 'media'))
    clear_settings_cache()
    engine = db_mod.make_engine(f'sqlite:///{tmp_path / "mv_chat.db"}')
    from app.models import Base

    Base.metadata.create_all(engine)
    monkeypatch.setattr(db_mod, 'engine', engine)
    monkeypatch.setattr(
        db_mod,
        'SessionLocal',
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    yield TestClient(app)
    clear_settings_cache()


@pytest.fixture()
def db(client):
    import app.core.database as db_mod

    session = db_mod.SessionLocal()
    yield session
    session.close()


def _make_session(client, db):
    from app.models import AgentSession

    resp = client.post('/api/agent/sessions', json={'title': 'MV 会话'})
    assert resp.status_code == 201, resp.text
    session = db.get(AgentSession, resp.json()['id'])
    assert session is not None
    return session


def _write_audio_attachment(session_id: str) -> dict:
    """在会话附件目录落一份假音频（探测已桩化，不解析真实内容）。

    路径与后端读取附件时同源（复用 agent._attachment_root），避免
    get_settings 缓存差异导致写入位置与读取位置不一致。
    """
    from app.api.v1 import agent as agent_mod

    root = agent_mod._attachment_root(session_id)
    root.mkdir(parents=True, exist_ok=True)
    file_id = uuid.uuid4().hex + '.mp3'
    (root / file_id).write_bytes(b'ID3' + b'\x00' * 256)
    return {'id': file_id, 'name': '夏夜海边.mp3'}


def _stub_probe(monkeypatch, duration_ms: int = 30000, segments: int = 2):
    import app.services.chat.mv_handler as mh

    monkeypatch.setattr(mh, 'probe_summary', lambda path: (duration_ms, segments))
    return mh


def _pending(db, session_id: str, target_type: str):
    from app.models import AgentConfirmation
    from app.services import review_confirmation as rc

    db.expire_all()
    rows = (
        db.query(AgentConfirmation)
        .filter(
            AgentConfirmation.session_id == session_id,
            AgentConfirmation.target_type == target_type,
            AgentConfirmation.status == rc.STATUS_PENDING,
        )
        .all()
    )
    return rows[-1] if rows else None


class TestCollect:
    def test_缺音频提示上传(self, client, db):
        session = _make_session(client, db)
        resp = client.post(
            f'/api/agent/sessions/{session.id}/chat',
            json={'content': '帮我做个 MV'},
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()['assistant_message']['payload']
        assert payload['route_action'] == 'mv_need_audio'
        assert payload['domain'] == 'mv'
        assert '音频' in resp.json()['assistant_message']['content']

    def test_上传音频缺歌词和风格时追问歌词(self, client, db, monkeypatch):
        _stub_probe(monkeypatch)
        session = _make_session(client, db)
        ref = _write_audio_attachment(session.id)
        resp = client.post(
            f'/api/agent/sessions/{session.id}/chat',
            json={'content': '帮我做个 MV', 'attachments': [ref]},
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()['assistant_message']['payload']
        assert payload['route_action'] == 'mv_need_lyrics'
        assert payload['mv_stage'] == 'collect'
        assert payload['mv_audio']['kind'] == 'upload'
        assert '歌词' in resp.json()['assistant_message']['content']

    def test_音频加歌词和画面风格进入参数卡(self, client, db, monkeypatch):
        _stub_probe(monkeypatch)
        session = _make_session(client, db)
        ref = _write_audio_attachment(session.id)
        resp = client.post(
            f'/api/agent/sessions/{session.id}/chat',
            json={
                'content': '帮我做个 MV，画面风格是夏夜海边的街景，歌词：\n[Verse]\n海风轻轻吹\n[Chorus]\n我们一起走',
                'attachments': [ref],
            },
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()['assistant_message']['payload']
        assert payload['route_action'] == 'mv_params_review'
        assert payload['confirmation']['target_type'] == 'mv_params'
        assert payload['confirmation']['domain'] == 'mv'
        card = _pending(db, session.id, 'mv_params')
        assert card is not None
        assert card.args['params']['theme'] == '夏夜海边的街景'
        assert '海风轻轻吹' in card.args['params']['lyrics']
        assert card.args['params']['segment_count'] == 2

    def test_开关关闭时不生成(self, client, db, monkeypatch):
        import app.services.chat.mv_handler as mh

        monkeypatch.setattr(
            mh, 'get_settings', lambda: SimpleNamespace(mv_tool_enabled=False)
        )
        session = _make_session(client, db)
        resp = client.post(
            f'/api/agent/sessions/{session.id}/chat',
            json={'content': '帮我做个 MV'},
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()['assistant_message']['payload']
        assert payload['route_action'] == 'mv_tool_disabled'
        assert _pending(db, session.id, 'mv_params') is None


def _params(session_id: str) -> dict:
    import tempfile

    # 提交路径只从 params['audio']['path'] 读文件，与附件目录无关，
    # 放系统临时目录即可，避免依赖 settings 缓存
    workdir = Path(tempfile.mkdtemp(prefix='mv_params_'))
    path = workdir / (uuid.uuid4().hex + '.mp3')
    path.write_bytes(b'ID3' + b'\x00' * 256)
    return {
        'theme': '夏夜海边的街景',
        'lyrics': '[Verse]\n海风轻轻吹\n[Chorus]\n我们一起走',
        'audio': {'kind': 'upload', 'path': str(path), 'name': '夏夜海边.mp3'},
        'audio_duration_ms': 30000,
        'segment_count': 2,
        'reference_ids': [],
    }


class TestSubmit:
    def test_参数通过提交并挂统一任务(self, client, db, monkeypatch):
        import app.mv.service as mv_service
        from app.models import Task, TaskStage
        from app.services.chat import mv_handler as mh
        from app.services.chat.pending_resolver import pending_resolver

        captured: dict = {}

        def _fake_create(db_, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(id='mvt_test1', segment_count=2)

        monkeypatch.setattr(mv_service, 'create_task_from_paths', _fake_create)
        session = _make_session(client, db)
        params = _params(session.id)
        card = mh.create_mv_confirmation(
            db,
            session.id,
            target_type=mh.TARGET_PARAMS,
            confirmation_type=mh.TYPE_PARAMS_REVIEW,
            question='确认按以下参数生成 MV 吗？',
            args={'params': params},
        )
        db.commit()
        result = pending_resolver.apply(
            db, session, card, action='approve', user_response='可以', matched_by='test'
        )
        db.commit()
        # P26：对话路径必须 commit=False，事务由 chat() 统一提交
        assert captured['commit'] is False
        assert captured['theme'] == '夏夜海边的街景'
        assert '海风轻轻吹' in captured['lyrics']
        assert captured['audio_source'] == 'upload'
        task = db.query(Task).filter(Task.task_type == 'mv').one()
        assert task.session_id == session.id
        stage = db.query(TaskStage).filter(TaskStage.ref_id == 'mvt_test1').one()
        assert stage.ref_type == 'mv_task'
        assert stage.task_id == task.id
        assert result.payload['route_action'] == 'mv_submitted'
        assert result.payload['mv_task_id'] == 'mvt_test1'

    def test_历史已满生成覆盖确认卡(self, client, db, monkeypatch):
        import app.mv.service as mv_service
        from app.services.chat import mv_handler as mh
        from app.services.chat.pending_resolver import pending_resolver
        from app.services.errors import biz_error

        def _raise(db_, **kwargs):
            raise biz_error(
                code='history_limit_reached',
                http=409,
                message='历史记录已达上限（5 条），需确认覆盖最旧记录后才能继续',
                history_limit=5,
                oldest_task_id='mvt_old',
                oldest_theme='旧主题片段',
            )

        monkeypatch.setattr(mv_service, 'create_task_from_paths', _raise)
        session = _make_session(client, db)
        params = _params(session.id)
        card = mh.create_mv_confirmation(
            db,
            session.id,
            target_type=mh.TARGET_PARAMS,
            confirmation_type=mh.TYPE_PARAMS_REVIEW,
            question='确认按以下参数生成 MV 吗？',
            args={'params': params},
        )
        db.commit()
        result = pending_resolver.apply(
            db, session, card, action='approve', user_response='可以', matched_by='test'
        )
        db.commit()
        assert result.payload['mv_stage'] == 'params'
        assert '5 条' in result.reply
        overwrite = _pending(db, session.id, 'mv_overwrite')
        assert overwrite is not None
        assert '旧主题片段' in (overwrite.question or '')
        assert overwrite.args['params']['theme'] == '夏夜海边的街景'


class TestKeyframes:
    def _card(self, db, session_id: str):
        from app.services.chat import mv_handler as mh

        return mh.create_mv_confirmation(
            db,
            session_id,
            target_type=mh.TARGET_KEYFRAMES,
            confirmation_type=mh.TYPE_KEYFRAMES_REVIEW,
            question='关键帧已就绪，确认继续生成吗？',
            args={'task_id': 'mvt_kf1'},
        )

    def test_关键帧通过开始生成分段(self, client, db, monkeypatch):
        import app.mv.service as mv_service
        from app.services.chat import mv_handler as mh
        from app.services.chat.pending_resolver import pending_resolver

        task = SimpleNamespace(id='mvt_kf1', status='awaiting_keyframe_confirmation')
        monkeypatch.setattr(mh, 'load_task', lambda db_, task_id: task)
        monkeypatch.setattr(
            mv_service,
            'confirm_keyframes',
            lambda db_, task_id: SimpleNamespace(id=task_id, status='generating_segments'),
        )
        session = _make_session(client, db)
        card = self._card(db, session.id)
        db.commit()
        result = pending_resolver.apply(
            db, session, card, action='approve', user_response='可以', matched_by='test'
        )
        db.commit()
        assert '关键帧已确认' in result.reply
        assert result.payload['mv_stage'] == 'submitted'
        assert result.payload['mv_task_id'] == 'mvt_kf1'

    def test_关键帧取消任务(self, client, db, monkeypatch):
        import app.mv.service as mv_service
        from app.services.chat import mv_handler as mh
        from app.services.chat.pending_resolver import pending_resolver

        task = SimpleNamespace(id='mvt_kf1', status='awaiting_keyframe_confirmation')
        monkeypatch.setattr(mh, 'load_task', lambda db_, task_id: task)
        monkeypatch.setattr(
            mv_service,
            'cancel_task',
            lambda db_, task_id: (SimpleNamespace(id=task_id, status='failed'), []),
        )
        session = _make_session(client, db)
        card = self._card(db, session.id)
        db.commit()
        result = pending_resolver.apply(
            db, session, card, action='cancel', user_response='取消', matched_by='test'
        )
        db.commit()
        assert '已取消' in result.reply
        assert result.payload['mv_stage'] == 'idle'
