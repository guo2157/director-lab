"""路由语料（RS0）：构造、录制与回放。

语料是「一句话 + 上下文 → 这一轮由谁接手」的回归集合，用途有三：
1. 重构前后行为对比（RS2 要求 handled_by / domain / intent 不回归）；
2. v2 理解步骤的目标对齐（RS3 的 target 列）；
3. 影子期线上差异复核的参照。

字段约定：
- `text`        用户原话
- `context`     上下文变体：plain（无项目）/ project（绑定项目）/ media_off（媒体关）
- `target`      重构后的期望：{intent_key, domain, action?}
- `known_wrong` True 表示 v1 现状与 target 不一致且已知（v2 必须改对）

回放规则（RS6 第二步）：v1 入口已删除，语料只剩 v2 门禁——
`test_chat_pipeline_v2.py` 断言 v2 的 turn_trace 对齐 `target`，
`known_wrong` 条目在 v2 下必须全部改对。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

CORPUS_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "chat_routing_corpus.yaml"


@dataclass
class Case:
    text: str
    context: str = "plain"
    target: dict = field(default_factory=dict)
    known_wrong: bool = False
    # 语义类用例的预设分类结果（模拟真实模型会给出的判断）。
    # 规则快路径能覆盖的（unsafe/返工/进度/流程/导航）不需要填。
    llm: dict | None = None

    @property
    def key(self) -> str:
        return f"{self.context}|{self.text}"


def load_corpus(path: Path | str | None = None) -> list[Case]:
    import yaml

    target = Path(path) if path else CORPUS_PATH
    if not target.exists():
        return []
    data = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    return [
        Case(
            text=item["text"],
            context=item.get("context", "plain"),
            target=item.get("target") or {},
            known_wrong=bool(item.get("known_wrong", False)),
            llm=item.get("llm"),
        )
        for item in data.get("cases", [])
    ]


def dump_corpus(cases: list[Case], path: Path | str | None = None) -> Path:
    import yaml

    target = Path(path) if path else CORPUS_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "note": "RS6 第二步：v1 快照 current 已清理；target 为重构目标，v2 门禁直接对齐 target。",
        "cases": [
            {
                "text": c.text,
                "context": c.context,
                "known_wrong": c.known_wrong,
                "target": c.target,
                "llm": c.llm,
            }
            for c in cases
        ],
    }
    target.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False, width=4096),
        encoding="utf-8",
    )
    return target


def trace_of(body: dict) -> dict:
    """从 /chat 响应里取出本轮追踪（缺失视为空 dict，便于断言语义）。"""
    return ((body.get("assistant_message") or {}).get("payload") or {}).get("turn_trace") or {}


def observed(trace: dict) -> dict:
    """把 turn_trace 收敛成语料里要断言的三元组。"""
    return {
        "handled_by": trace.get("handled_by"),
        "domain": trace.get("domain"),
        "intent": trace.get("intent"),
        "llm_calls": trace.get("llm_calls"),
    }


def dumps(row: dict) -> str:
    return json.dumps(row, ensure_ascii=False, sort_keys=True)


def stub_web_search() -> None:
    """把真实联网替换成固定失败结果（语料只关心路由，不关心搜索结果）。

    不替换的话：本地/CI 无网络时处理器抛异常→被 FX10a 回滚→落到 chat.main，
    录到的 handled_by 是假象；服务器上有代理时又会真的烧网络请求。
    """
    import app.services.search_service as search_mod

    def _fake(db, query, *, session_id=None, project_id=None):
        return {
            "status": "failed",
            "query": query,
            "error": "语料录制：跳过真实联网",
            "search_run_id": None,
        }

    search_mod.run_web_search = _fake


# 语料上下文 → 需要的运行环境
CONTEXT_MEDIA_ON = "media_on"
CONTEXT_PROJECT = "project"
CONTEXT_WORKFLOW_ASK_STYLE = "workflow_ask_style"


def apply_context_env(context: str, monkeypatch=None) -> None:
    """按上下文开关媒体对话（其余上下文按默认关闭处理）。"""
    import os

    from app.core.config import clear_settings_cache

    if context == CONTEXT_MEDIA_ON:
        if monkeypatch is not None:
            monkeypatch.setenv("DLAB_AGENT_MEDIA_CHAT_ENABLED", "true")
        else:
            os.environ["DLAB_AGENT_MEDIA_CHAT_ENABLED"] = "true"
    else:
        if monkeypatch is not None:
            monkeypatch.delenv("DLAB_AGENT_MEDIA_CHAT_ENABLED", raising=False)
        else:
            os.environ.pop("DLAB_AGENT_MEDIA_CHAT_ENABLED", None)
    clear_settings_cache()


def install_llm_stubs(canned: dict[str, dict] | None = None, monkeypatch=None):
    """只替换模型调用，**不替换 classify_intent**。

    这样 `apply_fast_path_rules`（unsafe / 返工 / 进度 / 流程 / 导航 / 查询规则）
    仍然真实执行，语料录到的才是真实路由，而不是「所有消息都 query」的桩假象。
    语义类用例通过 `canned`（文本 → 分类结果）模拟模型判断。
    """
    # 先把所有在 import 期绑定 LLMClient 的模块导进来，再打补丁：
    # 否则这些模块若在补丁生效期间才首次导入，会把替身类永久固化进去，
    # 污染同进程后续用例（曾导致 intent_router 拿到没有 chat_json 的替身）。
    import app.api.v1.agent as agent_mod
    import app.integrations.llm as llm_mod
    import app.services.intent_router  # noqa: F401
    import app.music.service  # noqa: F401
    import app.services.script_writing  # noqa: F401
    import app.services.video_workflow  # noqa: F401

    canned = canned or {}

    def _canned_for(user_text: str) -> dict:
        for text, payload in canned.items():
            if text and text in (user_text or ""):
                return payload
        return {"intent": "query", "domain": "drama", "confidence": 0.9, "reason": "语料默认"}

    class _StubLLM:
        def __init__(self, *args, **kwargs):
            pass

        def chat_json(self, system, user, **kwargs):
            return _canned_for(str(user))

        def chat(self, system, user, **kwargs):
            return "（语料）模型文本"

        def chat_messages(self, messages, **kwargs):
            return "（语料）普通回复"

    # 每个在 import 期绑定过 LLMClient 的模块都要单独替换：
    # `from ... import LLMClient` 是拷贝引用，只改 app.integrations.llm 不影响它们。
    import app.music.service as music_service
    import app.services.intent_router as ir_module

    targets = (llm_mod, agent_mod, ir_module, music_service)
    for module in targets:
        if monkeypatch is not None:
            monkeypatch.setattr(module, "LLMClient", _StubLLM, raising=False)
        else:
            module.LLMClient = _StubLLM
    return _StubLLM


def run_case_raw(client, db_mod, make_project, case: "Case") -> dict:
    """跑一条用例，返回原始 turn_trace（脚本/诊断用）。"""
    return _run_case_trace(client, db_mod, make_project, case)


def run_case(client, db_mod, make_project, case: "Case") -> dict:
    """跑一条用例：按上下文准备会话（必要时建项目、挂工作流阶段），发 /chat，返回 observed。"""
    return observed(run_case_raw(client, db_mod, make_project, case))


def _run_case_trace(client, db_mod, make_project, case: "Case") -> dict:
    from datetime import datetime

    apply_context_env(case.context)

    project_id = None
    session_db = db_mod.SessionLocal()
    try:
        if case.context in (CONTEXT_PROJECT, CONTEXT_WORKFLOW_ASK_STYLE):
            project_id = make_project(session_db)
    finally:
        session_db.close()

    payload = {"title": f"语料 {case.context}"}
    if project_id:
        payload["project_id"] = project_id
    created = client.post("/api/agent/sessions", json=payload)
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]

    if case.context == CONTEXT_WORKFLOW_ASK_STYLE:
        from app.models.agent import AgentSession
        from app.services import video_workflow as vw

        db = db_mod.SessionLocal()
        try:
            s = db.get(AgentSession, session_id)
            vw.set_workflow_state(
                db, s, {"stage": vw.STAGE_ASK_STYLE, "project_name": "小马过河"}
            )
        finally:
            db.close()

    resp = client.post(f"/api/agent/sessions/{session_id}/chat", json={"content": case.text})
    assert resp.status_code == 200, f"{case.text}: {resp.status_code} {resp.text}"
    return trace_of(resp.json())


def make_project_factory(db_mod):
    """返回「建一个最小可路由项目」的工厂（语料的 project 上下文用）。"""
    from datetime import datetime

    from app.models import Project, ids

    def _make(session) -> str:
        now = datetime.now()
        project = Project(
            id=ids.project_id(),
            name="语料项目",
            aspect_ratio="9:16",
            creation_type="script",
            status="active",
            created_at=now,
            updated_at=now,
        )
        session.add(project)
        session.commit()
        return project.id

    return _make


def stub_media_background_jobs() -> None:
    """屏蔽媒体处理器提交后起的后台线程（写歌词）。

    语料只验证路由：真实线程会去调模型，测试环境没配 Key 会抛异常，
    干扰用例结果（且与路由无关）。
    """
    import app.services.chat.music_handler as music_mod

    music_mod._run_lyrics_job = lambda *args, **kwargs: None
