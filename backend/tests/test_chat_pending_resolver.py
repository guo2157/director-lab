"""MC2：待确认卡统一裁决器（PendingResolver）测试。

覆盖计划 §8 MC2 的要求：
- 单卡：通过 / 拒绝 / 修改 / 暂缓 / 取消；
- 多卡：必须请用户澄清，不擅自选择；
- 按钮路径与文字路径结果一致（P25），都会写助手消息并发事件；
- 扩展动作（regenerate / cancel / overwrite）落正确状态；
- 卡片带领域标签（D3）。
"""
from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.main import app
from app.models import Base, Project, ids


@pytest.fixture()
def ctx(tmp_path, monkeypatch):
    db_file = tmp_path / 'pending_resolver.db'
    engine = make_engine(f'sqlite:///{db_file}')
    Base.metadata.create_all(engine)
    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, 'engine', engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(db_mod, 'SessionLocal', factory)

    import app.services.intent_router as ir_mod
    from app.services.intent_router import IntentResult

    monkeypatch.setattr(
        ir_mod,
        'classify_intent',
        lambda content, **kwargs: IntentResult(
            'query', '测试桩', risk_level='low', confidence=1.0, source='test_stub'
        ),
    )
    import app.api.v1.agent as agent_mod

    monkeypatch.setattr(
        agent_mod.LLMClient, 'chat_messages', lambda self, messages, **k: '普通回复'
    )

    client = TestClient(app)
    now = datetime.now()
    db = factory()
    project = Project(
        id=ids.project_id(),
        name='裁决器测试项目',
        aspect_ratio='9:16',
        creation_type='novel',
        status='draft',
        created_at=now,
        updated_at=now,
    )
    db.add(project)
    db.commit()
    project_id = project.id
    db.close()

    r = client.post(
        '/api/agent/sessions', json={'title': '裁决器测试', 'project_id': project_id}
    )
    assert r.status_code == 201, r.text
    session_id = r.json()['id']
    return client, factory, session_id, project_id


def _open_review(factory, session_id, project_id, version=1, round_no=1, target_type='script'):
    """直接落一张确认卡（绕过工作流，便于精确控制版本与领域）。"""
    from app.models import AgentConfirmation
    from app.models.ids import agent_confirmation_id

    db = factory()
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
        project_id=project_id,
        target_type=target_type,
        target_id=project_id,
        target_version=version,
        round=round_no,
        confirmation_type='script_review',
        question='请确认这份剧本是否可以？',
        allowed_responses=['approve', 'reject', 'revise', 'defer'],
        idempotency_key=f'key-{session_id}-{version}-{round_no}-{target_type}',
    )
    db.add(card)
    db.commit()
    confirmation_id = card.id
    db.close()
    return confirmation_id


def _chat(client, session_id, content):
    r = client.post(f'/api/agent/sessions/{session_id}/chat', json={'content': content})
    assert r.status_code == 200, r.text
    return r.json()['assistant_message']


def _card_status(factory, confirmation_id):
    from app.models import AgentConfirmation

    db = factory()
    card = db.get(AgentConfirmation, confirmation_id)
    status = card.status if card else None
    db.close()
    return status


def _approval_messages(factory, session_id):
    from sqlalchemy import select

    from app.models import AgentMessage

    db = factory()
    rows = db.scalars(
        select(AgentMessage)
        .where(AgentMessage.session_id == session_id, AgentMessage.role == 'approval')
        .order_by(AgentMessage.seq)
    ).all()
    payloads = [dict(m.payload or {}) for m in rows]
    db.close()
    return payloads


class TestSingleCard:
    def test_通过落approved(self, ctx):
        client, factory, sid, pid = ctx
        cid = _open_review(factory, sid, pid, version=1)
        _chat(client, sid, '可以')
        assert _card_status(factory, cid) == 'approved'

    def test_拒绝落rejected(self, ctx):
        client, factory, sid, pid = ctx
        cid = _open_review(factory, sid, pid, version=1)
        _chat(client, sid, '不可以')
        assert _card_status(factory, cid) == 'rejected'

    def test_暂缓保持pending(self, ctx):
        client, factory, sid, pid = ctx
        cid = _open_review(factory, sid, pid, version=1)
        _chat(client, sid, '再看看')
        assert _card_status(factory, cid) == 'deferred'

    def test_取消落cancelled(self, ctx):
        from app.services.chat.pending_resolver import pending_resolver

        _, factory, sid, pid = ctx
        cid = _open_review(factory, sid, pid, version=1)
        db = factory()
        from app.models import AgentConfirmation, AgentSession

        card = db.get(AgentConfirmation, cid)
        result = pending_resolver.apply(
            db, db.get(AgentSession, sid), card, action='cancel', matched_by='button'
        )
        db.commit()
        db.close()
        assert _card_status(factory, cid) == 'cancelled'
        assert '取消' in result.reply

    def test_覆盖落approved(self, ctx):
        from app.services.chat.pending_resolver import pending_resolver

        _, factory, sid, pid = ctx
        cid = _open_review(factory, sid, pid, version=1)
        db = factory()
        from app.models import AgentConfirmation, AgentSession

        card = db.get(AgentConfirmation, cid)
        pending_resolver.apply(
            db, db.get(AgentSession, sid), card, action='overwrite', matched_by='button'
        )
        db.commit()
        db.close()
        assert _card_status(factory, cid) == 'approved'

    def test_重做落revision_requested(self, ctx):
        from app.services.chat.pending_resolver import pending_resolver

        _, factory, sid, pid = ctx
        cid = _open_review(factory, sid, pid, version=1)
        db = factory()
        from app.models import AgentConfirmation, AgentSession

        card = db.get(AgentConfirmation, cid)
        pending_resolver.apply(
            db, db.get(AgentSession, sid), card, action='regenerate', comment='重画', matched_by='button'
        )
        db.commit()
        db.close()
        assert _card_status(factory, cid) == 'revision_requested'


class TestMultipleCards:
    def test_多卡未指代时必须澄清(self, ctx):
        client, factory, sid, pid = ctx
        _open_review(factory, sid, pid, version=1)
        _open_review(factory, sid, pid, version=2, round_no=2)
        msg = _chat(client, sid, '可以')
        payload = msg.get('payload') or {}
        assert payload.get('route_action') == 'confirmation_clarify'
        assert payload.get('pending_count') == 2

    def test_多卡明确指代版本时直接裁决(self, ctx):
        client, factory, sid, pid = ctx
        cid1 = _open_review(factory, sid, pid, version=1)
        _open_review(factory, sid, pid, version=2, round_no=2)
        _chat(client, sid, '第 1 版可以')
        assert _card_status(factory, cid1) == 'approved'


class TestButtonAndTextConsistency:
    def test_两条路径都写approval审计消息(self, ctx):
        client, factory, sid, pid = ctx
        cid1 = _open_review(factory, sid, pid, version=1)
        _chat(client, sid, '可以')
        r = client.post(
            f'/api/agent/sessions/{sid}/reviews/{cid1}/resolve',
            json={'action': 'approve'},
        )
        # 已裁决：按钮路径 409（幂等保护），不会重复写审计消息
        assert r.status_code == 409
        msgs = _approval_messages(factory, sid)
        assert len(msgs) == 1
        assert msgs[0]['domain'] == 'drama'

    def test_按钮路径裁决写助手可读结果(self, ctx):
        client, factory, sid, pid = ctx
        cid = _open_review(factory, sid, pid, version=1)
        r = client.post(
            f'/api/agent/sessions/{sid}/reviews/{cid}/resolve',
            json={'action': 'reject', 'comment': '第三幕有问题'},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body['status'] == 'rejected'
        assert body['domain'] == 'drama'
        assert body['domain_label'] == '📝 短剧'

    def test_按钮路径支持扩展动作(self, ctx):
        client, factory, sid, pid = ctx
        cid = _open_review(factory, sid, pid, version=1)
        r = client.post(
            f'/api/agent/sessions/{sid}/reviews/{cid}/resolve',
            json={'action': 'cancel'},
        )
        assert r.status_code == 200, r.text
        assert r.json()['status'] == 'cancelled'

    def test_非法动作被拒绝(self, ctx):
        client, factory, sid, pid = ctx
        cid = _open_review(factory, sid, pid, version=1)
        r = client.post(
            f'/api/agent/sessions/{sid}/reviews/{cid}/resolve',
            json={'action': 'not_a_real_action'},
        )
        assert r.status_code == 400


class TestDomainLabel:
    def test_音乐卡带音乐标签(self, ctx):
        from app.services import review_confirmation as rc

        _, factory, sid, pid = ctx
        cid = _open_review(factory, sid, pid, version=1, target_type='music_lyrics')
        db = factory()
        from app.models import AgentConfirmation

        card = rc.to_card(db.get(AgentConfirmation, cid))
        db.close()
        assert card['domain'] == 'music'
        assert card['domain_label'] == '🎵 音乐'

    def test_MV卡带MV标签(self, ctx):
        from app.services import review_confirmation as rc

        _, factory, sid, pid = ctx
        cid = _open_review(factory, sid, pid, version=1, target_type='mv_params')
        db = factory()
        from app.models import AgentConfirmation

        card = rc.to_card(db.get(AgentConfirmation, cid))
        db.close()
        assert card['domain'] == 'mv'
        assert card['domain_label'] == '🎬 MV'
