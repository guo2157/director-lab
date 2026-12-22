"""RS3b+RS4 门禁：执行器注册表、chat() 无领域/意图分支、Runtime 开关位置。"""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

CHAT_DIR = Path(__file__).resolve().parents[1] / "app" / "services" / "chat"
AGENT_PY = Path(__file__).resolve().parents[1] / "app" / "api" / "v1" / "agent.py"

_BANNED_CHAT_IF_NAMES = {
    "domain",
    "intent",
    "action",
    "route_action",
    "control",
    "intent_key",
    "classify_intent",
    "decide_domain",
    "detect_control",
    "detect_budget_raise",
    "should_use_runtime",
}


def test_builtin_executor_registry_has_11_keys_and_rejects_duplicate():
    from app.services.chat.executors.builtin import _BUILTIN_KEYS, register_all
    from app.services.chat.executors.registry import ExecutorRegistry

    assert len(_BUILTIN_KEYS) == 11
    assert len(set(_BUILTIN_KEYS)) == 11
    reg = ExecutorRegistry()
    register_all(reg)
    assert set(reg.keys()) == set(_BUILTIN_KEYS)

    with pytest.raises(ValueError):
        reg.register("chat.answer", lambda ec: None)
    with pytest.raises(ValueError):
        reg.register("", lambda ec: None)


def test_unknown_intent_key_falls_back_to_chat_answer_with_trace():
    from app.services.chat.executors.registry import (
        ExecutorContext,
        ExecutorResult,
        ExecutorRegistry,
    )

    reg = ExecutorRegistry()
    called: list[ExecutorContext] = []

    def _answer(ec):
        called.append(ec)
        return ExecutorResult(turn_result="answered", handler_name="chat.answer")

    reg.register("chat.answer", _answer)
    turn = SimpleNamespace(trace={})
    ec = ExecutorContext(turn=turn, ctx=SimpleNamespace())
    result = reg.dispatch("mystery.intent", ec)

    assert result.turn_result == "answered"
    assert called == [ec]
    assert turn.trace["v2_executor"] == {
        "requested": "mystery.intent",
        "used": "chat.answer",
        "unknown": True,
    }


def _call_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            func = sub.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
        elif isinstance(sub, ast.Name):
            names.add(sub.id)
        elif isinstance(sub, ast.Attribute):
            names.add(sub.attr)
    return names


def test_runtime_switch_only_judged_in_drama_generate_executor():
    v2_source = (CHAT_DIR / "v2.py").read_text(encoding="utf-8")
    for token in (
        "agent_runtime_chat_enabled",
        "agent_runtime_router",
        "should_use_runtime",
        "detect_control",
        "detect_budget_raise",
    ):
        assert token not in v2_source, f"v2 主体不得直接判断 Runtime 开关/控制：{token}"

    builtin_path = CHAT_DIR / "executors" / "builtin.py"
    tree = ast.parse(builtin_path.read_text(encoding="utf-8"), filename=str(builtin_path))
    generate = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_exec_drama_generate"
    )
    assert "should_use_runtime" in _call_names(generate)
    generate_lines = set(range(generate.lineno, (generate.end_lineno or generate.lineno) + 1))
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        names = _call_names(node)
        for token in ("should_use_runtime", "agent_runtime_chat_enabled"):
            if token in names and node.name != "_exec_drama_generate":
                raise AssertionError(
                    f"Runtime 开关 {token} 只允许在 drama.generate 执行器内判断，"
                    f"却在 {node.name} 中出现"
                )
    # 模块顶层与分支里也不得出现（例如模块级 if）
    for lineno, line in enumerate(builtin_path.read_text(encoding="utf-8").splitlines(), 1):
        if lineno in generate_lines:
            continue
        assert "should_use_runtime" not in line, f"builtin.py:{lineno} 越界引用 should_use_runtime"
        assert "agent_runtime_chat_enabled" not in line, (
            f"builtin.py:{lineno} 越界引用 agent_runtime_chat_enabled"
        )


def test_executors_do_not_commit_or_spawn_threads():
    exec_dir = CHAT_DIR / "executors"
    violations: list[str] = []
    for path in sorted(exec_dir.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "commit":
                violations.append(f"{path.name}:{node.lineno} 调用 .commit()")
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "Thread"
                and isinstance(func.value, ast.Name)
                and func.value.id == "threading"
            ):
                violations.append(f"{path.name}:{node.lineno} 直接 threading.Thread(")
    assert not violations, "\n".join(violations)


def test_chat_entry_has_no_domain_or_intent_branches():
    tree = ast.parse(AGENT_PY.read_text(encoding="utf-8"), filename=str(AGENT_PY))
    chat_fn = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "chat"
    )
    violations: list[str] = []
    for node in ast.walk(chat_fn):
        if not isinstance(node, ast.If):
            continue
        for sub in ast.walk(node.test):
            if isinstance(sub, ast.Name) and sub.id in _BANNED_CHAT_IF_NAMES:
                violations.append(f"chat():{node.lineno} 分支引用 {sub.id}")
            elif isinstance(sub, ast.Attribute) and sub.attr in _BANNED_CHAT_IF_NAMES:
                violations.append(f"chat():{node.lineno} 分支引用 .{sub.attr}")
    assert not violations, "\n".join(violations)
    names = _call_names(chat_fn)
    assert "run_chat_v2" in names
    # RS6 第二步：旧入口 chat_v1 已删除，chat() 只走 v2，不得再出现 chat_v1 调用
    assert "chat_v1" not in names
    assert "classify_intent" not in names


def test_pipeline_v2_flag_defaults_to_true():
    from app.core.config import Settings

    assert Settings.model_fields["agent_chat_pipeline_v2"].default is True
