"""MC7：媒体对话端到端验收（mock 全链路，不依赖真实 GPU / ffmpeg）。

对应 docs/agent-media/media-chat-plan.md 的 MC7 节：
- 音乐单独完成、MV 单独完成、歌曲串到 MV、跨领域混做；
- 刷新页面后恢复待确认卡、worker 重启后对账闭环；
- 音乐 / MV 开关关闭时的行为；
- 联网搜索只在明确要求时才触发；
- 计划 6.2 节全部误判用例；
- 并发取号不重复；
- 短剧队列排满时的预计开始时间；
- 历史满了出覆盖卡并覆盖提交；
- 确认卡失效后重建；
- 删除会话后不再写消息；
- 用『下一步』连续推进。

模型调用与生成链路全部替换为确定性假实现，走真实 HTTP 端点与真实数据库。
"""
from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.models import (
    Asset,
    Base,
    Character,
    Job,
    ParseVersion,
    Project,
    Scene,
    ScriptVersion,
    Shot,
    Workflow,
    ids,
)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app

    monkeypatch.setenv('DLAB_MEDIA_DIR', str(tmp_path / 'media'))
    clear_settings_cache()
    engine = db_mod.make_engine('sqlite:///' + str(tmp_path / 'media_e2e.db'))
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


@pytest.fixture()
def stub_llm(monkeypatch):
    import app.api.v1.agent as agent_mod
    import app.services.intent_router as ir_mod
    from app.services.intent_router import IntentResult

    def _classify(content, **kwargs):
        return IntentResult(
            'query', '测试桩：普通对话', risk_level='low', confidence=1.0, source='test_stub'
        )

    monkeypatch.setattr(ir_mod, 'classify_intent', _classify)
    monkeypatch.setattr(
        agent_mod.LLMClient,
        'chat_messages',
        lambda self, messages, **kwargs: '这是助手的普通回复',
    )
    return _classify


@pytest.fixture()
def stub_music(monkeypatch):
    import app.music.service as music_service

    monkeypatch.setattr(music_service, 'check_sensitive', lambda *a, **k: None)
    monkeypatch.setattr(
        music_service, 'insert_lyrics_tags', lambda lyrics='', *a, **k: lyrics
    )
    return music_service


@pytest.fixture()
def no_thread(monkeypatch):
    import app.services.chat.music_handler as mh

    class _NoThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            return None

    monkeypatch.setattr(mh.threading, 'Thread', _NoThread)
    return _NoThread


def _make_project(db, name):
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
    db.flush()
    script = ScriptVersion(
        id=ids.script_version_id(),
        project_id=project.id,
        version=1,
        content_snapshot='测试剧本内容',
        content_hash='hash-v1',
        created_at=now,
    )
    db.add(script)
    db.flush()
    project.current_script_version_id = script.id
    pv = ParseVersion(
        id=ids.parse_version_id(),
        project_id=project.id,
        script_version_id=script.id,
        version=1,
        status='current',
        created_at=now,
    )
    db.add(pv)
    db.flush()
    project.current_parse_version_id = pv.id
    db.add(Character(id=ids.character_id(), project_id=project.id, name='角色甲'))
    scene = Scene(
        id=ids.scene_id(), project_id=project.id, episode=1, seq=1, title='场景一'
    )
    db.add(scene)
    db.flush()
    db.add(
        Shot(
            id=ids.shot_id(),
            scene_id=scene.id,
            episode=1,
            seq=1,
            shot_kind='normal',
            duration=3,
        )
    )
    baseline = Asset(
        id=ids.asset_id(),
        project_id=project.id,
        asset_type='scene',
        name='场景一基准图',
        version=1,
        file_path='placeholder.png',
        validity='current',
    )
    db.add(baseline)
    db.flush()
    scene.baseline_asset_id = baseline.id
    db.add(
        Workflow(
            id=ids.workflow_id(),
            name='默认图像工作流',
            workflow_type='image',
            is_default=True,
            is_builtin=True,
            version=1,
            definition={},
        )
    )
    db.add(
        Job(
            id=ids.job_id(),
            project_id=project.id,
            job_type='parse',
            status='succeeded',
            created_at=now,
        )
    )
    db.commit()
    return project.id


def _make_session(client, *, project_id=None, title='媒体对话 E2E'):
    body = {'title': title}
    if project_id:
        body['project_id'] = project_id
    resp = client.post('/api/agent/sessions', json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()['id']


def _chat(client, session_id, content='', **extra):
    body = {'content': content, **extra}
    resp = client.post('/api/agent/sessions/' + session_id + '/chat', json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()['assistant_message']


def _payload(message):
    return dict(message.get('payload') or {})


def _pending(db, session_id, target_type):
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


def _card_status(db, confirmation_id):
    from app.models import AgentConfirmation

    db.expire_all()
    row = db.get(AgentConfirmation, confirmation_id)
    return row.status if row else None


def _audio_file(tmp_path, name='song.mp3'):
    path = Path(tmp_path) / name
    path.write_bytes(b'ID3' + b'0' * 512)
    return path


def _write_audio_attachment(session_id):
    from app.api.v1 import agent as agent_mod

    root = agent_mod._attachment_root(session_id)
    root.mkdir(parents=True, exist_ok=True)
    file_id = uuid.uuid4().hex + '.mp3'
    (root / file_id).write_bytes(b'ID3' + b'0' * 512)
    return {'id': file_id, 'name': '夏夜海边.mp3'}


def _stub_probe(monkeypatch, duration_ms=30000, segments=2):
    import app.services.chat.mv_handler as mh

    monkeypatch.setattr(mh, 'probe_summary', lambda path: (duration_ms, segments))
    return mh


def _stub_music_create(monkeypatch, task_id='mt_e2e1'):
    import app.music.service as music_service

    holder = {'calls': 0}

    def _create(db_, payload):
        holder['calls'] += 1
        return SimpleNamespace(
            id=task_id, status='queued', title=str(payload.get('title') or '')
        )

    monkeypatch.setattr(music_service, 'create_task', _create)
    return holder


def _stub_mv_create(monkeypatch, task_id='mvt_e2e1'):
    import app.mv.service as mv_service

    holder = {'calls': 0, 'kwargs': []}

    def _create(db_, **kwargs):
        holder['calls'] += 1
        holder['kwargs'].append(kwargs)
        return SimpleNamespace(id=task_id, segment_count=2, status='queued')

    monkeypatch.setattr(mv_service, 'create_task_from_paths', _create)
    return holder


def _music_row(session_id, **kw):
    from app.models.music import MusicTask

    data = dict(
        id='mt_e2e1',
        machine_id='machine-e2e',
        session_id=session_id,
        fingerprint='fp-e2e',
        title='夏夜海边',
        lyrics='[Verse]\n海边的风\n[Chorus]\n再唱一遍',
        status='succeeded',
        progress=1.0,
    )
    data.update(kw)
    return MusicTask(**data)


def _mv_row(tmp_path, **kw):
    from app.models.mv import MvTask

    data = dict(
        id='mvt_e2e1',
        machine_id='machine-e2e',
        audio_source='upload',
        audio_path=str(_audio_file(tmp_path, 'mv-source.mp3')),
        audio_hash='h' * 8,
        audio_duration_ms=30000,
        theme='夏夜海边的街景',
        fingerprint='fp-mv',
        status='awaiting_keyframe_confirmation',
        progress=0.5,
        segment_count=2,
    )
    data.update(kw)
    return MvTask(**data)


def _artifact_kinds(client, session_id):
    body = client.get('/api/agent/sessions/' + session_id + '/messages').json()
    kinds = []
    for msg in body.get('items') or []:
        for item in ((msg.get('payload') or {}).get('artifacts') or []):
            kinds.append(item.get('kind'))
    return kinds


def _music_to_submit(client):
    """走完歌词卡 -> 参数卡 -> 提交，返回会话 id。"""
    sid = _make_session(client)
    _chat(client, sid, '写一首歌，歌词如下：\n[Verse]\n海边的风\n[Chorus]\n再唱一遍')
    _chat(client, sid, '可以')
    third = _chat(client, sid, '可以')
    assert _payload(third)['route_action'] == 'music_submitted'
    return sid


class TestMusicSolo:
    def test_音乐单独完成_从歌词卡到歌曲产物(
        self, client, db, stub_llm, stub_music, no_thread, monkeypatch, tmp_path
    ):
        import app.services.media_task_bridge as bridge

        holder = _stub_music_create(monkeypatch)
        sid = _make_session(client)

        first = _chat(client, sid, '写一首歌，歌词如下：\n[Verse]\n夏夜的风吹过海岸\n[Chorus]\n我们一起唱歌')
        assert _payload(first)['route_action'] == 'music_lyrics_review'
        assert _pending(db, sid, 'music_lyrics') is not None

        second = _payload(_chat(client, sid, '可以'))
        # 文字路径裁决后 route_action 统一是 confirmation_resolved，
        # 领域推进结果看 music_stage / music_params
        assert second['route_action'] == 'confirmation_resolved'
        assert second['music_stage'] == 'params'
        assert second['music_params']['lyrics']
        assert _pending(db, sid, 'music_params') is not None

        third = _chat(client, sid, '可以')
        payload = _payload(third)
        assert payload['route_action'] == 'music_submitted'
        assert holder['calls'] == 1
        assert payload['music_task_id'] == 'mt_e2e1'
        assert payload['task_card']['media']['ref_type'] == 'music_task'

        music = _music_row(sid, audio_path=str(_audio_file(tmp_path, 'music.mp3')))
        db.add(music)
        db.commit()
        assert bridge.sync_music_task(db, music) >= 1
        db.commit()

        assert 'music_song' in _artifact_kinds(client, sid)

    def test_音乐任务卡带排队位次(
        self, client, db, stub_llm, stub_music, no_thread, monkeypatch
    ):
        import app.services.task_orchestrator as orch
        from app.models.task import Task

        _stub_music_create(monkeypatch)
        sid = _make_session(client)
        _chat(client, sid, '写一首歌，歌词如下：\n[Verse]\n第一段歌词\n[Chorus]\n副歌')
        _chat(client, sid, '可以')
        third = _chat(client, sid, '可以')
        task_id = _payload(third)['task_card']['task_id']

        db.add(_music_row(sid, status='queued', progress=0.0))
        db.commit()

        db.expire_all()
        card = orch.task_payload(db, db.get(Task, task_id))
        assert card['media']['ref_type'] == 'music_task'
        assert card['media']['queue_position'] == 1


class TestMvSolo:
    def test_MV单独完成_从参数卡到成片产物(
        self, client, db, stub_llm, monkeypatch, tmp_path
    ):
        import app.services.media_task_bridge as bridge

        _stub_probe(monkeypatch)
        holder = _stub_mv_create(monkeypatch)
        sid = _make_session(client)
        ref = _write_audio_attachment(sid)

        first = _chat(
            client, sid, '帮我做个 MV，画面风格是夏夜海边的街景，歌词：\n[Verse]\n海风轻轻吹\n[Chorus]\n我们一起走', attachments=[ref]
        )
        assert _payload(first)['route_action'] == 'mv_params_review'
        assert _payload(first)['confirmation']['target_type'] == 'mv_params'

        second = _chat(client, sid, '可以')
        payload = _payload(second)
        assert payload['route_action'] == 'mv_submitted'
        assert payload['mv_task_id'] == 'mvt_e2e1'
        assert holder['kwargs'][-1]['commit'] is False
        assert holder['kwargs'][-1]['theme'] == '夏夜海边的街景'
        assert '海风轻轻吹' in holder['kwargs'][-1]['lyrics']
        assert holder['kwargs'][-1]['audio_source'] == 'upload'

        mv = _mv_row(
            tmp_path,
            status='succeeded',
            progress=1.0,
            output_path=str(_audio_file(tmp_path, 'mv-output.mp4')),
            output_duration_ms=30000,
        )
        db.add(mv)
        db.commit()
        assert bridge.sync_mv_task(db, mv) >= 1
        db.commit()

        assert 'mv_output' in _artifact_kinds(client, sid)

    def test_MV关键帧卡通过后开始生成分段(
        self, client, db, stub_llm, monkeypatch, tmp_path
    ):
        import app.mv.service as mv_service
        import app.services.chat.mv_handler as mh

        _stub_probe(monkeypatch)
        _stub_mv_create(monkeypatch)
        sid = _make_session(client)
        ref = _write_audio_attachment(sid)
        _chat(
            client, sid, '帮我做个 MV，画面风格是夏夜海边的街景，歌词：\n[Verse]\n海风轻轻吹\n[Chorus]\n我们一起走', attachments=[ref]
        )
        _chat(client, sid, '可以')

        mv = _mv_row(tmp_path)
        db.add(mv)
        db.commit()

        mh.ensure_keyframe_confirmation(db, sid, mv)
        db.commit()
        card = _pending(db, sid, 'mv_keyframes')
        assert card is not None

        monkeypatch.setattr(
            mv_service,
            'confirm_keyframes',
            lambda db_, task_id: SimpleNamespace(
                id=task_id, status='generating_segments'
            ),
        )
        payload = _payload(_chat(client, sid, '可以'))
        assert payload['route_action'] == 'confirmation_resolved'
        assert payload['mv_stage'] == 'submitted'
        assert _card_status(db, card.id) != 'pending'


class TestChainToMv:
    def test_写歌串到MV_歌曲成功发串联卡并直达MV参数卡(
        self, client, db, stub_llm, stub_music, no_thread, monkeypatch, tmp_path
    ):
        import app.services.chat.music_handler as mh
        import app.services.media_task_bridge as bridge
        from app.models.agent import AgentSession

        _stub_probe(monkeypatch)
        _stub_music_create(monkeypatch)
        sid = _music_to_submit(client)

        db.expire_all()
        session = db.get(AgentSession, sid)
        mh.set_music_chain(db, session, {'next': 'mv', 'theme': '夏夜海边的街景'})
        db.commit()

        music = _music_row(sid, audio_path=str(_audio_file(tmp_path, 'chain.mp3')))
        db.add(music)
        db.commit()
        assert bridge.sync_music_task(db, music) >= 1
        db.commit()

        offer = _pending(db, sid, 'mv_chain_offer')
        assert offer is not None
        assert offer.args['music_task_id'] == 'mt_e2e1'
        assert offer.args['theme'] == '夏夜海边的街景'

        payload = _payload(_chat(client, sid, '可以'))
        assert payload['route_action'] == 'mv_params_review'
        params = payload['mv_params']
        assert params['audio']['kind'] == 'music'
        assert params['audio']['music_task_id'] == 'mt_e2e1'
        assert params['theme'] == '夏夜海边的街景'
        assert '海边的风' in params['lyrics']
        assert params['segment_count'] == 2

    def test_写歌串到MV_取消串联停在音乐(
        self, client, db, stub_llm, stub_music, no_thread, monkeypatch, tmp_path
    ):
        import app.services.chat.music_handler as mh
        import app.services.media_task_bridge as bridge
        from app.models.agent import AgentSession

        _stub_probe(monkeypatch)
        _stub_music_create(monkeypatch)
        sid = _music_to_submit(client)

        db.expire_all()
        session = db.get(AgentSession, sid)
        mh.set_music_chain(db, session, {'next': 'mv', 'theme': '夏夜海边的街景'})
        db.commit()

        music = _music_row(sid, audio_path=str(_audio_file(tmp_path, 'chain2.mp3')))
        db.add(music)
        db.commit()
        bridge.sync_music_task(db, music)
        db.commit()
        assert _pending(db, sid, 'mv_chain_offer') is not None

        cancelled = _chat(client, sid, '取消')
        payload = _payload(cancelled)
        assert '不做 MV' in cancelled['content']
        assert payload['mv_stage'] == 'idle'
        assert _pending(db, sid, 'mv_params') is None


@pytest.fixture()
def search_calls(monkeypatch):
    import app.services.search_service as search_mod

    calls = []

    def _run(db, query, **kwargs):
        calls.append(query)
        return {
            'status': 'failed',
            'error': 'stub_search_failed',
            'query': query,
            'search_run_id': 'sr_stub',
        }

    monkeypatch.setattr(search_mod, 'run_web_search', _run)
    return calls


def _open_script_card(db, session_id, project_id):
    '''直接落一张短剧剧本卡，模拟跨领域并存。'''
    from app.models import AgentConfirmation
    from app.models.ids import agent_confirmation_id
    from app.services import review_confirmation as rc

    card = AgentConfirmation(
        id=agent_confirmation_id(),
        kind=rc.KIND_ARTIFACT_REVIEW,
        task_id=None,
        tool_name='',
        args=None,
        status=rc.STATUS_PENDING,
        comment=None,
        created_at=datetime.now(),
        session_id=session_id,
        project_id=project_id,
        target_type='script',
        target_id=project_id,
        target_version=1,
        round=1,
        confirmation_type='script_review',
        question='请确认剧本是否可以？',
        allowed_responses=['approve', 'reject', 'revise', 'defer'],
        idempotency_key='k-script-' + session_id,
    )
    db.add(card)
    db.commit()
    return card.id


def _list_messages(client, session_id):
    resp = client.get('/api/agent/sessions/' + session_id + '/messages')
    assert resp.status_code == 200, resp.text
    return resp.json()['items']


class TestMixedDomains:
    def test_绑定项目会话写歌不触发短剧(
        self, client, db, stub_llm, stub_music, no_thread
    ):
        pid = _make_project(db, '混做项目写歌')
        sid = _make_session(client, project_id=pid)
        payload = _payload(_chat(client, sid, '帮我写一首夏天的歌'))
        assert payload['route_action'] == 'music_lyrics_writing'
        assert payload['domain'] == 'music'
        assert payload.get('task_card') is not None

    def test_音乐卡挂起时视频工作流照常触发(
        self, client, db, stub_llm, stub_music, no_thread
    ):
        pid = _make_project(db, '混做项目视频')
        sid = _make_session(client, project_id=pid)
        _chat(client, sid, '写一首歌，歌词如下：\n[Verse]\n夏天的风\n[Chorus]\n再唱一遍')
        assert _pending(db, sid, 'music_lyrics') is not None
        payload = _payload(_chat(client, sid, '帮我生成一个小马过河的视频'))
        assert payload['route_action'] == 'video_workflow'

    def test_跨领域两张卡时只澄清不擅自裁决(
        self, client, db, stub_llm, stub_music, no_thread
    ):
        pid = _make_project(db, '混做项目澄清')
        sid = _make_session(client, project_id=pid)
        music_card = _chat(client, sid, '写一首歌，歌词如下：\n[Verse]\n夏天的风\n[Chorus]\n再唱一遍')
        assert _payload(music_card)['route_action'] == 'music_lyrics_review'
        script_card_id = _open_script_card(db, sid, pid)

        payload = _payload(_chat(client, sid, '可以'))
        assert payload['route_action'] == 'confirmation_clarify'
        assert _pending(db, sid, 'music_lyrics') is not None
        assert _card_status(db, script_card_id) == 'pending'

    def test_音乐焦点下短剧问题仍归短剧(
        self, client, db, stub_llm, stub_music, no_thread
    ):
        pid = _make_project(db, '混做项目查询')
        sid = _make_session(client, project_id=pid)
        _chat(client, sid, '写一首歌，歌词如下：\n[Verse]\n夏天的风\n[Chorus]\n再唱一遍')
        _chat(client, sid, '可以')
        payload = _payload(_chat(client, sid, '查询一下当前项目进度'))
        assert payload.get('route_action') != 'web_search'


class TestResumeAfterRefresh:
    def test_刷新后待确认卡仍可列出(
        self, client, db, stub_llm, stub_music, no_thread
    ):
        sid = _make_session(client)
        _chat(client, sid, '写一首歌，歌词如下：\n[Verse]\n刷新测试\n[Chorus]\n副歌')
        body = client.get('/api/agent/sessions/' + sid + '/reviews').json()
        rows = [
            c
            for c in body['items']
            if c['status'] == 'pending' and c['target_type'] == 'music_lyrics'
        ]
        assert rows, body
        assert rows[0]['domain'] == 'music'
        assert rows[0]['domain_label']

    def test_刷新后按钮路径可继续推进(
        self, client, db, stub_llm, stub_music, no_thread
    ):
        sid = _make_session(client)
        _chat(client, sid, '写一首歌，歌词如下：\n[Verse]\n刷新按钮\n[Chorus]\n副歌')
        card = _pending(db, sid, 'music_lyrics')
        assert card is not None
        resp = client.post(
            '/api/agent/sessions/' + sid + '/reviews/' + card.id + '/resolve',
            json={'action': 'approve'},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()['reply']
        assert resp.json()['assistant_message_id']
        assert _pending(db, sid, 'music_params') is not None
        assert _card_status(db, card.id) != 'pending'

    def test_重复裁决同一张卡被拒(
        self, client, db, stub_llm, stub_music, no_thread
    ):
        sid = _make_session(client)
        _chat(client, sid, '写一首歌，歌词如下：\n[Verse]\n重复裁决\n[Chorus]\n副歌')
        card = _pending(db, sid, 'music_lyrics')
        first = client.post(
            '/api/agent/sessions/' + sid + '/reviews/' + card.id + '/resolve',
            json={'action': 'approve'},
        )
        assert first.status_code == 200, first.text
        second = client.post(
            '/api/agent/sessions/' + sid + '/reviews/' + card.id + '/resolve',
            json={'action': 'approve'},
        )
        assert second.status_code == 409
        assert second.json()['detail']['code'] == 'confirmation_already_resolved'


class TestWorkerRestartReconcile:
    def test_worker重启后音乐任务按状态闭环(
        self, client, db, stub_llm, stub_music, no_thread, monkeypatch, tmp_path
    ):
        import app.services.task_orchestrator as orch
        from app.models.music import MusicTask
        from app.models.task import Task

        _stub_music_create(monkeypatch)
        sid = _music_to_submit(client)

        db.add(_music_row(sid, audio_path=str(_audio_file(tmp_path, 'reconcile.mp3'))))
        db.commit()

        closed = orch.reconcile_orphan_tasks(db)
        db.commit()
        assert closed >= 1

        db.expire_all()
        task = db.query(Task).filter(Task.task_type == 'music').one()
        assert task.status == 'completed'
        assert 'music_song' in _artifact_kinds(client, sid)

        again = orch.reconcile_orphan_tasks(db)
        db.commit()
        assert again == 0

    def test_媒体任务记录被清理时阶段标记skipped(
        self, client, db, stub_llm, stub_music, no_thread, monkeypatch
    ):
        import app.services.task_orchestrator as orch
        from app.models.music import MusicTask
        from app.models.task import Task, TaskStage

        _stub_music_create(monkeypatch)
        sid = _music_to_submit(client)
        db.query(MusicTask).delete()
        db.commit()

        closed = orch.reconcile_orphan_tasks(db)
        db.commit()
        db.expire_all()
        stage = db.query(TaskStage).one()
        assert stage.status == 'skipped'
        task = db.query(Task).one()
        assert task.status in ('completed', 'failed')
        assert closed >= 1


class TestToolDisabled:
    def test_音乐开关关闭只提示不建卡(
        self, client, db, stub_llm, stub_music, no_thread, monkeypatch
    ):
        import app.services.chat.music_handler as mh

        from app.core.config import clear_settings_cache

        # 处理器在函数内 from app.core.config import get_settings，
        # 因此只能通过环境变量 + 清缓存的方式关闭开关
        monkeypatch.setenv('DLAB_MUSIC_TOOL_ENABLED', 'false')
        clear_settings_cache()
        sid = _make_session(client)
        payload = _payload(_chat(client, sid, '帮我写一首夏天的歌'))
        assert payload['route_action'] == 'music_tool_disabled'
        assert payload['domain'] == 'music'
        assert _pending(db, sid, 'music_lyrics') is None

    def test_MV开关关闭只提示不建卡(
        self, client, db, stub_llm, monkeypatch
    ):
        import app.services.chat.mv_handler as mh

        monkeypatch.setattr(
            mh, 'get_settings', lambda: SimpleNamespace(mv_tool_enabled=False)
        )
        sid = _make_session(client)
        payload = _payload(_chat(client, sid, '帮我做个 MV，画面是海边'))
        assert payload['route_action'] == 'mv_tool_disabled'
        assert payload['domain'] == 'mv'
        assert _pending(db, sid, 'mv_params') is None


class TestWebSearchOnlyWhenAsked:
    def test_明确联网词触发一次搜索(
        self, client, stub_llm, search_calls
    ):
        sid = _make_session(client)
        payload = _payload(_chat(client, sid, '联网搜一下 MiniMax Music 3 是什么'))
        assert len(search_calls) == 1
        assert payload['route_action'] == 'web_search'

    def test_项目问题不触发联网(
        self, client, db, stub_llm, search_calls
    ):
        pid = _make_project(db, '搜索项目')
        sid = _make_session(client, project_id=pid)
        payload = _payload(_chat(client, sid, '帮我查一下第3镜为什么失败'))
        assert search_calls == []
        assert payload.get('route_action') != 'web_search'


class TestMisjudgeCases:
    def test_查询项目进度不触发联网(self, client, db, stub_llm, search_calls):
        pid = _make_project(db, '误判项目进度')
        sid = _make_session(client, project_id=pid)
        payload = _payload(_chat(client, sid, '查询一下当前项目进度'))
        assert search_calls == []
        assert payload.get('route_action') != 'web_search'

    def test_夏日海边MV不新建短剧项目(self, client, db, stub_llm):
        sid = _make_session(client)
        before = db.query(Project).count()
        payload = _payload(_chat(client, sid, '帮我生成一个夏日海边的MV视频'))
        assert payload['route_action'] == 'mv_need_audio'
        assert payload['domain'] == 'mv'
        db.expire_all()
        assert db.query(Project).count() == before

    def test_把刚才那首歌做成视频取会话歌曲(
        self, client, db, stub_llm, monkeypatch, tmp_path
    ):
        _stub_probe(monkeypatch)
        sid = _make_session(client)
        from app.models.agent import AgentSession
        import app.services.chat.music_handler as mh

        db.add(_music_row(sid, audio_path=str(_audio_file(tmp_path, 'last-song.mp3'))))
        db.commit()
        # 会话最近一首成功的歌取的是音乐状态里的 music_task_id，不是整表扫描
        mh.set_music_state(
            db, db.get(AgentSession, sid), {'stage': 'submitted', 'music_task_id': 'mt_e2e1'}
        )
        db.commit()
        payload = _payload(_chat(client, sid, '把刚才那首歌做成视频'))
        assert payload['route_action'] == 'mv_need_theme'
        assert payload['mv_audio']['kind'] == 'music'

    def test_小马过河仍走短剧视频工作流(self, client, db, stub_llm):
        sid = _make_session(client)
        payload = _payload(_chat(client, sid, '帮我生成一个小马过河的视频'))
        assert payload['route_action'] == 'video_workflow'

    def test_绑定项目聊音乐说剩下的都生成不触发短剧(
        self, client, db, stub_llm, stub_music, no_thread
    ):
        pid = _make_project(db, '误判项目剩余')
        sid = _make_session(client, project_id=pid)
        _chat(client, sid, '写一首歌，歌词如下：\n[Verse]\n剩下的都生成\n[Chorus]\n副歌')
        payload = _payload(_chat(client, sid, '剩下的都生成'))
        assert payload.get('route_action') not in ('generate_assets', 'video_workflow')
        assert payload.get('domain') == 'music' or str(
            payload.get('route_action') or ''
        ).startswith('music_')


class TestConcurrentSeq:
    def test_并发聊天消息取号不重复(self, client, db, stub_llm):
        import app.core.database as db_mod
        from app.api.v1.agent import ChatRequest, chat as chat_endpoint

        sid = _make_session(client)
        db.execute(
            text(
                'CREATE UNIQUE INDEX IF NOT EXISTS ix_agent_message_session_seq '
                'ON agent_message (session_id, seq)'
            )
        )
        db.commit()

        errors = []

        def _one(i):
            session = db_mod.SessionLocal()
            try:
                chat_endpoint(sid, ChatRequest(content='你好 ' + str(i)), db=session)
                return True
            except Exception as exc:  # noqa: BLE001 并发撞号属于契约内的可重试错误
                session.rollback()
                errors.append(exc)
                return False
            finally:
                session.close()

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(_one, range(3)))

        # 并发写同一会话只允许两种结果：写成功，或命中取号冲突（可重试）。
        # 冲突有两种表现：user 消息三次重试都撞号 → 503 seq_conflict；
        # 助手消息取号撞号 → 唯一索引 IntegrityError。两种都属于契约内可重试错误，
        # 关键是已落库的消息序号必须唯一且严格递增（不出现重号/乱序）。
        from sqlalchemy.exc import IntegrityError

        for exc in errors:
            detail = getattr(exc, 'detail', None)
            code = detail.get('code') if isinstance(detail, dict) else None
            assert code == 'seq_conflict' or isinstance(exc, IntegrityError), exc
        rows = _list_messages(client, sid)
        seqs = [m['seq'] for m in rows]
        assert len(seqs) == len(set(seqs))
        assert seqs == sorted(seqs)
        assert any(results)


class TestQueueEta:
    def test_短剧队列排满时计入预计开始时间(self, client, db):
        from app.models.music import MusicTask
        from app.services import media_task_bridge as bridge

        pid = _make_project(db, '排队项目')
        now = datetime.now()
        db.add(
            Job(
                id=ids.job_id(),
                project_id=pid,
                job_type='image',
                status='queued',
                created_at=now,
            )
        )
        db.add(
            Job(
                id=ids.job_id(),
                project_id=pid,
                job_type='image',
                status='queued',
                created_at=now,
            )
        )
        db.add(
            Job(
                id=ids.job_id(),
                project_id=pid,
                job_type='image',
                status='succeeded',
                created_at=now - timedelta(seconds=120),
                started_at=now - timedelta(seconds=60),
                finished_at=now,
            )
        )
        db.add(
            MusicTask(
                id='mt_old',
                machine_id='m',
                session_id='s',
                fingerprint='f1',
                title='旧',
                status='queued',
                created_at=now - timedelta(seconds=5),
            )
        )
        db.add(
            MusicTask(
                id='mt_new',
                machine_id='m',
                session_id='s',
                fingerprint='f2',
                title='新',
                status='queued',
                created_at=now,
            )
        )
        db.add(
            MusicTask(
                id='mt_done',
                machine_id='m',
                session_id='s',
                fingerprint='f3',
                title='完成',
                status='succeeded',
                started_at=now - timedelta(seconds=90),
                finished_at=now,
            )
        )
        db.commit()
        db.expire_all()

        assert bridge.queue_position(db, bridge.REF_MUSIC, 'mt_new') == 2
        eta = bridge.eta_seconds(db, bridge.REF_MUSIC, 'mt_new')
        assert eta is not None
        assert eta >= 90 * 2 + 60 * 2 - 5


class TestHistoryOverwrite:
    def test_音乐历史满出覆盖卡并覆盖提交(
        self, client, db, stub_llm, stub_music, no_thread, monkeypatch
    ):
        import app.music.service as music_service
        from app.services.errors import biz_error

        calls = []

        def _create(db_, payload):
            calls.append(dict(payload))
            if not payload.get('overwrite_oldest'):
                raise biz_error(
                    code='history_limit_reached',
                    http=409,
                    message='音乐历史记录已达上限（20 条）',
                    history_limit=20,
                    oldest_lyrics='旧歌词片段',
                )
            return SimpleNamespace(
                id='mt_e2e1', status='queued', title=str(payload.get('title') or '')
            )

        monkeypatch.setattr(music_service, 'create_task', _create)
        sid = _make_session(client)
        _chat(client, sid, '写一首歌，歌词如下：\n[Verse]\n历史覆盖\n[Chorus]\n副歌')
        _chat(client, sid, '可以')
        _chat(client, sid, '可以')

        card = _pending(db, sid, 'music_overwrite')
        assert card is not None
        assert '20 条' in (card.question or '')
        assert '旧歌词片段' in (card.question or '')

        payload = _payload(_chat(client, sid, '可以'))
        assert payload['route_action'] == 'music_submitted'
        assert calls[-1]['overwrite_oldest'] is True

    def test_MV历史满出覆盖卡并覆盖提交(self, client, db, stub_llm, monkeypatch):
        import app.mv.service as mv_service
        from app.services.errors import biz_error

        _stub_probe(monkeypatch)
        calls = []

        def _create(db_, **kwargs):
            calls.append(dict(kwargs))
            if not kwargs.get('overwrite_oldest'):
                raise biz_error(
                    code='history_limit_reached',
                    http=409,
                    message='MV 历史记录已达上限（5 条）',
                    history_limit=5,
                    oldest_theme='旧主题片段',
                )
            return SimpleNamespace(id='mvt_e2e1', segment_count=2, status='queued')

        monkeypatch.setattr(mv_service, 'create_task_from_paths', _create)
        sid = _make_session(client)
        ref = _write_audio_attachment(sid)
        _chat(
            client, sid, '帮我做个 MV，画面风格是夏夜海边的街景，歌词：\n[Verse]\n海风轻轻吹\n[Chorus]\n我们一起走', attachments=[ref]
        )
        _chat(client, sid, '可以')

        card = _pending(db, sid, 'mv_overwrite')
        assert card is not None
        assert '5 条' in (card.question or '')
        assert '旧主题片段' in (card.question or '')

        payload = _payload(_chat(client, sid, '可以'))
        assert payload['route_action'] == 'mv_submitted'
        assert calls[-1]['overwrite_oldest'] is True


class TestKeyframeCardLifecycle:
    def test_关键帧卡失效后可重建(self, client, db, stub_llm, monkeypatch, tmp_path):
        import app.services.chat.mv_handler as mh

        _stub_probe(monkeypatch)
        sid = _make_session(client)
        mv = _mv_row(tmp_path, id='mvt_kf1')
        db.add(mv)
        db.commit()

        first = mh.ensure_keyframe_confirmation(db, sid, mv)
        db.commit()
        assert _card_status(db, first.id) == 'pending'

        mv.status = 'generating_segments'
        db.commit()
        assert mh.expire_keyframe_cards(db, sid, reason='已在 /mv 页面确认') == 1
        db.commit()
        assert _card_status(db, first.id) == 'expired'

        mv.status = 'awaiting_keyframe_confirmation'
        mv.keyframe_regenerate_count = 1
        db.commit()
        second = mh.ensure_keyframe_confirmation(db, sid, mv)
        db.commit()
        assert second.id != first.id
        assert _card_status(db, second.id) == 'pending'


class TestDeletedSessionNoMessage:
    def test_删除会话后同步不再写产物消息(
        self, client, db, stub_llm, stub_music, no_thread, monkeypatch, tmp_path
    ):
        import app.services.media_task_bridge as bridge
        from app.models.agent import AgentMessage
        from app.models.music import MusicTask

        _stub_music_create(monkeypatch)
        sid = _music_to_submit(client)
        db.add(_music_row(sid, audio_path=str(_audio_file(tmp_path, 'del.mp3'))))
        db.commit()

        resp = client.delete('/api/agent/sessions/' + sid)
        assert resp.status_code == 200, resp.text

        db.expire_all()
        row = db.get(MusicTask, 'mt_e2e1')
        assert row is not None
        bridge.sync_music_task(db, row)
        db.commit()

        db.expire_all()
        rows = db.query(AgentMessage).filter(AgentMessage.session_id == sid).all()
        assert [m for m in rows if (m.payload or {}).get('artifacts')] == []


class TestNextStep:
    def test_下一步按钮随回复下发(self, client, db, stub_llm):
        pid = _make_project(db, '下一步按钮项目')
        sid = _make_session(client, project_id=pid)
        payload = _payload(_chat(client, sid, '你好'))
        button = payload.get('next_step')
        assert button is not None
        assert button['action'] == 'next_step'
        assert button['project_id'] == pid
        assert button['executable'] is True

    def test_阶段不一致时不执行并刷新按钮(self, client, db, stub_llm):
        pid = _make_project(db, '下一步阶段项目')
        sid = _make_session(client, project_id=pid)
        payload = _payload(
            _chat(
                client,
                sid,
                '',
                action='next_step',
                project_id=pid,
                expected_stage='compose',
            )
        )
        assert payload['route_action'] == 'next_step'
        assert payload['ok'] is False
        assert payload['reason'] == 'stage_changed'
        assert payload['next_step']['project_id'] == pid

    def test_未关联项目时下一步给出提示(self, client, db, stub_llm):
        sid = _make_session(client)
        payload = _payload(_chat(client, sid, '', action='next_step'))
        assert payload['route_action'] == 'next_step'
        assert payload['ok'] is False
        assert payload['reason'] == 'no_project'


@pytest.fixture(params=["v1", "v2"], autouse=True)
def _chat_pipeline_mode(request, monkeypatch):
    """RS3b/RS4：同一批端到端用例在 v1/v2 两种管线下各跑一遍。"""
    from app.core.config import clear_settings_cache

    if request.param == "v2":
        monkeypatch.setenv("DLAB_AGENT_CHAT_PIPELINE_V2", "true")
    else:
        monkeypatch.delenv("DLAB_AGENT_CHAT_PIPELINE_V2", raising=False)
    clear_settings_cache()
    yield request.param
    clear_settings_cache()
