"""短剧「下一步」动作（媒体对话 MC2b，计划 §7.5 / D12）。

按钮点击时前端发送 action=next_step、project_id、expected_stage：
- 后端按 derive_progress 的 current_stage 映射到确定性动作，不经过文本识别；
- expected_stage 与当前阶段不一致时不执行，回复最新阶段与新的按钮（防重复点击）；
- 需要审批的操作（合成 / 导出）沿用原审批流程，只创建申请不直接执行；
- 全流程不读取也不打开 Agent Runtime（D12），开关状态不影响结果。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.models import Project
from app.models.agent import AgentSession

# 阶段 → 可直接执行的确定性动作：
# - kind=tool：走 PIPELINE_TOOL_REGISTRY（含状态机门禁与审批判定）；
# - kind=batch_assets / batch_shots：复用对话内批量生成分支的判定文本。
_STAGE_ACTIONS: dict[str, dict] = {
    'select_range': {'kind': 'tool', 'key': 'analyze_script', 'label': '分析剧本'},
    'parse': {'kind': 'tool', 'key': 'confirm_parse', 'label': '确认解析结果'},
    'characters': {'kind': 'batch_assets', 'label': '生成资产图'},
    'scenes': {'kind': 'batch_assets', 'label': '生成资产图'},
    'assets_review': {
        'kind': 'batch_shots', 'text': '生成全部分镜图', 'label': '生成分镜图',
    },
    'keyframes': {
        'kind': 'batch_shots', 'text': '生成全部分镜图', 'label': '生成分镜图',
    },
    'clips': {
        'kind': 'batch_shots', 'text': '生成全部分镜视频', 'label': '生成分镜视频',
    },
    'compose': {'kind': 'tool', 'key': 'compose_video', 'label': '合成成片'},
    'export': {'kind': 'tool', 'key': 'export_video', 'label': '导出成片'},
}

# 无法自动执行的阶段：只给指引，不给出可执行按钮的假象
_STAGE_HINTS: dict[str, str] = {
    'estimate': (
        '项目还没有可用的剧本：请先保存剧本（也可用剧本创作辅助生成），'
        '再发起剧本一体化分析。'
    ),
    'audio': '视频已就绪，还有对白 / 旁白镜头缺少音频：请对我说「为第 N 镜生成配音」。',
    'done': '项目制作流程已完成，可到导出页查看成片。',
}


class _NextStepIntent:
    """只承载 _handle_pipeline_action 需要的字段，未定义属性回落 None。"""

    intent = 'pipeline'
    subcategory = None
    risk_level = 'low'
    confidence = 1.0

    def __init__(self, key: str, label: str) -> None:
        self.entities = {'pipeline_action': key}
        self.goal = '点击下一步：' + label

    def __getattr__(self, name: str):
        return None


@dataclass
class NextStepResult:
    """下一步执行结果：助手回复 + 该分支的 payload 附加字段。"""

    reply: str
    payload: dict = field(default_factory=dict)


def next_step_button(db: Session, session: AgentSession) -> dict | None:
    """当前项目的下一步按钮数据（会话未关联项目时返回 None）。

    按钮带回 expected_stage：点击后后端校验阶段是否仍然一致，防止重复点击
    把同一阶段动作执行两次（例如连点两下「分析剧本」）。
    数量与预计耗时只在能稳定推出时给出（分镜图 / 视频），其余阶段不编造数字。
    """
    if not session.project_id:
        return None
    from app.services.progress import derive_progress

    project = db.get(Project, session.project_id)
    if project is None:
        return None
    shot_total, shot_done, stage = derive_progress(db, project)
    action = _STAGE_ACTIONS.get(stage)
    button: dict = {
        'action': 'next_step',
        'project_id': project.id,
        'expected_stage': stage,
        'stage': stage,
        'label': action['label'] if action else '查看下一步',
        'executable': action is not None,
    }
    pending = max(shot_total - shot_done, 0)
    if action and action['kind'] == 'batch_shots' and pending:
        button['count'] = pending
        # 粗略估算：分镜图约 1.5 分钟 / 张，分镜视频约 5 分钟 / 段（仅用于按钮提示）
        per_item = 1.5 if stage in ('assets_review', 'keyframes') else 5.0
        button['eta_minutes'] = max(1, int(round(pending * per_item)))
    return button


def handle_next_step(
    db: Session,
    session: AgentSession,
    session_id: str,
    *,
    expected_stage: str | None = None,
    project_id: str | None = None,
) -> NextStepResult:
    """执行一次「下一步」：校验阶段 → 映射动作 → 调用确定性函数。"""
    if not session.project_id:
        return NextStepResult(
            '当前会话未关联项目，无法执行下一步。请先在右侧关联项目。',
            {'route_action': 'next_step', 'ok': False, 'reason': 'no_project'},
        )
    if project_id and project_id != session.project_id:
        return NextStepResult(
            '按钮所属项目与当前会话关联的项目不一致，已忽略本次操作。请刷新后重试。',
            {'route_action': 'next_step', 'ok': False, 'reason': 'project_mismatch'},
        )
    button = next_step_button(db, session) or {}
    current_stage = button.get('stage')
    if expected_stage and expected_stage != current_stage:
        return NextStepResult(
            '项目阶段已变化（现在是「' + str(current_stage) + '」），本次操作未执行，'
            '已为你刷新下一步按钮。',
            {
                'route_action': 'next_step',
                'ok': False,
                'reason': 'stage_changed',
                'next_step': button,
            },
        )
    action = _STAGE_ACTIONS.get(current_stage or '')
    if action is None:
        hint = _STAGE_HINTS.get(current_stage or '') or '当前阶段暂无自动可执行的下一步。'
        return NextStepResult(
            hint,
            {
                'route_action': 'next_step',
                'ok': False,
                'reason': 'no_action',
                'next_step': button,
            },
        )
    if action['kind'] == 'tool':
        # 流程工具统一走既有 _handle_pipeline_action：状态机门禁、审批判定、
        # 在途去重（409 job_in_flight）都沿用原逻辑，按钮与文字指令同源。
        from app.api.v1.agent import _handle_pipeline_action

        intent = _NextStepIntent(action['key'], action['label'])
        reply, extra = _handle_pipeline_action(db, session, session_id, intent, '')
        return NextStepResult(
            reply,
            {
                'route_action': 'next_step',
                **(extra or {}),
                'next_step': next_step_button(db, session),
            },
        )
    from app.api.v1.agent import _try_batch_generate_assets, _try_batch_generate_shots

    if action['kind'] == 'batch_assets':
        result = _try_batch_generate_assets(db, session, session_id, '生成全部资产')
    else:
        result = _try_batch_generate_shots(db, session, session_id, action['text'])
    if result is None:
        return NextStepResult(
            '当前没有可批量执行的目标（可能已在生成中），进度见任务卡片。',
            {
                'route_action': 'next_step',
                'ok': False,
                'reason': 'no_targets',
                'next_step': next_step_button(db, session),
            },
        )
    reply, extra = result
    return NextStepResult(
        reply,
        {
            'route_action': 'next_step',
            **(extra or {}),
            'next_step': next_step_button(db, session),
        },
    )


__all__ = ['NextStepResult', 'handle_next_step', 'next_step_button']
