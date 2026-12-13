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
    return biz_error(code="series_not_found", http=404, message="系列不存在")


def series_episode_not_found() -> HTTPException:
    return biz_error(code="episode_not_found", http=404, message="剧集不存在")


def series_episode_conflict(message: str = "该集号已存在") -> HTTPException:
    return biz_error(code="episode_number_conflict", http=409, message=message)


def series_state_version_conflict(message: str) -> HTTPException:
    return biz_error(code="series_state_version_conflict", http=409, message=message)


def series_script_not_found() -> HTTPException:
    return biz_error(code="series_script_not_found", http=404, message="剧本版本不存在")


def series_script_status_conflict(message: str) -> HTTPException:
    return biz_error(code="series_script_status_conflict", http=409, message=message)


def series_context_unavailable(message: str) -> HTTPException:
    """上下文构建失败：不使用空上下文假装成功。"""
    return biz_error(code="series_context_unavailable", http=409, message=message)


def series_bible_not_found() -> HTTPException:
    return biz_error(code="series_bible_not_found", http=404, message="系列设定不存在")


def plot_thread_not_found() -> HTTPException:
    return biz_error(code="plot_thread_not_found", http=404, message="剧情线不存在")


# --- 系列重构：流程门禁错误（统一带 next_action，供前端直接跳转） ---


def series_gate_error(
    code: str, message: str, *, http: int = 409, next_action: dict | None = None, **extra
) -> HTTPException:
    detail_extra = dict(extra)
    if next_action is not None:
        detail_extra["next_action"] = next_action
    return biz_error(code=code, http=http, message=message, **detail_extra)


def series_not_ready(missing: list[str] | None = None, next_action: dict | None = None) -> HTTPException:
    return series_gate_error(
        "SERIES_NOT_READY",
        "系列故事设定还没达到确认门槛，请先补全设定",
        http=409,
        missing=missing or [],
        next_action=next_action,
    )


def series_archived(next_action: dict | None = None) -> HTTPException:
    return series_gate_error("SERIES_ARCHIVED", "系列已归档，不能继续创作", next_action=next_action)


def first_episode_required(next_action: dict | None = None) -> HTTPException:
    return series_gate_error(
        "FIRST_EPISODE_REQUIRED", "请先创作第 1 集，再续写下一集", next_action=next_action
    )


def first_episode_exists(next_action: dict | None = None) -> HTTPException:
    return series_gate_error(
        "FIRST_EPISODE_EXISTS", "第 1 集已存在，请使用续写或审核流程", next_action=next_action
    )


def previous_episode_not_confirmed(episode_number: int, next_action: dict | None = None) -> HTTPException:
    return series_gate_error(
        "PREVIOUS_EPISODE_NOT_CONFIRMED",
        f"第 {episode_number} 集剧本还没确认，不能续写下一集",
        http=409,
        episode_number=episode_number,
        next_action=next_action,
    )


def episode_sequence_invalid(expected: int, actual: int, next_action: dict | None = None) -> HTTPException:
    return series_gate_error(
        "EPISODE_SEQUENCE_INVALID",
        f"集号必须按顺序创作：期望第 {expected} 集，收到第 {actual} 集",
        http=422,
        expected_episode_number=expected,
        actual_episode_number=actual,
        next_action=next_action,
    )


def episode_already_running(task_id: str | None, next_action: dict | None = None) -> HTTPException:
    return series_gate_error(
        "EPISODE_ALREADY_RUNNING",
        "该集已有生成任务在运行，请等待完成",
        http=409,
        task_id=task_id,
        next_action=next_action,
    )


def impact_review_required(detail: dict | None = None, next_action: dict | None = None) -> HTTPException:
    return series_gate_error(
        "IMPACT_REVIEW_REQUIRED",
        "本集后面还有已确认的剧集，需要先确认影响分析",
        http=409,
        impact=detail or {},
        next_action=next_action,
    )


def facts_not_extracted(next_action: dict | None = None) -> HTTPException:
    return series_gate_error(
        "FACTS_NOT_EXTRACTED",
        "剧本还没完成剧情事实抽取，确认前请先抽取",
        next_action=next_action,
    )


def empty_facts_confirm_required(next_action: dict | None = None) -> HTTPException:
    return series_gate_error(
        "EMPTY_FACTS_CONFIRM_REQUIRED",
        "本集没有抽取到任何剧情事实，确认需要二次确认",
        http=409,
        next_action=next_action,
    )


def risk_override_required(issues: list[dict], next_action: dict | None = None) -> HTTPException:
    return series_gate_error(
        "RISK_OVERRIDE_REQUIRED",
        "存在阻断级连续性问题，需要明确「了解风险，仍继续」",
        http=409,
        issues=issues,
        next_action=next_action,
    )


def series_aspect_ratio_locked() -> HTTPException:
    return biz_error(
        code="ASPECT_RATIO_LOCKED",
        http=409,
        message="第 1 集已经开始制作，画幅不能再修改",
    )
