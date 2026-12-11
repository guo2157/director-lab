"""FX10b：会话摘要必须跟随会话所选模型。

改造前 maybe_compress_session 固定用 `LLMClient()` 的默认模型：用户把会话切到
另一个模型后，摘要仍由默认模型生成，与主对话口径不一致（不同的上下文长度、
不同的措辞与抽取倾向），排查问题时容易被当成「模型答非所问」。
"""
from __future__ import annotations

import pytest
from sqlalchemy.orm import sessionmaker

from app.models import Base
from app.models.agent import AgentMessage, AgentSession
from app.models.ids import agent_message_id
from app.services import session_memory


@pytest.fixture()
def db(tmp_path):
    from app.core.database import make_engine

    engine = make_engine("sqlite:///" + str(tmp_path / "fx10b.db"))
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    yield session
    session.close()


@pytest.fixture()
def session_with_history(db):
    s = AgentSession(id="ags_fx10b", title="摘要模型", model="glm-5.4-flash")
    db.add(s)
    db.commit()
    for i in range(1, session_memory.SUMMARY_TRIGGER_THRESHOLD + 2):
        db.add(
            AgentMessage(
                id=agent_message_id(),
                session_id=s.id,
                role="user" if i % 2 else "assistant",
                content=f"第 {i} 条历史消息",
                seq=i,
            )
        )
    db.commit()
    return s


def test_摘要压缩使用会话所选模型(db, session_with_history, monkeypatch):
    seen: list[dict] = []

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            seen.append({"args": args, "kwargs": kwargs})

        def chat(self, system: str, user: str, json_mode: bool = False) -> str:
            return "压缩后的摘要"

    monkeypatch.setattr(session_memory, "LLMClient", _FakeClient)

    triggered = session_memory.maybe_compress_session(db, session_with_history, window_first_seq=10**6)
    assert triggered is True
    assert seen and seen[0]["kwargs"].get("model") == "glm-5.4-flash"
    assert session_with_history.summary == "压缩后的摘要"


def test_会话没有指定模型时回退默认(db, session_with_history, monkeypatch):
    session_with_history.model = None
    db.commit()
    seen: list[dict] = []

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            seen.append({"args": args, "kwargs": kwargs})

        def chat(self, system: str, user: str, json_mode: bool = False) -> str:
            return "摘要"

    monkeypatch.setattr(session_memory, "LLMClient", _FakeClient)
    assert session_memory.maybe_compress_session(db, session_with_history, window_first_seq=10**6)
    # 没有会话模型时不显式传，交给 LLMClient 的默认解析（配置 / 启用实例）
    assert seen[0]["kwargs"].get("model") is None
