'''MC6：音乐到 MV 的串联与混做（计划 7.3 / 7.4）。

覆盖：
- 写歌时记下『再做成 MV』意向与画面主题，没提 MV 时不记；
- 歌曲成功后按意向发 mv_chain_offer 卡，且只发一次；
- 接受串联后音频固定用这首歌、主题预填，直达 MV 参数卡；
- 裁决卡片后焦点领域切到该领域，短答复回到音乐；
- 剧本卡与 MV 关键帧卡同时挂起时短答复只澄清（P11）；
- 会话还有在跑的音乐任务时删除被拦下，force 删除一并取消。
'''
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app

    monkeypatch.setenv('DLAB_MEDIA_DIR', str(tmp_path / 'media'))
    clear_settings_cache()
    db_path = tmp_path / 'media_chain.db'
    engine = db_mod.make_engine('sqlite:///' + str(db_path))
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

    resp = client.post('/api/agent/sessions', json={'title': '串联会话'})
    assert resp.status_code == 201, resp.text
    session = db.get(AgentSession, resp.json()['id'])
    assert session is not None
    return session


def _chat(client, session_id: str, content: str) -> dict:
    resp = client.post(f'/api/agent/sessions/{session_id}/chat', json={'content': content})
    assert resp.status_code == 200, resp.text
    return (resp.json().get('assistant_message') or {}).get('payload') or {}


def _music_state(db, session_id: str) -> dict:
    from app.models import AgentSession

    db.expire_all()
    session = db.get(AgentSession, session_id)
    if session is None:
        return {}
    return dict((session.workflow_state or {}).get('music') or {})


def _pending(db, session_id: str, target_type: str):
    from app.models import AgentConfirmation

    db.expire_all()
    rows = (
        db.query(AgentConfirmation)
        .filter(
            AgentConfirmation.session_id == session_id,
            AgentConfirmation.target_type == target_type,
            AgentConfirmation.status == 'pending',
        )
        .all()
    )
    return rows[-1] if rows else None


LYRICS_WITH_MV = '''写一首歌再做成 MV
海风轻轻吹过
霓虹落在街角
我们走过夏夜
画面是夏夜海边的街景'''

LYRICS_ONLY = '''写一首关于夏天的歌
海风轻轻吹过
霓虹落在街角
我们走过夏夜'''


class TestChainIntent:
    def test_写歌时记下MV意向与画面主题(self, client, db):
        session = _make_session(client, db)
        payload = _chat(client, session.id, LYRICS_WITH_MV)
        assert payload['route_action'] == 'music_lyrics_review'
        chain = _music_state(db, session.id).get('chain') or {}
        assert chain.get('next') == 'mv'
        assert chain.get('theme') == '夏夜海边的街景'

    def test_没提MV时不记意向(self, client, db):
        session = _make_session(client, db)
        payload = _chat(client, session.id, LYRICS_ONLY)
        assert payload['route_action'] == 'music_lyrics_review'
        assert _music_state(db, session.id).get('chain') is None

    def test_意向识别单元(self):
        from app.services.chat.music_handler import detect_mv_chain

        hit = detect_mv_chain('写首歌再做成 MV，画面是海边')
        assert hit is not None and hit['next'] == 'mv'
        assert hit['theme'] == '海边'
        assert detect_mv_chain('写一首夏天的歌') is None
        assert detect_mv_chain('') is None

    def test_意向跨阶段保留(self, client, db):
        session = _make_session(client, db)
        _chat(client, session.id, LYRICS_WITH_MV)
        payload = _chat(client, session.id, '可以')
        assert payload['music_stage'] == 'params'
        assert (_music_state(db, session.id).get('chain') or {}).get('next') == 'mv'


def _succeeded_music(db, session_id: str, audio_path: str):
    from app.models import ids
    from app.models.music import MusicTask

    music = MusicTask(
        id=ids.music_task_id(),
        session_id=session_id,
        machine_id='test-machine',
        fingerprint='fp-chain-' + session_id,
        title='夏夜海风',
        lyrics='[Verse]\n海风轻轻吹\n[Chorus]\n再唱一遍',
        status='succeeded',
        progress=1.0,
        audio_path=audio_path,
    )
    db.add(music)
    db.commit()
    return music


class TestChainOffer:
    def test_歌曲成功后发卡并清意向(self, client, db, tmp_path):
        from app.models import AgentSession
        from app.services.chat import music_handler as mh

        session = _make_session(client, db)
        audio = tmp_path / 'song.mp3'
        audio.write_bytes(b'ID3' + b'0' * 64)
        music = _succeeded_music(db, session.id, str(audio))
        entity = db.get(AgentSession, session.id)
        mh.set_music_chain(db, entity, {'next': 'mv', 'theme': '海边'})
        db.commit()

        assert mh.offer_mv_chain(db, session.id, music) is True
        db.commit()
        card = _pending(db, session.id, 'mv_chain_offer')
        assert card is not None
        assert '夏夜海风' in (card.question or '')
        assert card.args['music_task_id'] == music.id
        assert card.args['theme'] == '海边'
        assert _music_state(db, session.id).get('chain') is None
        assert mh.offer_mv_chain(db, session.id, music) is False

    def test_没意向时不发卡(self, client, db, tmp_path):
        from app.services.chat import music_handler as mh

        session = _make_session(client, db)
        audio = tmp_path / 'song2.mp3'
        audio.write_bytes(b'ID3' + b'0' * 64)
        music = _succeeded_music(db, session.id, str(audio))
        assert mh.offer_mv_chain(db, session.id, music) is False
        assert _pending(db, session.id, 'mv_chain_offer') is None

    def test_接受串联直达参数卡(self, client, db, tmp_path, monkeypatch):
        from app.models import AgentSession
        from app.services.chat import music_handler as mh
        from app.services.chat import mv_handler as vh
        from app.services.chat.pending_resolver import pending_resolver

        monkeypatch.setattr(vh, 'probe_summary', lambda path: (30000, 2))
        session = _make_session(client, db)
        audio = tmp_path / 'song3.mp3'
        audio.write_bytes(b'ID3' + b'0' * 64)
        music = _succeeded_music(db, session.id, str(audio))
        entity = db.get(AgentSession, session.id)
        mh.set_music_chain(db, entity, {'next': 'mv', 'theme': '夏夜海边'})
        db.commit()
        assert mh.offer_mv_chain(db, session.id, music) is True
        db.commit()

        card = _pending(db, session.id, 'mv_chain_offer')
        entity = db.get(AgentSession, session.id)
        result = pending_resolver.apply(
            db, entity, card, action='approve', user_response='可以', matched_by='test'
        )
        db.commit()
        assert result.payload['route_action'] == 'mv_params_review'
        params = result.payload['mv_params']
        assert params['theme'] == '夏夜海边'
        assert params['audio']['music_task_id'] == music.id
        assert params['audio']['kind'] == 'music'
        assert '海风轻轻吹' in params['lyrics']
        assert params['segment_count'] == 2

    def test_取消串联停在音乐(self, client, db, tmp_path):
        from app.models import AgentSession
        from app.services.chat import music_handler as mh
        from app.services.chat.pending_resolver import pending_resolver

        session = _make_session(client, db)
        audio = tmp_path / 'song4.mp3'
        audio.write_bytes(b'ID3' + b'0' * 64)
        music = _succeeded_music(db, session.id, str(audio))
        entity = db.get(AgentSession, session.id)
        mh.set_music_chain(db, entity, {'next': 'mv', 'theme': '海边'})
        db.commit()
        assert mh.offer_mv_chain(db, session.id, music) is True
        db.commit()

        card = _pending(db, session.id, 'mv_chain_offer')
        entity = db.get(AgentSession, session.id)
        result = pending_resolver.apply(
            db, entity, card, action='cancel', user_response='不用了', matched_by='test'
        )
        db.commit()
        assert '不做 MV' in result.reply
        assert result.payload['mv_stage'] == 'idle'
        assert _pending(db, session.id, 'mv_params') is None


class TestFocusDomain:
    def test_裁决卡片后焦点切到该领域(self, client, db):
        from app.models import AgentSession
        from app.services import video_workflow as vw
        from app.services.chat import music_handler as mh
        from app.services.chat.pending_resolver import pending_resolver

        session = _make_session(client, db)
        card = mh.create_music_confirmation(
            db,
            session.id,
            target_type=mh.TARGET_LYRICS,
            confirmation_type=mh.TYPE_LYRICS_REVIEW,
            question='歌词可以吗',
            args={'lyrics': '海风轻轻吹过', 'source_text': '海风轻轻吹过', 'topic': '夏夜'},
        )
        db.commit()
        entity = db.get(AgentSession, session.id)
        pending_resolver.apply(
            db, entity, card, action='approve', user_response='可以', matched_by='test'
        )
        db.commit()
        db.expire_all()
        entity = db.get(AgentSession, session.id)
        assert vw.get_focus_domain(entity) == 'music'


class TestMixedCards:
    def _open_card(self, db, session_id: str, target_type: str, confirmation_type: str) -> str:
        from datetime import datetime

        from app.models import AgentConfirmation
        from app.models.ids import agent_confirmation_id

        card = AgentConfirmation(
            id=agent_confirmation_id(),
            kind='artifact_review',
            task_id=None,
            tool_name='',
            args=None,
            status='pending',
            comment=None,
            created_at=datetime.now(),
            session_id=session_id,
            project_id=None,
            target_type=target_type,
            target_id=None,
            target_version=1,
            round=1,
            confirmation_type=confirmation_type,
            question='请确认 ' + target_type + ' 是否可以？',
            allowed_responses=['approve', 'reject', 'revise', 'defer'],
            idempotency_key='key-' + session_id + '-' + target_type,
        )
        db.add(card)
        db.commit()
        return card.id

    def test_剧本卡与关键帧卡同时挂起时只澄清(self, client, db):
        from app.models import AgentConfirmation

        session = _make_session(client, db)
        drama_id = self._open_card(db, session.id, 'script', 'script_review')
        mv_id = self._open_card(db, session.id, 'mv_keyframes', 'mv_keyframes_review')
        payload = _chat(client, session.id, '可以')
        assert payload.get('route_action') == 'confirmation_clarify'
        db.expire_all()
        assert db.get(AgentConfirmation, drama_id).status == 'pending'
        assert db.get(AgentConfirmation, mv_id).status == 'pending'


class TestDeleteSessionRunningTasks:
    def _seed_running_music(self, db, session_id: str):
        from app.models import Task, TaskStage, ids
        from app.models.music import MusicTask

        task = Task(
            id=ids.task_id(),
            session_id=session_id,
            task_type='music',
            title='生成歌曲：夏夜海风',
            status='running',
        )
        db.add(task)
        db.flush()
        music = MusicTask(
            id=ids.music_task_id(),
            session_id=session_id,
            machine_id='test-machine',
            fingerprint='fp-running-' + session_id,
            title='夏夜海风',
            status='running',
        )
        db.add(music)
        db.flush()
        db.add(
            TaskStage(
                id=ids.task_stage_id(),
                task_id=task.id,
                stage_index=1,
                stage_key='music_generate',
                stage_name='生成歌曲',
                status='running',
                ref_type='music_task',
                ref_id=music.id,
            )
        )
        db.commit()
        return music

    def test_有在跑任务时删除被拦下(self, client, db):
        session = _make_session(client, db)
        self._seed_running_music(db, session.id)
        resp = client.delete(f'/api/agent/sessions/{session.id}')
        assert resp.status_code == 409, resp.text
        detail = resp.json()['detail']
        assert detail['code'] == 'session_has_running_media_tasks'
        assert any(t['kind'] == 'music' for t in detail['running_tasks'])

    def test_force删除时一并取消任务(self, client, db):
        from app.models.music import MusicTask

        session = _make_session(client, db)
        music = self._seed_running_music(db, session.id)
        resp = client.delete(f'/api/agent/sessions/{session.id}?force=true')
        assert resp.status_code == 200, resp.text
        db.expire_all()
        row = db.get(MusicTask, music.id)
        assert row is not None
        assert row.status == 'failed'
        assert row.error_code == 'cancelled'
