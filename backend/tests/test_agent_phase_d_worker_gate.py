"""Phase D D5 验收：Worker 侧审核门禁已降级（2026-12 起审核结论仅留痕）。

背景：assets_gate 与 keyframe_gate 不再把审核结论作为生成前置门禁，
审核只用于留痕与进度展示。Worker 侧原本再用 review_gate 兜底一次，
但两个上游门禁都不再产出审核类阻断原因后，该兜底恒返回 None，
成为死代码，已于本轮删除（AG-64）。

覆盖：
- app.services.review_gate 模块已删除，无法再被导入；
- executor 源码中不再引用 check_job_against_review_gate / review_gate_blocked；
- 资产就绪门禁（缺图 / 失效 / 文件缺失）不受本次降级影响；
- Replanner 仍把历史错误码 job_failed:review_gate_blocked 映射为 WAIT_USER。
"""
from __future__ import annotations

import importlib.util
import inspect

from app.services.replanner import ErrorContext, ReplanAction, classify_error
from app.worker import executor as ex_mod


def test_review_gate_module_removed():
    """恒返回 None 的 review_gate 兜底模块已随 A 方案降级删除。"""
    assert importlib.util.find_spec("app.services.review_gate") is None


def test_executor_no_longer_references_review_gate():
    """执行器不再有审核门禁兜底分支：生成不会因审核结论被判定失败。"""
    source = inspect.getsource(ex_mod)
    assert "check_job_against_review_gate" not in source
    assert "review_gate_blocked" not in source


def test_executor_keeps_assets_ready_gate():
    """资产就绪门禁仍保留：降级只针对审核结论，缺图 / 失效 / 文件缺失照旧拦截。"""
    source = inspect.getsource(ex_mod)
    assert "evaluate_assets_gate" in source


def test_replanner_maps_review_gate_blocked_to_wait_user():
    """历史 job_failed:review_gate_blocked 仍按前缀映射到 WAIT_USER，不自动重试。"""
    action = classify_error(
        ErrorContext(step_id="s1", error_code="job_failed:review_gate_blocked")
    )
    assert action == ReplanAction.WAIT_USER
