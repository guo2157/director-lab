"""MC9：媒体对话总开关 DLAB_AGENT_MEDIA_CHAT_ENABLED 的行为测试。

对应 docs/agent-media/media-chat-plan.md 的 MC9 节：
- 开关生产默认关闭；
- 关闭时音乐 / MV 处理器不注册，领域路由命中直接回提示语；
- 关闭不影响短剧与普通对话；
- 关闭时不把会话焦点切到 music / mv（否则下一轮短回答会被带回关着的领域）；
- 打开后音乐链路恢复；
- 开关进入运行时设置白名单，可经设置接口读写。

为什么把「注册表」和「端点」分开测：
注册表是进程级单例，只测端点的话，一旦注册逻辑写错（比如仍然 import 即注册），
端点用例可能因为别的用例已经注册过而假通过。先钉死注册表语义，再测端点。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.models import Base


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app

    monkeypatch.setenv('DLAB_MEDIA_DIR', str(tmp_path / 'media'))
    clear_settings_cache()
    engine = db_mod.make_engine('sqlite:///' + str(tmp_path / 'media_switch.db'))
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
    """普通对话与意图识别一律打桩，避免真实模型调用。"""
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
    """敏感词与歌词标签打桩，写歌链路可离线走通。"""
    import app.music.service as music_service

    monkeypatch.setattr(music_service, 'check_sensitive', lambda *a, **k: None)
    monkeypatch.setattr(
        music_service, 'insert_lyrics_tags', lambda lyrics='', *a, **k: lyrics
    )
    return music_service


@pytest.fixture()
def no_thread(monkeypatch):
    """后台写歌词线程不真起，避免用例结束后还有线程写库。"""
    import app.services.chat.music_handler as mh

    class _NoThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            return None

    monkeypatch.setattr(mh.threading, 'Thread', _NoThread)
    return _NoThread


@pytest.fixture(autouse=True)
def _restore_media_registry():
    """注册表是进程级单例：用例间必须复位，避免污染其它测试文件。

    conftest 已把测试环境的开关默认设为 true，所以这里按开关重新同步即可
    （开关关闭时同步等价于清空 music / mv 两个领域）。
    """
    yield
    from app.core.config import clear_settings_cache
    from app.services.chat.handlers import sync_media_handlers

    clear_settings_cache()
    sync_media_handlers()


def _set_flag(monkeypatch, enabled: bool) -> None:
    """改开关并清缓存，模拟管理员改环境变量后下一次请求生效。"""
    from app.core.config import clear_settings_cache

    monkeypatch.setenv('DLAB_AGENT_MEDIA_CHAT_ENABLED', 'true' if enabled else 'false')
    clear_settings_cache()


def _make_session(client, *, title='媒体开关测试'):
    resp = client.post('/api/agent/sessions', json={'title': title})
    assert resp.status_code == 201, resp.text
    return resp.json()['id']


def _chat(client, session_id, content=''):
    resp = client.post(
        '/api/agent/sessions/' + session_id + '/chat', json={'content': content}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()['assistant_message']


def _payload(message):
    return dict(message.get('payload') or {})


# --- 配置默认值 -------------------------------------------------------------


def test_媒体对话开关默认关闭(monkeypatch):
    monkeypatch.delenv('DLAB_AGENT_MEDIA_CHAT_ENABLED', raising=False)
    from app.core.config import Settings

    assert Settings().agent_media_chat_enabled is False


def test_媒体对话开关进入运行时持久化白名单():
    from app.core.config import _PERSISTED_FIELDS

    assert 'agent_media_chat_enabled' in _PERSISTED_FIELDS


# --- 注册表语义 -------------------------------------------------------------


def test_开关关闭时媒体处理器不注册():
    from app.services.chat.handlers import registry, sync_media_handlers

    assert sync_media_handlers(False) is False
    assert registry.handlers_for('music') == []
    assert registry.handlers_for('mv') == []


def test_开关打开时媒体处理器注册():
    from app.services.chat.handlers import registry, sync_media_handlers

    assert sync_media_handlers(True) is True
    assert [h.name for h in registry.handlers_for('music')] == ['music.song']
    assert [h.name for h in registry.handlers_for('mv')] == ['mv.video']


def test_重复同步不会重复注册():
    from app.services.chat.handlers import registry, sync_media_handlers

    sync_media_handlers(True)
    sync_media_handlers(True)
    sync_media_handlers(True)
    assert [h.name for h in registry.handlers_for('music')] == ['music.song']
    assert [h.name for h in registry.handlers_for('mv')] == ['mv.video']


def test_先开后关能清空媒体领域():
    from app.services.chat.handlers import registry, sync_media_handlers

    sync_media_handlers(True)
    assert registry.handlers_for('music')
    sync_media_handlers(False)
    assert registry.handlers_for('music') == []
    assert registry.handlers_for('mv') == []


def test_关闭媒体领域不影响短剧处理器():
    import app.services.chat.drama_handler  # noqa: F401  触发短剧处理器注册
    from app.services.chat.handlers import registry, sync_media_handlers

    drama_before = [h.name for h in registry.handlers_for('drama')]
    assert drama_before
    sync_media_handlers(False)
    assert [h.name for h in registry.handlers_for('drama')] == drama_before


# --- 端点行为：关闭 ---------------------------------------------------------


def test_开关关闭时写歌请求回提示语(client, stub_llm, monkeypatch):
    _set_flag(monkeypatch, False)
    sid = _make_session(client)
    message = _chat(client, sid, '帮我写一首关于夏天的歌')
    payload = _payload(message)

    assert payload['route_action'] == 'media_chat_disabled'
    assert payload['domain'] == 'music'
    assert 'DLAB_AGENT_MEDIA_CHAT_ENABLED' in message['content']
    # 不应出现任何音乐流程的痕迹
    assert 'intent_reason' not in payload
    assert payload.get('task_card') is None


def test_开关关闭时MV请求回提示语(client, stub_llm, monkeypatch):
    _set_flag(monkeypatch, False)
    sid = _make_session(client)
    message = _chat(client, sid, '把刚才那首歌做成视频')
    payload = _payload(message)

    assert payload['route_action'] == 'media_chat_disabled'
    assert payload['domain'] == 'mv'
    assert 'DLAB_AGENT_MEDIA_CHAT_ENABLED' in message['content']


def test_开关关闭时不把焦点切到媒体领域(client, stub_llm, monkeypatch, db):
    """焦点若被切到 music，下一轮『再来一版』会被带回这个关着的领域。"""
    from app.models import AgentSession
    from app.services import video_workflow as vw

    _set_flag(monkeypatch, False)
    sid = _make_session(client)
    assert vw.get_focus_domain(db.get(AgentSession, sid)) == 'drama'

    _chat(client, sid, '帮我写一首关于夏天的歌')

    db.expire_all()
    assert vw.get_focus_domain(db.get(AgentSession, sid)) == 'drama'


def test_开关关闭不影响普通对话(client, stub_llm, monkeypatch):
    _set_flag(monkeypatch, False)
    sid = _make_session(client)
    message = _chat(client, sid, '你好')
    payload = _payload(message)

    assert payload['route_action'] != 'media_chat_disabled'
    assert message['content'] == '这是助手的普通回复'


# --- 端点行为：打开 ---------------------------------------------------------


def test_开关打开后写歌请求进入音乐流程(
    client, stub_llm, stub_music, no_thread, monkeypatch
):
    _set_flag(monkeypatch, True)
    sid = _make_session(client)
    message = _chat(client, sid, '帮我写一首关于夏天的歌')
    payload = _payload(message)

    assert payload['route_action'] == 'music_lyrics_writing'
    assert payload['domain'] == 'music'
    assert payload.get('task_card') is not None
    assert '还没开启' not in message['content']


def test_开关打开MV请求不再回提示语(client, stub_llm, monkeypatch):
    _set_flag(monkeypatch, True)
    sid = _make_session(client)
    message = _chat(client, sid, '把刚才那首歌做成视频')
    payload = _payload(message)

    assert payload['route_action'] != 'media_chat_disabled'
    assert '还没开启' not in message['content']


# --- 设置接口 ---------------------------------------------------------------


def test_设置接口能读写媒体对话开关(client, monkeypatch):
    _set_flag(monkeypatch, False)
    assert client.get('/api/settings').json()['agent_media_chat_enabled'] is False

    resp = client.put('/api/settings', json={'agent_media_chat_enabled': True})
    assert resp.status_code == 200, resp.text

    from app.core.config import get_settings

    assert get_settings().agent_media_chat_enabled is True
    assert client.get('/api/settings').json()['agent_media_chat_enabled'] is True


def test_设置接口关闭后端点立即回提示语(client, stub_llm, monkeypatch):
    """不重启进程，改设置后下一次请求就生效（每次请求同步注册表）。"""
    _set_flag(monkeypatch, True)
    sid = _make_session(client)
    assert _payload(_chat(client, sid, '你好'))['route_action'] != 'media_chat_disabled'

    resp = client.put('/api/settings', json={'agent_media_chat_enabled': False})
    assert resp.status_code == 200, resp.text

    payload = _payload(_chat(client, sid, '帮我写一首关于夏天的歌'))
    assert payload['route_action'] == 'media_chat_disabled'
