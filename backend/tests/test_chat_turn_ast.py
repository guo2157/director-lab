"""RS2 AST 门禁：chat 链路不得旁路提交或自行起线程。"""
from __future__ import annotations

import ast
from pathlib import Path

CHAT_DIR = Path(__file__).resolve().parents[1] / "app" / "services" / "chat"

# 允许的内部实现：歌词后台任务执行器/启动器，以及唯一提交点 ChatTurn.commit
_ALLOWED_MODULE_FUNCS = {"_run_lyrics_job", "_spawn_lyrics_thread"}
_ALLOWED_METHODS = {("ChatTurn", "commit")}


def _collect_violations() -> list[str]:
    violations: list[str] = []
    files = sorted(CHAT_DIR.rglob("*.py"))
    assert files, "services/chat 下未找到可扫描的 Python 文件"

    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

        class _Visitor(ast.NodeVisitor):
            def __init__(self) -> None:
                self.func_stack: list[str] = []
                self.class_stack: list[str] = []

            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                self.class_stack.append(node.name)
                self.generic_visit(node)
                self.class_stack.pop()

            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                self.func_stack.append(node.name)
                self.generic_visit(node)
                self.func_stack.pop()

            visit_AsyncFunctionDef = visit_FunctionDef

            def _allowed(self) -> bool:
                if not self.func_stack:
                    return False
                name = self.func_stack[-1]
                if name in _ALLOWED_MODULE_FUNCS and not self.class_stack:
                    return True
                return bool(self.class_stack) and (
                    self.class_stack[-1],
                    name,
                ) in _ALLOWED_METHODS

            def visit_Call(self, node: ast.Call) -> None:
                func = node.func
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr == "commit"
                    and not self._allowed()
                ):
                    violations.append(
                        f"{path.relative_to(CHAT_DIR)}:{node.lineno} "
                        f"调用 .commit()（仅允许 {_ALLOWED_METHODS} / {_ALLOWED_MODULE_FUNCS}）"
                    )
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr == "Thread"
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "threading"
                    and not self._allowed()
                ):
                    violations.append(
                        f"{path.relative_to(CHAT_DIR)}:{node.lineno} "
                        f"直接 threading.Thread(（仅允许 {_ALLOWED_MODULE_FUNCS}）"
                    )
                self.generic_visit(node)

        _Visitor().visit(tree)
    return violations


def test_chat服务不允许旁路commit或直接起线程():
    violations = _collect_violations()
    assert not violations, "\n".join(violations)
