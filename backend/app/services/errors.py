"""业务错误：与 API.md §2 错误码表对齐。

路由层用 raise biz_error(code=..., http=..., message=...) 抛出，
全局异常处理器统一转换为 {"detail": {"code", "message", ...}} 结构。
"""
from fastapi import HTTPException


def biz_error(*, code: str, http: int, message: str, **extra) -> HTTPException:
    detail = {"code": code, "message": message}
    detail.update(extra)
    return HTTPException(status_code=http, detail=detail)


def AppError(code: str, message: str, http: int, **extra) -> HTTPException:
    """兼容构造：位置参数 (code, message, http)，等价 biz_error。"""
    return biz_error(code=code, http=http, message=message, **extra)


# --- 常用错误快捷构造 ---

def project_not_found() -> HTTPException:
    return biz_error(code="project_not_found", http=404, message="项目不存在")


def scene_not_found() -> HTTPException:
    return biz_error(code="scene_not_found", http=404, message="场景不存在")


def shot_not_found() -> HTTPException:
    return biz_error(code="shot_not_found", http=404, message="镜头不存在")


def character_not_found() -> HTTPException:
    return biz_error(code="character_not_found", http=404, message="角色不存在")


def prop_not_found() -> HTTPException:
    return biz_error(code="prop_not_found", http=404, message="道具不存在")


def invalid_state_transition(message: str) -> HTTPException:
    return biz_error(code="invalid_state_transition", http=409, message=message)
def script_version_not_found() -> HTTPException:
    return biz_error(code="script_version_not_found", http=404, message="剧本版本不存在")
def script_version_conflict(message: str = "剧本版本与确认版本不一致") -> HTTPException:
    return biz_error(code="script_version_conflict", http=409, message=message)
def estimate_not_found() -> HTTPException:
    return biz_error(code="estimate_not_found", http=404, message="评估记录不存在")
def parse_version_not_found() -> HTTPException:
    return biz_error(code="parse_version_not_found", http=404, message="解析版本不存在")
def parse_version_conflict(message: str = "当前解析版本已变化，请刷新差异后重试") -> HTTPException:
    return biz_error(code="parse_version_conflict", http=409, message=message)
def job_not_found() -> HTTPException:
    return biz_error(code="job_not_found", http=404, message="任务不存在")


def invalid_request(message: str) -> HTTPException:
    return biz_error(code="invalid_request", http=400, message=message)


def asset_in_use(message: str) -> HTTPException:
    return biz_error(code="asset_in_use", http=409, message=message)


# --- 系列化创作（Series / Episode）---


def series_not_found() -> HTTPException:
    return biz_error(code="series_not_found", http=404, message="连续集不存在")


def series_episode_not_found() -> HTTPException:
    return biz_error(code="episode_not_found", http=404, message="剧集不存在")


def series_episode_conflict(message: str = "该集号已存在") -> HTTPException:
    return biz_error(code="episode_number_conflict", http=409, message=message)


def series_state_version_conflict(message: str) -> HTTPException:
    return biz_error(code="series_state_version_conflict", http=409, message=message)


def series_script_not_found() -> HTTPException:
    return biz_error(code="series_script_not_found", http=404, message="剧本版本不存在")


def series_script_not_checked(message: str = "本集剧本尚未通过代码检查并确认，不能开始分析") -> HTTPException:
    return biz_error(code="series_script_not_checked", http=409, message=message)


def series_script_status_conflict(message: str) -> HTTPException:
    return biz_error(code="series_script_status_conflict", http=409, message=message)


def series_context_unavailable(message: str) -> HTTPException:
    """上下文构建失败：不使用空上下文假装成功。"""
    return biz_error(code="series_context_unavailable", http=409, message=message)


def series_bible_not_found() -> HTTPException:
    return biz_error(code="series_bible_not_found", http=404, message="连续集设定不存在")


def plot_thread_not_found() -> HTTPException:
    return biz_error(code="plot_thread_not_found", http=404, message="剧情线不存在")


def series_script_hash_mismatch(message: str = "连续集剧本与项目剧本正文哈希不一致") -> HTTPException:
    """两套 ScriptVersion 映射校验失败：禁止排解析任务，避免下游基于错误正文生产。"""
    return biz_error(code="series_script_hash_mismatch", http=400, message=message)


def series_script_empty(message: str = "剧本正文不能为空") -> HTTPException:
    return biz_error(code="series_script_empty", http=400, message=message)


def series_script_too_long(message: str) -> HTTPException:
    return biz_error(code="series_script_too_long", http=400, message=message)


def series_script_split_conflict(message: str) -> HTTPException:
    """自动拆分落库冲突（起点集已有剧本 / 目标集号已被占用）。"""
    return biz_error(code="series_script_split_conflict", http=409, message=message)


def series_archived(message: str = "连续集已归档，请先恢复后再操作") -> HTTPException:
    return biz_error(code="series_archived", http=409, message=message)


def series_knowledge_proposal_not_found() -> HTTPException:
    return biz_error(
        code="series_knowledge_proposal_not_found", http=404, message="知识提案不存在"
    )


def series_knowledge_base_conflict(message: str) -> HTTPException:
    """base_bible_version 已变化：要求刷新 Diff，不静默覆盖并发更新。"""
    return biz_error(code="series_knowledge_base_conflict", http=409, message=message)


def series_knowledge_proposal_status_conflict(message: str) -> HTTPException:
    return biz_error(
        code="series_knowledge_proposal_status_conflict", http=409, message=message
    )


def series_episode_order_conflict(message: str) -> HTTPException:
    """前序集尚未确认：正式剧情 / 正式知识不得跳集写入。"""
    return biz_error(code="series_episode_order_conflict", http=409, message=message)


def series_analysis_in_progress(message: str) -> HTTPException:
    return biz_error(code="series_analysis_in_progress", http=409, message=message)


# --- 系列公共资产库（V5）---


def series_asset_not_found() -> HTTPException:
    return biz_error(code="series_asset_not_found", http=404, message="连续集公共资产不存在")


def series_asset_variant_not_found() -> HTTPException:
    return biz_error(
        code="series_asset_variant_not_found", http=404, message="连续集资产变体不存在"
    )


def series_asset_proposal_not_found() -> HTTPException:
    return biz_error(
        code="series_asset_proposal_not_found", http=404, message="资产匹配提案不存在"
    )


def series_asset_name_conflict(message: str) -> HTTPException:
    """系列内已存在同名 active 身份：不按名称自动合并，必须用户显式选择。"""
    return biz_error(code="series_asset_name_conflict", http=409, message=message)


def series_asset_library_conflict(message: str) -> HTTPException:
    """asset_library_version 已变化：要求刷新后重试，不静默覆盖并发更新。"""
    return biz_error(code="series_asset_library_version_conflict", http=409, message=message)


def series_asset_proposal_status_conflict(message: str) -> HTTPException:
    return biz_error(
        code="series_asset_proposal_status_conflict", http=409, message=message
    )


def series_asset_status_conflict(message: str) -> HTTPException:
    return biz_error(code="series_asset_status_conflict", http=409, message=message)


def series_asset_project_missing(message: str) -> HTTPException:
    return biz_error(code="series_asset_project_missing", http=409, message=message)


def series_asset_project_asset_missing(message: str) -> HTTPException:
    """新增公共资产需要可挂接的本集 Project 资产（先完成制作解析/资产产出）。"""
    return biz_error(
        code="series_asset_project_asset_missing", http=409, message=message
    )


def series_assets_not_ready(message: str) -> HTTPException:
    """资产出图 → 存入公共资产库尚未全部完成，禁止进入批量分析与单集制作。"""
    return biz_error(code="series_assets_not_ready", http=409, message=message)


def series_script_version_changed(message: str = "剧本版本已变化，请刷新匹配结果后再确认") -> HTTPException:
    return biz_error(code="script_version_changed", http=409, message=message)
