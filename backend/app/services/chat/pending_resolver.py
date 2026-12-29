"""待确认卡统一裁决器（媒体对话计划 MC2：P25 / P26）。

设计要点：
- 文字路径（chat() 的 _handle_pending_confirmation）与按钮路径
  （POST /reviews/{id}/resolve）共用同一个 PendingResolver.apply()，
  避免两条路径的后续推进逻辑漂移；
- 落状态统一走 review_confirmation.resolve（P26：不再自行提交事务，
  提交由调用方负责）；
- 短剧的后续推进（保存剧本 + 阶段推进 / 修改后重开确认卡）原样搬自
  _handle_pending_confirmation，行为保持不变；
- 音乐 / MV 领域分别委托 music_handler / mv_handler 推进（MC4 / MC5），
  不进入短剧流程。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.models.agent import AgentConfirmation, AgentSession
from app.services import review_confirmation as rc
from app.services.chat.domain_router import (
    DOMAIN_DRAMA,
    DOMAIN_MUSIC,
    DOMAIN_MV,
    DOMAIN_SING,
    DOMAIN_TALKING,
    DOMAIN_VOICE,
    domain_of_target_type,
)


@dataclass
class ResolveResult:
    """裁决产出：助手回复 + 该分支的 payload 附加字段。"""

    reply: str
    payload: dict = field(default_factory=dict)
    async_spec: object | None = None


def pending_label(confirmation: AgentConfirmation) -> str:
    '''待确认事项的中文称谓（带版本号），不混用不同版本的审核状态。

    剧本尚未保存（无 ScriptVersion 行）时版本号为 0/空，此时称『剧本草稿』，
    不展示『第 0 版』这类不存在的版本，避免误导用户。
    '''
    base = '剧本' if (confirmation.target_type or '') == 'script' else '对象'
    version = confirmation.target_version
    if not version:
        return f'{base}草稿'
    return f'{base}第 {version} 版'


def match_pending(
    pendings: list[AgentConfirmation], text: str
) -> AgentConfirmation | None:
    '''多卡时按用户明确指代的版本 / 对象类型选出目标卡（P11）。

    - 『第 1 版』『v1』按版本号匹配（对空格不敏感）；
    - 『剧本』『音乐』等按 confirmation_type 前缀匹配；
    - 返回 None 表示用户没有明确指代，调用方必须请用户澄清，不得擅自选择。
    '''
    compact = (text or '').lower().replace(' ', '')
    for item in pendings:
        version = item.target_version
        if version is not None and (
            f'第{version}版' in compact or f'v{version}' in compact
        ):
            return item
        head = (item.confirmation_type or '').split('_')[0]
        if head and head in compact:
            return item
    return None


def strip_target_reference(
    text: str, confirmation: AgentConfirmation
) -> str:
    '''剥离指代前缀，让『第 1 版可以』这类答复能被肯定词规则命中。

    解析器用 ^ 锚定肯定词，指代前缀会把『可以』挤到中间导致判为 unclear，
    因此多卡明确指代后先去掉指代再解析；无指代可剥离时原样返回。
    '''
    import re

    version = confirmation.target_version
    if version is None:
        return text
    pattern = r'第\s*' + str(version) + r'\s*版|v\s*' + str(version) + r'\b'
    stripped = re.sub(pattern, '', text or '', flags=re.IGNORECASE)
    stripped = stripped.strip(' \t\r\n,，.。!！?？~、:：;；')
    return stripped or text


class PendingResolver:
    '''待确认卡统一裁决器：文字与按钮两条路径共用（P25）。'''

    def apply(
        self,
        db: Session,
        session: AgentSession,
        confirmation: AgentConfirmation,
        *,
        action: str,
        comment: str | None = None,
        user_response: str | None = None,
        matched_by: str = 'button',
        v2: bool = False,
    ) -> ResolveResult:
        '''裁决一张确认卡并推进对应领域的后续动作。

        调用方负责提交事务（P26）；助手消息的写入也由调用方统一负责，
        保证文字路径与按钮路径写入的消息结构一致。
        '''
        label = pending_label(confirmation)
        domain = domain_of_target_type(confirmation.target_type)

        resolved = rc.resolve(
            db,
            confirmation,
            resolution=action,
            user_response=user_response if user_response is not None else (comment or action),
            comment=comment,
            matched_by=matched_by,
        )
        # MC6（§7.4）：用户回复哪张卡，会话焦点就切到那张卡所属领域。
        # 放在统一裁决器内，按钮路径与文字路径自动一致（P25）；不提交事务（P26）。
        try:
            from app.services import video_workflow as _vw

            _vw.set_focus_domain(db, session, domain, commit=False)
        except Exception:  # noqa: BLE001 焦点记录失败不得影响裁决本身
            pass
        base_payload = {
            'route_action': 'confirmation_resolved',
            'domain': domain,
            'resolution': action,
            'confirmation': rc.to_card(resolved),
        }

        if domain == DOMAIN_DRAMA:
            return self._apply_drama(
                db, session, resolved, action, comment, label, base_payload, v2=v2
            )
        return self._apply_media(
            db, session, resolved, action, comment, label, base_payload, domain
        )

    # --- 短剧：原 _handle_pending_confirmation 的后续推进 ---

    def _apply_drama(
        self,
        db: Session,
        session: AgentSession,
        confirmation: AgentConfirmation,
        action: str,
        comment: str | None,
        label: str,
        base_payload: dict,
        *,
        v2: bool = False,
    ) -> ResolveResult:
        if action in ('approve', 'overwrite'):
            return self._approve_script(
                db, session, confirmation, label, base_payload
            )

        if action == 'defer':
            return ResolveResult(
                f'好的，当前{label}继续保持待审核状态，不会启动后续生成。'
                '你可以继续提出修改意见。',
                base_payload,
            )

        if action == 'cancel':
            return ResolveResult(
                f'好的，已取消当前{label}的确认事项，不会继续执行后续资产生成任务。'
                '需要重新审核时我会再次向您确认。',
                base_payload,
            )

        # reject / revise / regenerate：均进入修改流程，且不启动后续依赖任务
        if comment:
            return self._revise_script(
                db, session, confirmation, comment, label, base_payload, v2=v2
            )

        return ResolveResult(
            f'收到，当前{label}暂不通过。我不会继续执行后续资产生成任务。'
            '请告诉我需要修改的内容，我会修改后重新提交审核。',
            base_payload,
        )

    def _approve_script(
        self,
        db: Session,
        session: AgentSession,
        confirmation: AgentConfirmation,
        label: str,
        base_payload: dict,
    ) -> ResolveResult:
        # 剧本确认通过必须在此处完成『保存剧本 + 阶段推进』。
        # 若只回一句『准备进入下一阶段』就直接 return，会出现两个缺陷：
        # 1) 阶段永远停在 script_draft，_handle_video_workflow 的 script_draft
        #    分支不会再被调用，后续制作流程永不启动；
        # 2) script_draft 未被清除，下一轮对话再次命中草稿分支，
        #    导致同一份剧本被重复发送。
        from app.services import video_workflow as vw

        state = vw.get_workflow_state(session)
        if (
            (confirmation.target_type or '') == 'script'
            and state.get('stage') == vw.STAGE_SCRIPT_DRAFT
            and state.get('project_id')
        ):
            from app.services.pipeline_tools import tool_save_script

            try:
                result = tool_save_script(
                    db, state['project_id'], state.get('script_draft') or ''
                )
            except Exception as e:  # noqa: BLE001
                return ResolveResult(
                    f'剧本保存失败：{e}。请重试，或直接说明修改方向。',
                    {**base_payload, 'workflow': 'script_save_failed'},
                )
            version = result.get('version') if isinstance(result, dict) else None
            project_id = state['project_id']
            state['stage'] = vw.STAGE_SCRIPT_CONFIRMED
            state.pop('script_draft', None)
            vw.set_workflow_state(db, session, state)
            if version is not None:
                rc.record_script_approval(db, project_id=project_id, version=version)
            vlabel = version if version is not None else '最新'
            base_payload['workflow'] = 'script_saved'
            base_payload['script_version'] = version
            return ResolveResult(
                f'收到，当前{label}已审核通过，剧本已保存（版本 v{vlabel}）。'
                '下一步只能先做剧本解析：解析完成后才能确定角色、场景、道具与分镜数量，'
                '之后才进入资产库环节。回复『开始解析』我将发起剧本分析。',
                base_payload,
            )
        return ResolveResult(
            f'收到，当前{label}已审核通过。我将检查后续依赖条件，准备进入下一阶段。',
            base_payload,
        )

    def _revise_script(
        self,
        db: Session,
        session: AgentSession,
        confirmation: AgentConfirmation,
        revision_request: str,
        label: str,
        base_payload: dict,
        *,
        v2: bool = False,
    ) -> ResolveResult:
        from app.services import video_workflow as vw

        state = vw.get_workflow_state(session)
        if state.get('stage') == vw.STAGE_SCRIPT_DRAFT and state.get('project_id'):
            if v2:
                from app.services.chat.turn import AsyncSpec

                state['stage'] = vw.STAGE_SCRIPT_GENERATING
                vw.set_workflow_state(db, session, state, commit=False)
                project_name = state.get('project_name') or ''
                spec = AsyncSpec(
                    kind='chat.video_script_revise',
                    job_type='chat.video_script_revise',
                    session_id=session.id,
                    project_id=state.get('project_id') or session.project_id,
                    link_task=True,
                    task_def={
                        'task_type': 'video_script_revise',
                        'title': f'修改《{project_name}》剧本',
                        'stage_key': 'script_revise',
                        'stage_name': '修改剧本',
                        'message': '正在按意见修改剧本',
                    },
                    job_params={
                        'project_name': project_name,
                        'style': state.get('style'),
                        'orientation': state.get('orientation'),
                        'project_id': state.get('project_id') or session.project_id,
                        'feedback': revision_request,
                        'base_draft': state.get('script_draft') or '',
                    },
                    payload={'workflow': 'script_generating'},
                )
                return ResolveResult(
                    f'收到，当前{label}审核未通过。已开始按您的意见修改剧本，'
                    '完成后会给你新的确认卡。',
                    {**base_payload, 'workflow': 'script_generating'},
                    async_spec=spec,
                )
            try:
                revised = vw.revise_script(
                    state.get('project_name') or '',
                    state.get('script_draft') or '',
                    revision_request,
                    style=state.get('style'),
                    orientation=state.get('orientation'),
                )
            except Exception as e:  # noqa: BLE001
                return ResolveResult(
                    f'剧本修改失败：{e}。请重试或直接说明修改方向。',
                    {**base_payload, 'workflow': 'revise_failed'},
                )
            state['script_draft'] = revised
            state['revision_count'] = int(state.get('revision_count') or 0) + 1
            vw.set_workflow_state(db, session, state)
            # 新版本重新提交审核：版本号递增、轮次递增；旧版本的拒绝结论保留
            latest = rc.latest_script_version(db, state['project_id'])
            base_version = max(
                int(confirmation.target_version or 0),
                latest.version if latest is not None else 0,
            )
            next_version = base_version + 1
            question = (
                '请确认新版本剧本是否可以？回复『可以』我将保存；'
                '如需继续修改，请直接提出改进建议。'
            )
            new_confirmation = rc.create_script_review(
                db,
                session_id=confirmation.session_id,
                project_id=state['project_id'],
                question=question,
                target_version=next_version,
                round_no=int(confirmation.round or 1) + 1,
            )
            return ResolveResult(
                f'收到，当前{label}审核未通过。已按您的要求调整（第 '
                f'{state["revision_count"]} 次修改），修改后剧本如下：\n\n{revised}\n\n'
                f'这是一份新版本（第 {next_version} 版）。{question}',
                {
                    **base_payload,
                    'workflow': 'script_revised',
                    'confirmation': rc.to_card(new_confirmation),
                },
            )
        return ResolveResult(
            f'收到，当前{label}审核未通过。我会重点按您的要求调整：{revision_request}。'
            '修改完成后重新提交审核，在此之前不会启动后续资产生成任务。',
            base_payload,
        )

    # --- 音乐 / MV：推进逻辑分别在 music_handler 与 mv_handler ---

    def _apply_media(
        self,
        db: Session,
        session: AgentSession,
        confirmation: AgentConfirmation,
        action: str,
        comment: str | None,
        label: str,
        base_payload: dict,
        domain: str,
    ) -> ResolveResult:
        if domain == DOMAIN_MUSIC:
            # 音乐推进逻辑放在 music_handler，按钮路径与文字路径共用同一实现（P25）
            from app.services.chat import music_handler

            reply, payload = music_handler.advance_after_resolution(
                db, session, confirmation, action, comment, label, base_payload
            )
            return ResolveResult(reply, payload)
        if domain == DOMAIN_MV:
            # MV 推进逻辑放在 mv_handler（MC5）：参数卡提交、覆盖确认、
            # 关键帧确认 / 重新生成 / 取消都走这条路径，与 /mv 页面按钮一致（P25）
            from app.services.chat import mv_handler

            reply, payload = mv_handler.advance_after_resolution(
                db, session, confirmation, action, comment, label, base_payload
            )
            return ResolveResult(reply, payload)
        if domain == DOMAIN_TALKING:
            # 数字人口播推进逻辑放在 talking_handler（Phase 3）
            from app.services.chat import talking_handler

            reply, payload = talking_handler.advance_after_resolution(
                db, session, confirmation, action, comment, label, base_payload
            )
            return ResolveResult(reply, payload)
        if domain == DOMAIN_SING:
            # 数字人唱歌推进逻辑放在 singing_handler（Phase 4）
            from app.services.chat import singing_handler

            reply, payload = singing_handler.advance_after_resolution(
                db, session, confirmation, action, comment, label, base_payload
            )
            return ResolveResult(reply, payload)
        if domain == DOMAIN_VOICE:
            # 音色写操作（克隆 / 绑定）确认卡推进：通过才真正执行
            from app.services.chat import voice_handler

            reply, payload = voice_handler.advance_after_resolution(
                db, session, confirmation, action, comment, label, base_payload
            )
            return ResolveResult(reply, payload)
        return ResolveResult(
            f'收到，{label}已记录您的答复（{action}）。',
            base_payload,
        )


# 进程级单例：两条路径共用同一个裁决器
pending_resolver = PendingResolver()


__all__ = [
    'PendingResolver',
    'ResolveResult',
    'match_pending',
    'pending_label',
    'pending_resolver',
    'strip_target_reference',
]
