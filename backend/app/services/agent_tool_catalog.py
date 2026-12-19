"""统一工具目录（Phase C C0）：Runtime 唯一的工具入口。

四套注册表（agent_tools / pipeline_tools / regen_tools / series_tools）各有自己的执行网关，
本模块**不合并、不搬迁**它们的实现，只提供一个只读门面：

- CatalogToolSpec：统一视图（原注册表字段透传 + Phase C 新增元数据）
- invoke()：按 source 分派到对应网关，并把结果规范化为 ToolResult
- get_spec() / raw_spec() / all_raw_specs()：供 Planner、Executor 读取
- inject_args()：服务端参数注入（session_id / project_id）

Phase C 新增元数据集中在 _CATALOG_OVERRIDES，不修改各原注册表的字典。
没有覆盖项的工具默认 execution_mode="sync"、produces=[]、verify="tool_ok"、
pipeline_action=None、pair_tool=None。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sqlalchemy.orm import Session

if TYPE_CHECKING:
    from app.services.agent_tool_impls import ToolResult

# ── 合法取值（校验用）─────────────────────────────────────────────────

# 执行模式：
#   sync             同步工具，执行完即终态
#   job              执行后创建 Job，进入 waiting_job
#   approval_request 工具本身只创建审批记录（如 request_generate）
EXECUTION_MODES = {"sync", "job", "approval_request"}

# 产物类型（C1/C8 用）：只允许这些取值
ALLOWED_PRODUCES = {
    "asset:character",
    "asset:scene",
    "asset:prop",
    "keyframe",
    "clip",
    "audio",
    "bgm",
    "sfx",
    "parse_version",
    "composition",
    "export",
}

# Verifier 规则名（C8 用）
VERIFY_RULES = {
    "tool_ok",
    "job_succeeded",
    "asset_current",
    "keyframe_current",
    "clip_current",
    "parse_confirmed",
    "composition_current",
    "export_exists",
}

# 来源标识
SOURCES = ("agent", "pipeline", "regen", "series")


# ── 覆盖表（Phase C 新增元数据）───────────────────────────────────────

_CATALOG_OVERRIDES: dict[str, dict] = {
    # --- 生成申请（只建审批，不建 Job、不消耗算力）---
    # 依据：agent_tool_impls.tool_request_generate 只写 AgentConfirmation，
    # 返回 confirmation_id；真正建 Job 的是 run_generate。
    "request_generate": {
        "execution_mode": "approval_request",
        "pair_tool": "run_generate",
        "produces": [],
        "verify": "tool_ok",
        "pipeline_action": None,
    },
    # 依据：agent_tool_impls.tool_batch_request_generate 逐实体建审批记录，
    # 批准后由审批执行接口逐条执行（没有单一配对工具）。
    "batch_request_generate": {
        "execution_mode": "approval_request",
        "pair_tool": None,
        "produces": [],
        "verify": "tool_ok",
        "pipeline_action": None,
    },
    # 依据：agent_tool_impls.tool_run_generate 创建 Job 并返回 job_id。
    # 产物类型取决于审批记录中的 target（资产/分镜图/视频/音频），
    # 因此 produces 留空，由 C8 依据 Job 参数判定。
    "run_generate": {
        "execution_mode": "job",
        "pair_tool": None,
        "produces": [],
        "verify": "job_succeeded",
        "pipeline_action": None,
    },
    # --- 流程工具 ---
    # 依据：pipeline_tools.tool_analyze_script 创建解析 Job 并返回 job_id。
    "analyze_script": {
        "execution_mode": "job",
        "produces": ["parse_version"],
        "verify": "job_succeeded",
        "pipeline_action": "analyze_script",
    },
    # 依据：pipeline_tools.tool_confirm_parse 同步落库实体/镜头，
    # 写入 project.current_parse_version_id 并把版本置 current。
    "confirm_parse": {
        "execution_mode": "sync",
        "produces": ["parse_version"],
        "verify": "parse_confirmed",
        "pipeline_action": "confirm_parse",
    },
    # 依据：pipeline_tools.tool_compose_video 创建合成 Job（job_type="compose"）。
    "compose_video": {
        "execution_mode": "job",
        "produces": ["composition"],
        "verify": "composition_current",
        "pipeline_action": "compose_video",
    },
    # 依据：pipeline_tools.tool_export_video 创建导出 Job（job_type="export"）。
    "export_video": {
        "execution_mode": "job",
        "produces": ["export"],
        "verify": "export_exists",
        "pipeline_action": "export_video",
    },
    # 依据：pipeline_tools.tool_save_script 同步写 ScriptVersion。
    "save_script": {
        "execution_mode": "sync",
        "produces": [],
        "verify": "tool_ok",
        "pipeline_action": "save_script",
    },
    # 依据：pipeline_tools.tool_create_project 同步建项目，流程起点。
    "create_project": {
        "execution_mode": "sync",
        "produces": [],
        "verify": "tool_ok",
        "pipeline_action": None,
    },
    # --- 返工工具 ---
    # 依据：regen_tools.tool_regenerate_asset 走资产重新生成 API，返回 job_id，
    # 结果落候选版本（需采纳才生效）。
    "regenerate_asset": {
        "execution_mode": "job",
        "produces": [],
        "verify": "job_succeeded",
        "pipeline_action": "generate_character",
    },
    # 依据：regen_tools.tool_regenerate_shot 走重新生成工作台，返回 job_id。
    # 动作键随 target 变化（keyframe → generate_keyframe / clip → generate_clip），
    # 因此 pipeline_action 留空，由调用方按 target 决定。
    "regenerate_shot": {
        "execution_mode": "job",
        "produces": [],
        "verify": "job_succeeded",
        "pipeline_action": None,
    },
    # 依据：regen_tools.tool_replace_asset 同步原地覆盖文件，无 Job。
    "replace_asset": {
        "execution_mode": "sync",
        "produces": [],
        "verify": "tool_ok",
        "pipeline_action": None,
    },
    # 依据：regen_tools.tool_adopt_candidate 同步切换生效版本，无 Job。
    "adopt_candidate": {
        "execution_mode": "sync",
        "produces": [],
        "verify": "tool_ok",
        "pipeline_action": None,
    },
    # 依据：agent_tools.tool_request_style_update 只建审批记录。
    "request_style_update": {
        "execution_mode": "approval_request",
        "pair_tool": "run_style_update",
        "produces": [],
        "verify": "tool_ok",
        "pipeline_action": None,
    },
    # 依据：agent_tools.tool_run_style_update 同步落库风格配置。
    "run_style_update": {
        "execution_mode": "sync",
        "produces": [],
        "verify": "tool_ok",
        "pipeline_action": None,
    },
    # --- 系列（连续集）工具：独立 series_tools，并入目录作为第四来源表 ---
    # 依据：series_tools.tool_continue_episode 创建/定位剧集并启动续写 Task。
    "continue_episode": {
        "execution_mode": "job",
        "produces": [],
        "verify": "job_succeeded",
        "pipeline_action": None,
    },
    # 依据：series_tools.tool_batch_analysis_series 创建 series_batch_analysis Job。
    "batch_analysis_series": {
        "execution_mode": "job",
        "produces": [],
        "verify": "job_succeeded",
        "pipeline_action": None,
    },
    # 依据：series_tools.tool_render_series_assets 审批后创建 series_render_entities Job。
    "render_series_assets": {
        "execution_mode": "job",
        "produces": [],
        "verify": "job_succeeded",
        "pipeline_action": None,
    },
}
# 其余工具（查询类、记忆类、list_candidates、query_parse_status、
# get_pipeline_status 等）全部走默认值：execution_mode="sync"、
# produces=[]、verify="tool_ok"、pipeline_action=None，无需逐条覆盖。


# ── 数据类 ────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class CatalogToolSpec:
    """工具的只读统一视图。"""

    name: str
    source: str                     # agent / pipeline / regen / series
    description: str
    input_model: object | None
    risk_level: str
    requires_approval: bool
    permission: str
    idempotent: bool
    timeout_seconds: int
    max_retries: int
    preconditions: list[str] = field(default_factory=list)
    # Phase C 新增元数据
    execution_mode: str = "sync"
    produces: list[str] = field(default_factory=list)
    verify: str = "tool_ok"
    pipeline_action: str | None = None
    output_schema: object | None = None
    pair_tool: str | None = None

    @property
    def is_high_risk(self) -> bool:
        return self.risk_level == "high"

    @property
    def needs_approval(self) -> bool:
        """需要审批：注册表标记 OR 高风险。"""
        return bool(self.requires_approval or self.is_high_risk)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "source": self.source,
            "description": self.description,
            "risk_level": self.risk_level,
            "requires_approval": self.requires_approval,
            "permission": self.permission,
            "idempotent": self.idempotent,
            "timeout_seconds": self.timeout_seconds,
            "max_retries": self.max_retries,
            "preconditions": list(self.preconditions),
            "execution_mode": self.execution_mode,
            "produces": list(self.produces),
            "verify": self.verify,
            "pipeline_action": self.pipeline_action,
            "pair_tool": self.pair_tool,
        }


# ── 目录构建 ──────────────────────────────────────────────────────────

def _source_registries() -> dict[str, dict]:
    """取四套注册表的当前快照（延迟导入，避免循环依赖）。

    每次都重新读取模块属性，测试用 monkeypatch.setitem 注册的临时工具
    才会出现在目录里。
    """
    from app.services import agent_tools, pipeline_tools, regen_tools, series_tools

    return {
        "agent": agent_tools.TOOL_REGISTRY,
        "pipeline": pipeline_tools.PIPELINE_TOOL_REGISTRY,
        "regen": regen_tools.REGEN_TOOL_REGISTRY,
        "series": series_tools.SERIES_TOOL_REGISTRY,
    }


def _make_spec(name: str, source: str, raw: dict) -> CatalogToolSpec:
    override = _CATALOG_OVERRIDES.get(name) or {}
    preconditions = [
        getattr(fn, "__name__", str(fn)) for fn in (raw.get("preconditions") or [])
    ]
    return CatalogToolSpec(
        name=name,
        source=source,
        description=raw.get("description", ""),
        input_model=raw.get("input_model"),
        risk_level=raw.get("risk_level", "low"),
        requires_approval=bool(raw.get("requires_approval", False)),
        permission=raw.get("permission", "read"),
        idempotent=bool(raw.get("idempotent", True)),
        timeout_seconds=int(raw.get("timeout_seconds", 30)),
        max_retries=int(raw.get("max_retries", 0)),
        preconditions=preconditions,
        execution_mode=override.get("execution_mode", "sync"),
        produces=list(override.get("produces", [])),
        verify=override.get("verify", "tool_ok"),
        pipeline_action=override.get("pipeline_action"),
        output_schema=override.get("output_schema"),
        pair_tool=override.get("pair_tool"),
    )


def build_catalog(sources: dict[str, dict] | None = None) -> dict[str, CatalogToolSpec]:
    """构建 name → CatalogToolSpec。多套注册表重名时抛 ValueError。"""
    registries = sources if sources is not None else _source_registries()
    catalog: dict[str, CatalogToolSpec] = {}
    for source in SOURCES:
        registry = registries.get(source) or {}
        for name, raw in registry.items():
            if name in catalog:
                raise ValueError(
                    f"工具名冲突：'{name}' 同时存在于 {catalog[name].source} 与 {source} 注册表"
                )
            catalog[name] = _make_spec(name, source, raw)
    return catalog


def catalog_specs() -> dict[str, CatalogToolSpec]:
    """当前目录快照（每次重建，保证测试注入的临时工具可见）。"""
    return build_catalog()


def get_spec(name: str) -> CatalogToolSpec | None:
    return catalog_specs().get(name)


def tool_names() -> list[str]:
    return sorted(catalog_specs())


def has_tool(name: str) -> bool:
    return name in catalog_specs()


def raw_spec(name: str) -> dict | None:
    """原注册表 spec（字段透传用，例如 input_model / preconditions 函数对象）。"""
    spec = get_spec(name)
    if spec is None:
        return None
    return (_source_registries().get(spec.source) or {}).get(name)


def all_raw_specs() -> dict[str, dict]:
    """合并四套注册表原 spec 的副本（Planner 校验与工具筛选用）。

    重名时与 build_catalog 同样抛 ValueError。
    """
    registries = _source_registries()
    merged: dict[str, dict] = {}
    for source in SOURCES:
        for name, raw in (registries.get(source) or {}).items():
            if name in merged:
                raise ValueError(f"工具名冲突：'{name}' 同时存在于多套注册表")
            merged[name] = raw
    return merged


def inject_args(
    name: str,
    args: dict | None,
    *,
    session_id: str | None = None,
    project_id: str | None = None,
) -> dict:
    """服务端参数注入：会话 / 项目由服务端覆盖。

    只有工具的 input_model 声明了对应字段时才注入。
    """
    out = dict(args or {})
    spec = get_spec(name)
    input_model = spec.input_model if spec else None
    fields = set(getattr(input_model, "model_fields", {}) or {})
    if session_id is not None and "session_id" in fields:
        out["session_id"] = session_id
    if project_id is not None and "project_id" in fields:
        out["project_id"] = project_id
    return out


# ── 执行分派 ──────────────────────────────────────────────────────────

def _normalize(result: object) -> ToolResult:
    """把网关返回值规范化为 ToolResult（三套网关当前返回同一类型）。"""
    from app.services.agent_tool_impls import ToolResult

    if isinstance(result, ToolResult):
        return result
    if isinstance(result, dict):
        return ToolResult(
            ok=bool(result.get("ok")),
            data=result.get("data"),
            error_code=result.get("error_code"),
            error_message=result.get("error_message"),
            duration_ms=int(result.get("duration_ms") or 0),
        )
    return ToolResult(ok=False, error_code="tool_internal_error", error_message="工具执行失败")


def invoke(
    db: Session, name: str, /, *, approved: bool = False, **kwargs
) -> ToolResult:
    """按 source 分派到对应网关执行。

    只做分派与结果规范化，不绕过任何网关的策略门禁（审批 / 前置条件 / 状态机）。

    name 为位置参数（positional-only）：create_project 的业务参数本身就叫 name，
    关键字展开时必须能作为 kwargs 传入。
    """
    from app.services.agent_tool_impls import ToolResult

    spec = get_spec(name)
    if spec is None:
        return ToolResult(
            ok=False, error_code="tool_not_found", error_message=f"未注册的工具: {name}"
        )
    if spec.source == "agent":
        from app.services import agent_tools

        return _normalize(agent_tools.execute_tool(db, name, approved=approved, **kwargs))
    if spec.source == "pipeline":
        from app.services import pipeline_tools

        # 注意：pipeline 网关形参名是 tool_name（create_project 的业务参数叫 name）
        return _normalize(
            pipeline_tools.execute_pipeline_tool(db, name, approved=approved, **kwargs)
        )
    if spec.source == "series":
        from app.services import series_tools

        return _normalize(
            series_tools.execute_series_tool(db, name, approved=approved, **kwargs)
        )
    from app.services import regen_tools

    return _normalize(regen_tools.execute_regen_tool(db, name, approved=approved, **kwargs))
