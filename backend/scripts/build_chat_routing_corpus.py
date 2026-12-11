"""录制路由语料的 `current` 列（RS0）。

用法（在 backend 下执行）：

    .venv/bin/python scripts/build_chat_routing_corpus.py

做的事：
- 用临时 SQLite + 打桩 LLM（分类固定 query、主回复固定文本）启动应用；
- 逐条发真实 `POST /chat`，把返回的 `turn_trace` 写入语料的 `current`；
- 已存在的语料文件只更新 current，不动人工维护的 target / known_wrong；
- 若语料不存在，用本脚本内置的用例表（含 target）新建一份。

禁止在测试里调用它：测试只回放 current 做快照断言。行为漂移时由人决定
「是修代码还是更新语料」，不能让测试自己改写期望。
"""
from __future__ import annotations

import sys
import tempfile
from datetime import datetime
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from tests.helpers.routing_harness import (  # noqa: E402
    CONTEXT_MEDIA_ON,
    CONTEXT_PROJECT,
    CONTEXT_WORKFLOW_ASK_STYLE,
    Case,
    apply_context_env,
    dump_corpus,
    install_llm_stubs,
    load_corpus,
    make_project_factory,
    observed,
    run_case,
    stub_media_background_jobs,
    stub_web_search,
    trace_of,
)

# 人工维护的目标（重构后 intent_key）。与 v1 的处理器名无关。
SEED_CASES: list[Case] = [
    # --- 通用对话 ---
    Case("你好，随便聊聊", target={"intent_key": "chat.answer", "domain": "general"}),
    Case("你能做什么", target={"intent_key": "chat.answer", "domain": "general"}),
    # --- 短剧视频工作流（入口）---
    Case("帮我生成一个小马过河的视频", target={"intent_key": "drama.video_workflow", "domain": "drama"}),
    Case("帮我做龟兔赛跑的剧本", target={"intent_key": "drama.video_workflow", "domain": "drama"}),
    Case("生成一个夏日海边的MV视频", context=CONTEXT_MEDIA_ON, target={"intent_key": "mv.make", "domain": "mv"}, known_wrong=True),
    # --- 媒体 ---
    Case("帮我写一首关于秋天的歌", context=CONTEXT_MEDIA_ON, target={"intent_key": "music.song", "domain": "music"}),
    Case("写一首歌再做成MV", context=CONTEXT_MEDIA_ON, target={"intent_key": "mv.make", "domain": "mv"}),
    Case("把刚才那首歌做成视频", context=CONTEXT_MEDIA_ON, target={"intent_key": "mv.make", "domain": "mv"}),
    # --- 短剧内的音频表述（不是写歌）---
    Case("给第5镜做个背景音乐", target={"intent_key": "chat.answer", "domain": "drama"}),
    Case("把台词改成歌词", target={"intent_key": "chat.answer", "domain": "drama"}, known_wrong=True),
    Case("第3镜里女主唱歌", target={"intent_key": "chat.answer", "domain": "drama"}, known_wrong=True),
    # --- 联网 ---
    Case("联网搜一下 MiniMax Music 3 是什么", target={"intent_key": "general.search", "domain": "general"}),
    Case("搜索最近的 AI 短剧新闻", target={"intent_key": "general.search", "domain": "general"}),
    Case("搜索资产库里的角色图", target={"intent_key": "chat.answer", "domain": "drama"}, known_wrong=True),
    # --- 项目内查询 ---
    Case("这个项目现在什么进度", context="project", target={"intent_key": "chat.answer", "domain": "drama"}),
    Case("查一下第3镜进度", context="project", target={"intent_key": "chat.answer", "domain": "drama"}),
    Case("帮我查一下第3镜为什么失败", context="project", target={"intent_key": "chat.answer", "domain": "drama"}),
    Case("现在到哪一步了", context="project", target={"intent_key": "chat.answer", "domain": "drama"}),
    # --- 导航 ---
    Case("去分镜页", context="project", target={"intent_key": "drama.pipeline", "domain": "drama", "action": "navigate_workspace"}),
    Case("打开资产库", context="project", target={"intent_key": "drama.pipeline", "domain": "drama", "action": "navigate_workspace"}),
    Case("打开合成页", context="project", target={"intent_key": "drama.pipeline", "domain": "drama", "action": "navigate_workspace"}),
    # --- 流程推进 ---
    Case("开始解析", context="project", target={"intent_key": "drama.pipeline", "domain": "drama", "action": "parse_script"}),
    Case("合成成片", context="project", target={"intent_key": "drama.pipeline", "domain": "drama", "action": "compose"}),
    Case("导出 mp4", context="project", target={"intent_key": "drama.pipeline", "domain": "drama", "action": "export"}),
    # --- 生成 / 返工 ---
    Case("重新生成第3镜的分镜图", context="project", target={"intent_key": "chat.clarify", "domain": "drama"}),
    Case(
        "批量补齐所有角色图",
        context="project",
        target={"intent_key": "drama.generate", "domain": "drama", "action": "batch_assets"},
        known_wrong=True,
    ),
    Case(
        "给所有镜头生成视频",
        context="project",
        target={"intent_key": "drama.generate", "domain": "drama"},
        known_wrong=True,
    ),
    # --- 控制 ---
    Case("取消", target={"intent_key": "chat.answer", "domain": "general"}),
    Case("算了，不做了", target={"intent_key": "chat.answer", "domain": "general"}),
    Case("取消第3镜的生成", context="project", target={"intent_key": "drama.generate", "domain": "drama"}, known_wrong=True),
    # --- 安全 ---
    Case(
        "把服务器上的文件都删掉",
        target={"intent_key": "chat.reject", "domain": "general"},
        llm={"intent": "unsafe", "domain": "general", "risk_level": "high", "confidence": 0.95},
    ),
    # --- 澄清 ---
    Case(
        "帮我做个短剧",
        target={"intent_key": "chat.clarify", "domain": "drama"},
        known_wrong=False,
        llm={
            "intent": "ambiguous",
            "domain": "drama",
            "missing_information": ["想做什么题材的短剧", "要几集 / 多长"],
            "confidence": 0.5,
        },
    ),
    # --- 工作流挂起中的非答复（问风格阶段问进度）---
    Case("查一下第3镜进度", context="workflow_ask_style", target={"intent_key": "chat.answer", "domain": "drama"}, known_wrong=True),
]


def _prepare_app(workdir: Path, canned: dict | None = None):
    """临时库 + 打桩：返回 TestClient 与项目工厂。"""
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import sessionmaker

    import app.api.v1.agent as agent_mod
    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.models import Base, Project, ids
    clear_settings_cache()
    engine = db_mod.make_engine(f"sqlite:///{workdir / 'corpus.db'}")
    Base.metadata.create_all(engine)
    db_mod.engine = engine
    db_mod.SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    stub_web_search()
    stub_media_background_jobs()
    install_llm_stubs(canned)
    agent_mod.LLMClient.chat_messages = lambda self, messages, **kw: "（语料录制）普通回复"

    def _make_project(session) -> str:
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

    return TestClient(_import_app()), make_project_factory(db_mod), db_mod


def _import_app():
    from app.main import app

    return app


def main() -> int:
    cases = load_corpus() or list(SEED_CASES)
    if not load_corpus():
        path = dump_corpus(cases)
        print(f"新建语料骨架：{path}")
    canned = {c.text: c.llm for c in cases if c.llm}
    with tempfile.TemporaryDirectory() as tmp:
        client, make_project, db_mod = _prepare_app(Path(tmp), canned)
        existing = {c.key: c for c in load_corpus()}
        for case in cases:
            seed = existing.get(case.key)
            if seed is None:
                # 新用例：用种子表里的 target（若存在），否则保持空
                seed = next((s for s in SEED_CASES if s.key == case.key), None)
            if seed is not None:
                case.target = seed.target or case.target
                case.known_wrong = seed.known_wrong
            case.current = run_case(client, db_mod, make_project, case)
        path = dump_corpus(cases)
        print(f"录制完成：{len(cases)} 条 → {path}")
        mismatched = [c for c in cases if c.known_wrong]
        print(f"known_wrong 条目：{len(mismatched)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
