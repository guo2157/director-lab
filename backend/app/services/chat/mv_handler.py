'''MV 领域的对话处理器（媒体对话计划 MC5 / 7.2 节）。

流程（会话 workflow_state 的 mv 分区）：

    collect：音频来源（本轮上传音频 > 本会话最近成功的歌 > 点名历史歌曲 > 上次收集结果）
             加画面风格（缺则追问）加歌词（音乐历史来源自动带入，上传音频缺则追问）
             加参考图（0 到 3 张，没有则提示形象可能不一致）
    到 mv_params 卡（音频时长、段数、画面风格、歌词、参考图数量）
    可以 -> mv.service.create_task_from_paths(commit=False) -> 统一任务加任务卡
            历史满了 -> mv_overwrite 卡
            其它 422 原样告诉用户并给出改法
    awaiting_keyframe_confirmation -> mv_keyframes 卡
        可以 -> confirm_keyframes；重新生成 -> regenerate_keyframes（超次数要二次确认）
        取消 -> cancel_task

约定：
- 画面风格（theme 字段）与歌词均必填；歌词是画面内容的首要依据；
- 处理器只产出 HandlerResult，不写助手回复、不提交事务（由 chat() 统一负责）；
- 裁决后续推进集中在 advance_after_resolution()，由 PendingResolver 复用（P25）；
- 关键帧卡按任务实际状态判定有效性（P14）：任务已不在待确认状态时卡片失效。
'''
from __future__ import annotations

import logging
import re
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from app.core.config import get_settings, stored_path
from app.services.chat.context import ChatContext, HandlerResult
from app.services.chat.domain_router import DOMAIN_MV

logger = logging.getLogger(__name__)

_STATE_VERSION = 2

STAGE_IDLE = 'idle'
STAGE_COLLECT = 'collect'
STAGE_PARAMS = 'params'
STAGE_SUBMITTED = 'submitted'

TARGET_PARAMS = 'mv_params'
TARGET_OVERWRITE = 'mv_overwrite'
TARGET_KEYFRAMES = 'mv_keyframes'
# MC6 串联：音乐成功后的『要接着做成 MV 吗』（卡由 music_handler 发出）
TARGET_CHAIN_OFFER = 'mv_chain_offer'

TYPE_PARAMS_REVIEW = 'mv_params_review'
TYPE_OVERWRITE = 'mv_overwrite_review'
TYPE_KEYFRAMES_REVIEW = 'mv_keyframes_review'

MAX_REFERENCES = 3
AUDIO_EXTS = {'.mp3', '.wav', '.m4a', '.aac', '.flac', '.ogg'}
IMAGE_EXTS = {'.png', '.jpg', '.jpeg', '.webp', '.gif'}

# 关键帧次数超限后的二次确认卡用 mode 标记，避免和『确认继续』的卡混淆
FORCE_MODE = 'force_regenerate'

ACTIVE_TASK_STATUSES = (
    'queued',
    'generating_keyframes',
    'awaiting_keyframe_confirmation',
    'generating_segments',
    'concatenating',
)

_THEME_NOISE = (
    '画面风格是', '画面风格为', '视觉风格是', '视觉风格为',
    '画面风格', '视觉风格', '视觉基调', '画面是', '画面为', '主题是', '主题为',
    '做成MV', '做成 MV', '生成MV', '生成 MV', '做个MV', '做个 MV',
    '音乐视频', '音乐短片', '做成视频', '生成视频', '做成', '制作', '拍成',
    '把这首歌', '这首歌', '这段音乐', '这个音频',
    # 指代表述：『把刚才那首歌做成视频』不含任何画面信息，不能当成主题
    '把刚才那首歌', '刚才那首歌', '把刚才的歌', '刚才的歌',
    '把刚才这首', '刚才这首', '刚才的音乐', '把刚才那个',
    '帮我', '请', '麻烦', '一下', '转换成', '转成', '变成',
    # 重试/重做指令：『重新生成一次 MV』不含画面信息，残留的『重新』
    # 会把卡片主题写成『重新 。主题：…』
    '重新生成', '重新做', '重新', '再生成', '再来一次', '一次',
)

# 噪声词清理后残留的 MV / 视频 / 失败 等碎片（『刚才的 MV 失败了， MV』）
_THEME_RESIDUE_RE = re.compile(
    r'(?:mv|音乐视频|音乐短片|视频|短片|失败|出错|报错|不行|重试|重新|刚才|那首|这个|那个)',
    re.IGNORECASE,
)


# --- 会话状态（mv 分区） ---------------------------------------------------

def get_mv_state(session) -> dict:
    '''读取 workflow_state 的 mv 分区。'''
    raw = dict(getattr(session, 'workflow_state', None) or {})
    if raw.get('v') == _STATE_VERSION:
        return dict(raw.get('mv') or {})
    return {}


def set_mv_state(db: Session, session, state: dict) -> None:
    '''写入 mv 分区（不提交事务，由调用方决定）。'''
    raw = dict(getattr(session, 'workflow_state', None) or {})
    if raw.get('v') != _STATE_VERSION:
        legacy = dict(raw)
        raw = {
            'v': _STATE_VERSION,
            'focus_domain': 'drama',
            'drama': legacy,
            'music': {},
            'mv': {},
        }
        raw.update(legacy)
    raw['mv'] = dict(state or {})
    session.workflow_state = raw
    session.updated_at = datetime.now()
    db.flush()


# --- 输入识别 ---------------------------------------------------------------

def _suffix(item: dict) -> str:
    name = str(item.get('id') or item.get('name') or '')
    return Path(name).suffix.lower()


def _audio_attachments(attachments) -> list[dict]:
    '''音频附件：mime 以 audio/ 开头，或扩展名在音频白名单里。'''
    out: list[dict] = []
    for item in attachments or []:
        mime = str(item.get('mime') or '')
        if mime.startswith('audio/') or _suffix(item) in AUDIO_EXTS:
            out.append(item)
    return out


def _image_attachments(attachments) -> list[dict]:
    '''参考图附件：mime 以 image/ 开头，或扩展名在图片白名单里。'''
    out: list[dict] = []
    for item in attachments or []:
        mime = str(item.get('mime') or '')
        if mime.startswith('image/') or _suffix(item) in IMAGE_EXTS:
            out.append(item)
    return out


def _attachment_root(session_id: str) -> Path:
    return Path(get_settings().media_dir) / 'agent_attachments' / session_id


def _attachment_paths(session_id: str, reference_ids) -> list[Path]:
    root = _attachment_root(session_id)
    out: list[Path] = []
    for ref_id in reference_ids or []:
        path = root / str(ref_id)
        if path.is_file():
            out.append(path)
    return out


# 画面风格里残留的『画面风格：』前缀
_THEME_PREFIX_RE = re.compile(
    r'^\s*(?:mv\s*)?(?:画面风格|视觉风格|画面|主题)\s*[：:]?\s*', re.IGNORECASE
)

# 显式画面风格标记：命中这些写法时即使原话含歌词结构，也要抽出风格
_STYLE_MARKERS = (
    '画面风格是', '画面风格为', '画面风格：', '画面风格:',
    '视觉风格是', '视觉风格为', '视觉风格：', '视觉风格:',
    '画面是', '画面为', '画面：', '画面:',
    '主题是', '主题为', '主题：', '主题:',
)

# 歌词标记：支持『歌词：』『歌词如下』以及对话中改歌词的说法
_LYRICS_MARKERS = (
    '歌词如下', '歌词内容如下', '歌词内容', '歌词：', '歌词:',
    '歌词改为', '歌词改成', '歌词换成', '歌词是', '歌词为',
)


def _clean_theme(value) -> str:
    '''去掉画面风格开头的『画面风格：』前缀与包裹标点，长度上限 200。'''
    theme = _THEME_PREFIX_RE.sub('', str(value or '').strip())
    return theme.strip('  ，,。；;、:：')[:200]


def extract_theme(text: str) -> str:
    '''从用户原话提取画面风格：优先『画面风格是…』，否则去掉指令词后的剩余。'''
    from app.services.chat.music_handler import _strip_lyrics_block, looks_like_lyrics

    raw = (text or '').strip()
    # 整段是歌词且没有显式画面风格指令时，不要把歌词误当成画面风格
    if looks_like_lyrics(raw) and not any(marker in raw for marker in _STYLE_MARKERS):
        return ''
    # 用户常把整首歌词连同做歌指令一起发过来，歌词会污染画面风格，
    # 这里先切掉歌词块与『歌词如下：』之后的内容。
    body = _strip_lyrics_block(raw)
    for marker in ('歌词如下', '歌词内容如下', '歌词：', '歌词:', '歌词是', '歌词为'):
        index = body.find(marker)
        if index >= 0:
            body = body[:index].strip()
    if not body:
        return ''
    for marker in _STYLE_MARKERS:
        index = body.find(marker)
        if index >= 0:
            # 『画面风格是：…』这类写法冒号会留在开头，标题里会出现《：日系…》
            theme = _clean_theme(body[index + len(marker):])
            if theme:
                return theme
    cleaned = body
    for word in _THEME_NOISE:
        cleaned = cleaned.replace(word, ' ')
    # 噪声词替换后残留的 MV/视频/失败 等碎片要一并清掉，
    # 否则『重新生成一次 MV』会留下『刚才的 MV 失败了， MV』当风格
    cleaned = _THEME_RESIDUE_RE.sub(' ', cleaned)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip('  ，,。；;、:：!！?？')
    cleaned = cleaned.rstrip('的')
    cleaned = cleaned.strip('  ，,。；;、:：!！?？')
    # 只剩虚词（『的 了』）说明原话没有画面信息，返回空让调用方追问风格
    if len(re.sub(r'[的了着过吧呢啊呀哦嘛，,。.\s]', '', cleaned)) >= 2:
        return _clean_theme(cleaned)
    return ''


def extract_lyrics(text: str) -> str:
    '''从用户原话提取歌词：优先『歌词：』等标记之后内容；否则整段像歌词时取正文。'''
    from app.services.chat.music_handler import _lyrics_body, looks_like_lyrics

    raw = (text or '').strip()
    if not raw:
        return ''
    # 找最早出现的歌词标记，避免『歌词如下』被『歌词是』抢先
    best: tuple[int, str] | None = None
    for marker in _LYRICS_MARKERS:
        index = raw.find(marker)
        if index >= 0 and (best is None or index < best[0]):
            best = (index, marker)
    if best is not None:
        body = _lyrics_body(raw[best[0] + len(best[1]):])
        if body:
            return body[:8000]
    if looks_like_lyrics(raw):
        return _lyrics_body(raw)[:8000]
    lines = [line for line in raw.splitlines() if line.strip()]
    # 多行文本且没有风格/音频指令：按歌词处理（例如直接粘贴两行副歌）
    if len(lines) >= 2 and not any(
        marker in raw for marker in ('画面风格', '画面是', '主题是', '参考图', '上传', '音频', '做成 MV', '做成MV')
    ):
        body = _lyrics_body(raw)
        if body:
            return body[:8000]
    return ''


def _session_successful_music(db: Session, session):
    '''本会话最近一首成功的歌：取音乐状态里记录的 music_task_id。'''
    from app.models.music import MusicTask
    from app.services.chat.music_handler import get_music_state

    music_state = get_music_state(session)
    task_id = str(music_state.get('music_task_id') or '')
    if not task_id:
        return None
    task = db.get(MusicTask, task_id)
    if task is None or task.status != 'succeeded' or not task.audio_path:
        return None
    return task


def _named_music(db: Session, text: str):
    '''用户点名的历史歌曲：标题出现在原话里的最近一条成功音乐。'''
    from app.music import service as music_service

    body = (text or '').strip()
    if not body:
        return None
    for task in music_service.list_tasks(db):
        title = (task.title or '').strip()
        if len(title) < 2 or title not in body:
            continue
        if task.status == 'succeeded' and task.audio_path:
            return task
    return None


def _music_source(task) -> dict:
    return {
        'kind': 'music',
        'path': str(stored_path(task.audio_path)),
        'name': task.title or '历史歌曲',
        'music_task_id': task.id,
    }


def resolve_audio_source(ctx: ChatContext, state: dict):
    '''音频来源优先级：本轮上传 > 本会话最近成功的歌 > 点名历史歌曲 > 上次收集结果。'''
    audios = _audio_attachments(ctx.attachments)
    if audios:
        item = audios[0]
        path = _attachment_root(ctx.session_id) / str(item.get('id') or '')
        if path.is_file():
            return {
                'kind': 'upload',
                'path': str(path),
                'name': item.get('name') or path.name,
            }
    music_task = _session_successful_music(ctx.db, ctx.session)
    if music_task is not None:
        return _music_source(music_task)
    named = _named_music(ctx.db, ctx.content or '')
    if named is not None:
        return _music_source(named)
    previous = dict((state.get('collect') or {}).get('audio') or {})
    if previous.get('path') and Path(str(previous['path'])).is_file():
        return previous
    return None


def probe_summary(audio_path: Path) -> tuple[int, int]:
    '''返回（音频时长毫秒，段数）；音频不可用时抛 422 业务异常。'''
    from app.mv import media as mv_media

    info = mv_media.probe_audio(audio_path)
    plan = mv_media.build_segment_plan(total_duration_ms=info.duration_ms)
    return info.duration_ms, len(plan)


# --- 确认卡 -----------------------------------------------------------------

def _to_card(confirmation) -> dict:
    from app.services import review_confirmation as rc

    return rc.to_card(confirmation)


def create_mv_confirmation(
    db: Session,
    session_id: str,
    *,
    target_type: str,
    confirmation_type: str,
    question: str,
    args: dict,
    version: int = 1,
    round_no: int = 1,
):
    '''创建 MV 确认卡（幂等：同会话同对象同版本同轮次已有 pending 时复用）。'''
    from app.models import AgentConfirmation
    from app.models.ids import agent_confirmation_id
    from app.services import review_confirmation as rc

    key = rc.build_idempotency_key(
        session_id=session_id,
        project_id=None,
        target_type=target_type,
        target_version=version,
        round_no=round_no,
        confirmation_type=confirmation_type,
    )
    existing = (
        db.query(AgentConfirmation)
        .filter(
            AgentConfirmation.idempotency_key == key,
            AgentConfirmation.status == rc.STATUS_PENDING,
        )
        .first()
    )
    if existing is not None:
        return existing
    confirmation = AgentConfirmation(
        id=agent_confirmation_id(),
        kind=rc.KIND_ARTIFACT_REVIEW,
        task_id=None,
        tool_name='',
        args=args,
        status=rc.STATUS_PENDING,
        session_id=session_id,
        project_id=None,
        target_type=target_type,
        target_id=str(args.get('task_id') or ''),
        target_version=version,
        round=round_no,
        confirmation_type=confirmation_type,
        question=question,
        allowed_responses=rc.EXTENDED_ALLOWED_RESPONSES,
        idempotency_key=key,
    )
    db.add(confirmation)
    db.flush()
    return confirmation


def params_summary(params: dict) -> str:
    '''参数卡文案：单段拼接，不引入换行转义。'''
    audio = dict(params.get('audio') or {})
    duration_ms = int(params.get('audio_duration_ms') or 0)
    seconds = duration_ms / 1000.0 if duration_ms else 0.0
    refs = list(params.get('reference_ids') or [])
    ref_text = (str(len(refs)) + ' 张') if refs else '未提供（将自动生成角色/场景资产图）'
    theme = _clean_theme(params.get('theme')) or '（未填）'
    # 画面风格可能很长（用户常写一整段描述），卡片里只展示前 60 字
    if len(theme) > 60:
        theme = theme[:60] + '…'
    lyrics = str(params.get('lyrics') or '').strip()
    lyrics_text = f'共 {len(lyrics)} 字' if lyrics else '（未填）'
    name = audio.get('name') or '音频'
    count = int(params.get('segment_count') or 0)
    per_segment = (seconds / count) if count else 0.0
    return (
        '画面风格 ' + str(theme) + '；'
        + '歌词 ' + lyrics_text + '；'
        + '音频 ' + str(name) + '，' + format(seconds, '.1f') + ' 秒，'
        + str(count) + ' 段（每段约 ' + format(per_segment, '.0f') + ' 秒）；'
        + '参考图 ' + ref_text + '。'
    )


# --- 提交生成 ---------------------------------------------------------------

class _UploadShim:
    '''把已落盘的文件包成 UploadFile 形状，复用 mv.media 的校验与落盘逻辑。'''

    def __init__(self, path: Path):
        self.filename = path.name
        self.file = path.open('rb')

    def close(self) -> None:
        try:
            self.file.close()
        except Exception:  # noqa: BLE001
            pass


def _copy_audio(source: Path):
    from app.mv import media as mv_media

    shim = _UploadShim(source)
    try:
        return mv_media.save_audio_upload(shim)
    finally:
        shim.close()


def _copy_references(session_id: str, reference_ids) -> list:
    from app.mv import media as mv_media

    out = []
    for path in _attachment_paths(session_id, reference_ids):
        shim = _UploadShim(path)
        try:
            out.append(mv_media.save_reference_upload(shim))
        finally:
            shim.close()
    return out


def submit_mv(
    db: Session,
    session,
    params: dict,
    base_payload: dict,
    *,
    overwrite_oldest: bool = False,
) -> tuple[str, dict]:
    '''提交 MV 生成：先复制音频与参考图到临时目录，再创建任务与统一阶段。'''
    from fastapi import HTTPException

    from app.mv import service as mv_service

    audio = dict(params.get('audio') or {})
    source = Path(str(audio.get('path') or ''))
    theme = _clean_theme(params.get('theme'))
    lyrics = str(params.get('lyrics') or '').strip()
    reference_ids = list(params.get('reference_ids') or [])

    if not source.is_file():
        set_mv_state(db, session, {'stage': STAGE_IDLE})
        return (
            '这条音频已经不在了，可能被清理过。请重新上传音频，或先让我生成一首歌再做 MV。',
            {**base_payload, 'mv_stage': STAGE_IDLE, 'mv_error': 'audio_missing'},
        )
    audio_kind = str(audio.get('kind') or 'upload')
    # 音乐历史来源且参数里没带歌词时，自动读取该歌曲歌词（Q5）
    if not lyrics and audio_kind == 'music' and audio.get('music_task_id'):
        from app.models.music import MusicTask

        music = db.get(MusicTask, str(audio.get('music_task_id') or ''))
        if music is not None:
            lyrics = (music.lyrics or '').strip()
    if not theme:
        set_mv_state(db, session, {'stage': STAGE_COLLECT})
        return (
            '还差一个画面风格。告诉我这支 MV 想要的视觉基调，例如『日系唯美』『复古胶片』。',
            {**base_payload, 'mv_stage': STAGE_COLLECT, 'mv_error': 'theme_missing'},
        )
    if not lyrics:
        set_mv_state(db, session, {'stage': STAGE_COLLECT})
        return (
            '还差歌词。MV 会根据歌词生成画面，请把完整歌词发给我'
            '（可带 [Verse]/[Chorus] 等结构标签）。',
            {**base_payload, 'mv_stage': STAGE_COLLECT, 'mv_error': 'lyrics_missing'},
        )

    audio_tmp = None
    ref_tmps: list = []
    task = None
    try:
        audio_tmp, _hash, _size = _copy_audio(source)
        ref_tmps = _copy_references(session.id, reference_ids)
        task = mv_service.create_task_from_paths(
            db,
            audio_tmp_path=audio_tmp,
            audio_source=audio_kind,
            theme=theme,
            lyrics=lyrics,
            reference_tmp_paths=ref_tmps,
            music_task_id=(str(audio.get('music_task_id') or '') or None) if audio_kind == 'music' else None,
            music_title=(str(audio.get('name') or '') or None) if audio_kind == 'music' else None,
            overwrite_oldest=overwrite_oldest,
            commit=False,
        )
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        code = str(detail.get('code') or 'mv_submit_failed')
        if code == 'history_limit_reached':
            oldest_theme = _clean_theme(detail.get('oldest_theme'))
            limit = detail.get('history_limit')
            question = (
                'MV 历史记录已达上限（' + str(limit) + ' 条），是否覆盖最旧的一条？'
                + ('最旧记录画面风格：' + str(oldest_theme) if oldest_theme else '')
                + ' 回复『可以』或『覆盖』我就覆盖最旧记录重新生成；回复『取消』则放弃本次提交。'
            )
            confirmation = create_mv_confirmation(
                db,
                session.id,
                target_type=TARGET_OVERWRITE,
                confirmation_type=TYPE_OVERWRITE,
                question=question,
                args={'params': params},
            )
            set_mv_state(db, session, {'stage': STAGE_PARAMS, 'params': params})
            return (
                question,
                {
                    **base_payload,
                    'mv_stage': STAGE_PARAMS,
                    'confirmation': _to_card(confirmation),
                },
            )
        message = detail.get('message') or str(exc.detail)
        if code.startswith('mv_audio') or code == 'mv_invalid_segment_plan':
            advice = '可以换一段更短的音频，或裁短后再试。'
        elif code == 'mv_task_running':
            advice = '相同内容的任务正在跑，等它结束或改一下画面风格/歌词再提交。'
        elif code in ('mv_theme_required', 'mv_lyrics_required', 'mv_theme_too_long', 'mv_lyrics_too_long'):
            advice = '请补充或修改画面风格/歌词后再提交。'
        else:
            advice = '可以稍后重试，或换一段音频。'
        return (
            'MV 提交失败：' + str(message) + '。' + advice,
            {**base_payload, 'mv_stage': STAGE_PARAMS, 'mv_error': code},
        )
    finally:
        for path in [audio_tmp, *(p for p, _ in ref_tmps)]:
            if path is None:
                continue
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass

    from app.services import media_task_bridge as bridge
    from app.services import task_orchestrator as orch

    unified = bridge.ensure_media_task(
        db,
        session_id=session.id,
        task_type='mv',
        title='生成 MV：' + theme,
        ref_type='mv_task',
        ref_id=task.id,
        stage_key='mv_generate',
        stage_name='生成 MV',
    )
    set_mv_state(
        db,
        session,
        {
            'stage': STAGE_SUBMITTED,
            'mv_task_id': task.id,
            'task_id': unified.id if unified is not None else None,
            'theme': theme,
        },
    )
    task_card = orch.task_payload(db, unified) if unified is not None else None
    seg_count = int(getattr(task, 'segment_count', 0) or 0)
    per_segment = float(getattr(task, 'segment_seconds', 0) or 0)
    # 画面风格可能是一整段描述，提交文案里只保留开头，避免气泡被长文刷屏
    short_theme = theme[:40] + '…' if len(theme) > 40 else theme
    reply = (
        '已提交 MV 生成：《' + short_theme + '》。共 '
        + str(seg_count) + ' 段，每段约 ' + format(per_segment, '.0f') + ' 秒。'
        + '我会先从画面风格与歌词提炼角色、场景、道具并生成形象资产图，再按歌词顺序生成关键帧'
        '（保证整支 MV 人物一致），关键帧出来后等你看一眼再往下走。'
    )
    return (
        reply,
        {
            **base_payload,
            'route_action': 'mv_submitted',
            'mv_stage': STAGE_SUBMITTED,
            'mv_task_id': task.id,
            'task_card': task_card,
        },
    )


# --- 关键帧 ---------------------------------------------------------------

def keyframe_question(task) -> str:
    return (
        '关键帧已生成（' + str(int(task.segment_count or 0)) + ' 段），确认后开始生成分段视频。'
        + ' 回复『可以』继续；回复『重新生成』整体重做关键帧；回复『取消』终止任务。'
    )


def ensure_keyframe_confirmation(db: Session, session_id: str, task):
    '''关键帧待确认卡：按任务当前状态保证存在一张 pending 卡（P14）。'''
    return create_mv_confirmation(
        db,
        session_id,
        target_type=TARGET_KEYFRAMES,
        confirmation_type=TYPE_KEYFRAMES_REVIEW,
        question=keyframe_question(task),
        args={
            'task_id': task.id,
            'segment_count': int(task.segment_count or 0),
            'regenerate_count': int(task.keyframe_regenerate_count or 0),
        },
        version=int(task.keyframe_regenerate_count or 0) + 1,
    )


def expire_keyframe_cards(db: Session, session_id: str, *, reason: str) -> int:
    '''任务已不在待确认状态时，把关键帧卡标为失效并记录原因（P14）。'''
    from app.models import AgentConfirmation
    from app.services import review_confirmation as rc

    rows = (
        db.query(AgentConfirmation)
        .filter(
            AgentConfirmation.session_id == session_id,
            AgentConfirmation.target_type == TARGET_KEYFRAMES,
            AgentConfirmation.status == rc.STATUS_PENDING,
        )
        .all()
    )
    for row in rows:
        row.status = rc.STATUS_EXPIRED
        row.comment = reason
    if rows:
        db.flush()
    return len(rows)


def load_task(db: Session, task_id: str):
    from app.models.mv import MvTask

    if not task_id:
        return None
    return db.get(MvTask, task_id)


# --- 裁决后续推进（供 PendingResolver 复用） --------------------------------

def advance_after_resolution(
    db: Session,
    session,
    confirmation,
    action: str,
    comment: str | None,
    label: str,
    base_payload: dict,
) -> tuple[str, dict]:
    '''MV 确认卡裁决后的确定性推进（按钮与文字路径共用）。'''
    target = (confirmation.target_type or '').strip()
    args = dict(confirmation.args or {})

    if target == TARGET_PARAMS:
        params = dict(args.get('params') or args)
        if action in ('approve', 'overwrite'):
            return submit_mv(db, session, params, base_payload)
        if action == 'cancel':
            set_mv_state(db, session, {'stage': STAGE_IDLE})
            return (
                '好的，已取消这次 MV 提交，没有生成任何内容。需要时告诉我音频、画面风格和歌词即可。',
                {**base_payload, 'mv_stage': STAGE_IDLE},
            )
        if comment:
            style = extract_theme(comment)
            new_lyrics = extract_lyrics(comment)
            merged = dict(params)
            changed = False
            if style and style != str(params.get('theme') or ''):
                merged['theme'] = style
                changed = True
            if new_lyrics and new_lyrics != str(params.get('lyrics') or ''):
                merged['lyrics'] = new_lyrics
                changed = True
            if changed:
                return goto_params(
                    db,
                    session,
                    merged,
                    base_payload,
                    version=int(getattr(confirmation, 'target_version', 1) or 1) + 1,
                    round_no=int(getattr(confirmation, 'round', 1) or 1) + 1,
                )
        return (
            '当前' + label + '继续保持待确认。告诉我需要改哪一项（画面风格、歌词或参考图），我改后再确认。',
            {**base_payload, 'mv_stage': STAGE_PARAMS},
        )

    if target == TARGET_OVERWRITE:
        params = dict(args.get('params') or {})
        if action in ('approve', 'overwrite'):
            return submit_mv(db, session, params, base_payload, overwrite_oldest=True)
        set_mv_state(db, session, {'stage': STAGE_IDLE})
        return (
            '好的，本次不覆盖历史记录，也没有提交生成。需要时告诉我新的音频、画面风格或歌词。',
            {**base_payload, 'mv_stage': STAGE_IDLE},
        )

    if target == TARGET_KEYFRAMES:
        task_id = str(args.get('task_id') or confirmation.target_id or '')
        mode = str(args.get('mode') or '')
        return advance_keyframes(
            db, session, task_id, action, base_payload, force=(mode == FORCE_MODE)
        )
    if target == TARGET_CHAIN_OFFER:
        return advance_chain_offer(db, session, args, action, label, base_payload)

    set_mv_state(db, session, {'stage': STAGE_IDLE})
    return (
        '收到，' + label + '已按您的答复记录。',
        {**base_payload, 'mv_stage': STAGE_IDLE},
    )


def advance_chain_offer(
    db: Session,
    session,
    args: dict,
    action: str,
    label: str,
    base_payload: dict,
) -> tuple[str, dict]:
    '''音乐成功后『要接着做成 MV 吗』的裁决（MC6 / 7.3 节）。

    通过：音频固定用这首歌、歌词自动读取该音乐、画面风格优先用写歌时记下的描述；
    缺风格时继续追问（风格必填），不再重复问音频；取消：停在音乐结果，不创建 MV 任务。
    '''
    if action in ('cancel', 'reject'):
        set_mv_state(db, session, {'stage': STAGE_IDLE})
        return (
            '好的，这首歌就留在这里，不做 MV。想再转成 MV 的时候告诉我即可。',
            {**base_payload, 'mv_stage': STAGE_IDLE},
        )
    if action == 'defer':
        return (
            '好，这张确认先留着，你随时回复『可以』我就接着做 MV。',
            {**base_payload, 'mv_stage': STAGE_IDLE},
        )
    from app.models.music import MusicTask

    music_task_id = str(args.get('music_task_id') or '')
    music = db.get(MusicTask, music_task_id) if music_task_id else None
    if music is None or music.status != 'succeeded' or not music.audio_path:
        set_mv_state(db, session, {'stage': STAGE_IDLE})
        return (
            '这首歌的音频已经不在了（可能被清理过），没法直接做成 MV。'
            '可以重新生成一首，或直接上传音频再做。',
            {**base_payload, 'mv_stage': STAGE_IDLE, 'mv_error': 'mv_audio_missing'},
        )
    audio = _music_source(music)
    source = Path(str(audio.get('path') or ''))
    if not source.is_file():
        set_mv_state(db, session, {'stage': STAGE_IDLE})
        return (
            '这首歌的音频文件已不存在，没法直接做成 MV。重新生成或上传音频后我再开始。',
            {**base_payload, 'mv_stage': STAGE_IDLE, 'mv_error': 'mv_audio_missing'},
        )
    try:
        duration_ms, segment_count = probe_summary(source)
    except Exception as exc:  # noqa: BLE001  业务异常统一转成可读文案
        detail = getattr(exc, 'detail', None)
        message = detail.get('message') if isinstance(detail, dict) else str(exc)
        set_mv_state(db, session, {'stage': STAGE_COLLECT})
        return (
            '这首歌不能直接用于 MV：' + str(message or '无法解析')
            + '。可以裁短后重新生成，或上传另一段音频。',
            {**base_payload, 'mv_stage': STAGE_COLLECT, 'mv_error': 'mv_audio_invalid'},
        )
    theme = _clean_theme(args.get('theme'))
    lyrics = (music.lyrics or '').strip()
    if not theme or not lyrics:
        collect = {'audio': audio}
        if lyrics:
            collect['lyrics'] = lyrics
        set_mv_state(db, session, {'stage': STAGE_COLLECT, 'collect': collect})
        if not lyrics:
            return (
                '音频就用《' + (music.title or '这首歌') + '》。请把完整歌词发给我'
                '（可带 [Verse]/[Chorus] 等结构标签），再做 MV。',
                {
                    **base_payload,
                    'route_action': 'mv_need_lyrics',
                    'mv_stage': STAGE_COLLECT,
                    'mv_audio': audio,
                },
            )
        return (
            '音频就用《' + (music.title or '这首歌') + '》，歌词已自动带入。'
            '这支 MV 用什么画面风格？例如『日系唯美』『复古胶片』；有参考图也可以一起发（最多 3 张）。',
            {
                **base_payload,
                'route_action': 'mv_need_theme',
                'mv_stage': STAGE_COLLECT,
                'mv_audio': audio,
            },
        )
    params = {
        'theme': theme,
        'lyrics': lyrics,
        'audio': audio,
        'audio_duration_ms': duration_ms,
        'segment_count': segment_count,
        'reference_ids': [],
    }
    reply, payload = goto_params(db, session, params, base_payload)
    # 参数卡本身已经列出音频与画面风格，这里不再重复一遍，避免同一条消息里同一信息出现两次
    return reply, payload


def advance_keyframes(
    db: Session, session, task_id: str, action: str, base_payload: dict, *, force: bool = False
) -> tuple[str, dict]:
    from fastapi import HTTPException

    from app.mv import service as mv_service

    task = load_task(db, task_id)
    if task is None:
        set_mv_state(db, session, {'stage': STAGE_IDLE})
        return (
            '这个 MV 任务已经不存在了，请重新提交。',
            {**base_payload, 'mv_stage': STAGE_IDLE},
        )
    if task.status != 'awaiting_keyframe_confirmation':
        expire_keyframe_cards(
            db, session.id, reason='任务已进入 ' + str(task.status) + '，这张卡已失效'
        )
        if task.status == 'failed':
            return (
                '这张关键帧卡已失效：任务已结束（'
                + str(task.error_message or '生成失败') + '）。可以重新提交一次 MV。',
                {**base_payload, 'mv_stage': STAGE_IDLE, 'mv_task_id': task.id},
            )
        return (
            '这张关键帧卡已失效：任务已经推进到「'
            + mv_service.status_label(task.status) + '」。进度可以在任务卡里看。',
            {**base_payload, 'mv_stage': STAGE_SUBMITTED, 'mv_task_id': task.id},
        )

    if force:
        if action in ('approve', 'overwrite', 'regenerate', 'revise', 'reject'):
            return regenerate_keyframes(db, session, task, base_payload, force=True)
        return (
            '好的，保留现有这组关键帧，任务停在待确认。回复『可以』继续生成分段视频，'
            '或『重新生成』重做关键帧。',
            {**base_payload, 'mv_stage': STAGE_SUBMITTED, 'mv_task_id': task.id},
        )

    if action in ('approve', 'overwrite'):
        try:
            task = mv_service.confirm_keyframes(db, task.id)
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            message = detail.get('message') or str(exc.detail)
            return (
                '关键帧还不能确认：' + str(message) + '。稍等几秒再试一次。',
                {**base_payload, 'mv_stage': STAGE_SUBMITTED, 'mv_task_id': task.id},
            )
        set_mv_state(db, session, {'stage': STAGE_SUBMITTED, 'mv_task_id': task.id})
        return (
            '关键帧已确认，开始逐段生成视频。全部生成后我会把成片发到对话里。',
            {**base_payload, 'mv_stage': STAGE_SUBMITTED, 'mv_task_id': task.id},
        )

    if action in ('regenerate', 'revise', 'reject'):
        return regenerate_keyframes(db, session, task, base_payload, force=False)

    if action == 'cancel':
        try:
            task, _remote = mv_service.cancel_task(db, task.id)
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            message = detail.get('message') or str(exc.detail)
            return (
                '取消失败：' + str(message) + '。',
                {**base_payload, 'mv_stage': STAGE_SUBMITTED, 'mv_task_id': task.id},
            )
        set_mv_state(db, session, {'stage': STAGE_IDLE})
        return (
            '已取消这个 MV 任务。需要重新开始时告诉我音频、画面风格和歌词即可。',
            {**base_payload, 'mv_stage': STAGE_IDLE, 'mv_task_id': task.id},
        )

    return (
        '当前关键帧继续保持待确认。回复『可以』继续，或『重新生成』整体重做。',
        {**base_payload, 'mv_stage': STAGE_SUBMITTED, 'mv_task_id': task.id},
    )


def regenerate_keyframes(
    db: Session, session, task, base_payload: dict, *, force: bool
) -> tuple[str, dict]:
    from fastapi import HTTPException

    from app.mv import service as mv_service

    try:
        task = mv_service.regenerate_keyframes(db, task.id, force=force)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        code = str(detail.get('code') or '')
        if code == 'mv_keyframe_attempts_exceeded':
            attempts = detail.get('attempts')
            question = (
                '关键帧已经重新生成过 ' + str(attempts) + ' 次，继续会再消耗一次 GPU 时间。'
                '确认还要整体重做吗？回复『可以』我就重做。'
            )
            confirmation = create_mv_confirmation(
                db,
                session.id,
                target_type=TARGET_KEYFRAMES,
                confirmation_type=TYPE_KEYFRAMES_REVIEW,
                question=question,
                args={'task_id': task.id, 'mode': FORCE_MODE},
                version=int(task.keyframe_regenerate_count or 0) + 2,
            )
            set_mv_state(db, session, {'stage': STAGE_SUBMITTED, 'mv_task_id': task.id})
            return (
                question,
                {
                    **base_payload,
                    'mv_stage': STAGE_SUBMITTED,
                    'mv_task_id': task.id,
                    'confirmation': _to_card(confirmation),
                },
            )
        message = detail.get('message') or str(exc.detail)
        return (
            '暂时不能重新生成关键帧：' + str(message) + '。',
            {**base_payload, 'mv_stage': STAGE_SUBMITTED, 'mv_task_id': task.id},
        )
    set_mv_state(db, session, {'stage': STAGE_SUBMITTED, 'mv_task_id': task.id})
    return (
        '已重置并重新生成全部关键帧，生成好后会再发一张确认卡。',
        {**base_payload, 'mv_stage': STAGE_SUBMITTED, 'mv_task_id': task.id},
    )


def goto_params(
    db: Session,
    session,
    params: dict,
    base_payload: dict,
    *,
    version: int = 1,
    round_no: int = 1,
) -> tuple[str, dict]:
    '''参数确认卡（提交入口）。'''
    summary = params_summary(params)
    question = (
        '确认按以下参数生成 MV 吗？' + summary
        + ' 回复『可以』我就开始生成；要改直接说改哪里。'
    )
    confirmation = create_mv_confirmation(
        db,
        session.id,
        target_type=TARGET_PARAMS,
        confirmation_type=TYPE_PARAMS_REVIEW,
        question=question,
        args={'params': params},
        version=version,
        round_no=round_no,
    )
    set_mv_state(db, session, {'stage': STAGE_PARAMS, 'params': params})
    return (
        question,
        {
            **base_payload,
            'route_action': 'mv_params_review',
            'mv_stage': STAGE_PARAMS,
            'mv_params': params,
            'confirmation': _to_card(confirmation),
        },
    )


# --- 对话处理器 -------------------------------------------------------------

class MvChatHandler:
    '''MV 领域对话：音频来源 + 画面风格 + 歌词 + 参考图，参数确认后提交，再走关键帧确认。'''

    name = 'mv.video'
    domain = DOMAIN_MV
    priority = 10

    def match(self, ctx: ChatContext) -> bool:
        return ctx.domain == DOMAIN_MV

    def handle(self, ctx: ChatContext) -> HandlerResult | None:
        from app.services import review_confirmation as rc

        settings = get_settings()
        if not bool(getattr(settings, 'mv_tool_enabled', False)):
            return HandlerResult(
                'MV 工具未启用，暂时不能做 MV。可以在设置里打开 mv_tool_enabled 后再试。',
                {'route_action': 'mv_tool_disabled', 'domain': DOMAIN_MV},
            )

        state = get_mv_state(ctx.session)
        content = (ctx.content or '').strip()

        # 1) 有 MV 待确认卡：本条优先按对该卡的答复解释
        pendings = rc.list_pending_all(ctx.db, ctx.session_id, domain='mv')
        if pendings:
            target = pendings[-1]
            from app.services.chat.pending_resolver import (
                pending_resolver,
                strip_target_reference,
            )

            parsed = rc.parse_confirmation_response(strip_target_reference(content, target))
            resolution = parsed.get('resolution') or 'unclear'
            if resolution == 'unclear' and rc.CANCEL_RE.search(content) and '改' not in content:
                resolution = 'cancel'
            if resolution != 'unclear':
                resolved = pending_resolver.apply(
                    ctx.db,
                    ctx.session,
                    target,
                    action=resolution,
                    comment=parsed.get('revision_request'),
                    user_response=content,
                    matched_by='mv_chat',
                )
                return HandlerResult(resolved.reply, dict(resolved.payload or {}))
            # 卡片本身已经把待确认内容展示给用户，这里不再复述 question 全文，
            # 否则同一段长文案会在对话里出现两次（卡片一次 + 提示一次）。
            return HandlerResult(
                '还有一张 MV 待确认卡在上面，请先回复它。'
                '要做新的 MV，先说『取消当前的』。',
                {
                    'route_action': 'mv_pending_clarify',
                    'confirmation': rc.to_card(target),
                },
            )

        # 2) 已有任务：按任务实际状态推进或报告
        task = load_task(ctx.db, str(state.get('mv_task_id') or ''))
        if task is not None and task.status in ACTIVE_TASK_STATUSES:
            from app.mv import service as mv_service

            if task.status == 'awaiting_keyframe_confirmation':
                confirmation = ensure_keyframe_confirmation(ctx.db, ctx.session_id, task)
                return HandlerResult(
                    keyframe_question(task),
                    {
                        'route_action': 'mv_keyframes_review',
                        'mv_stage': STAGE_SUBMITTED,
                        'mv_task_id': task.id,
                        'confirmation': rc.to_card(confirmation),
                    },
                )
            return HandlerResult(
                '当前 MV 任务还在进行：' + mv_service.status_label(task.status)
                + '。完成后我会把成片发到对话里；进度可以在任务卡里看。',
                {
                    'route_action': 'mv_progress',
                    'mv_stage': STAGE_SUBMITTED,
                    'mv_task_id': task.id,
                },
            )
        if task is not None and task.status in ('succeeded', 'failed'):
            # 上一支已结束：清掉指针，允许本条消息直接开始新的 MV
            set_mv_state(ctx.db, ctx.session, {'stage': STAGE_IDLE})
            state = get_mv_state(ctx.session)

        # 3) 收集：音频 + 画面风格 + 歌词 + 参考图
        audio = resolve_audio_source(ctx, state)
        collect = dict(state.get('collect') or {})
        previous_audio = dict(collect.get('audio') or {})
        if audio is not None:
            audio_changed = (
                previous_audio.get('path') != audio.get('path')
                or previous_audio.get('music_task_id') != audio.get('music_task_id')
                or previous_audio.get('kind') != audio.get('kind')
            )
            collect['audio'] = audio
            if audio.get('kind') == 'music':
                # 音乐历史来源：自动读取该歌曲歌词；换歌时覆盖为新歌歌词（Q4/Q5）
                if audio_changed or not (collect.get('lyrics') or '').strip():
                    from app.models.music import MusicTask

                    music = ctx.db.get(MusicTask, str(audio.get('music_task_id') or ''))
                    collect['lyrics'] = ((music.lyrics or '').strip() if music is not None else '')
            elif audio_changed:
                # 换成上传音频后，之前歌曲自动带入的歌词不再适用
                collect['lyrics'] = ''
        images = _image_attachments(ctx.attachments)
        if images:
            collect['reference_ids'] = [str(a.get('id') or '') for a in images][:MAX_REFERENCES]
        msg_lyrics = extract_lyrics(content)
        if msg_lyrics:
            collect['lyrics'] = msg_lyrics
        theme = extract_theme(content)
        if theme:
            collect['theme'] = theme

        if audio is None:
            set_mv_state(ctx.db, ctx.session, {'stage': STAGE_COLLECT, 'collect': collect})
            return HandlerResult(
                '做 MV 需要一段音频。你可以直接上传 mp3 / wav / m4a / aac / flac，'
                '也可以先让我生成一首歌，或者告诉我用哪首历史歌曲。',
                {
                    'route_action': 'mv_need_audio',
                    'domain': DOMAIN_MV,
                    'mv_stage': STAGE_COLLECT,
                },
            )

        source = Path(str(audio.get('path') or ''))
        if not source.is_file():
            set_mv_state(ctx.db, ctx.session, {'stage': STAGE_COLLECT, 'collect': collect})
            return HandlerResult(
                '这段音频已经不在了，可能被清理过。请重新上传，或先让我生成一首歌。',
                {
                    'route_action': 'mv_audio_missing',
                    'domain': DOMAIN_MV,
                    'mv_stage': STAGE_COLLECT,
                },
            )
        try:
            duration_ms, segment_count = probe_summary(source)
        except Exception as exc:  # noqa: BLE001  业务异常统一转成可读文案
            detail = getattr(exc, 'detail', None)
            message = detail.get('message') if isinstance(detail, dict) else str(exc)
            set_mv_state(ctx.db, ctx.session, {'stage': STAGE_COLLECT, 'collect': collect})
            return HandlerResult(
                '这段音频不能用于 MV：' + str(message or '无法解析')
                + '。换一段音频，或裁短后再试。',
                {
                    'route_action': 'mv_audio_invalid',
                    'domain': DOMAIN_MV,
                    'mv_stage': STAGE_COLLECT,
                },
            )

        style = _clean_theme(collect.get('theme'))
        lyrics = str(collect.get('lyrics') or '').strip()
        if not lyrics or not style:
            set_mv_state(ctx.db, ctx.session, {'stage': STAGE_COLLECT, 'collect': collect})
            if not lyrics and not style:
                prompt = (
                    '音频收到。做 MV 需要歌词和画面风格：请把完整歌词发给我'
                    '（可带 [Verse]/[Chorus] 等结构标签），并告诉我想要的画面风格'
                    '（例如『日系唯美』『复古胶片』）。有参考图也可以一起发（最多 3 张）。'
                )
            elif not lyrics:
                prompt = (
                    '音频收到。请把这首歌的完整歌词发给我（可带 [Verse]/[Chorus] 等结构标签），'
                    'MV 会按歌词顺序生成画面。有参考图也可以一起发（最多 3 张）。'
                )
            else:
                prompt = (
                    '歌词收到。这支 MV 用什么画面风格？例如『日系唯美』『复古胶片』。'
                    '有参考图也可以一起发（最多 3 张）。'
                )
            return HandlerResult(
                prompt,
                {
                    'route_action': 'mv_need_lyrics' if not lyrics else 'mv_need_theme',
                    'domain': DOMAIN_MV,
                    'mv_stage': STAGE_COLLECT,
                    'mv_audio': audio,
                },
            )

        params = {
            'theme': style,
            'lyrics': lyrics,
            'audio': audio,
            'audio_duration_ms': duration_ms,
            'segment_count': segment_count,
            'reference_ids': list(collect.get('reference_ids') or [])[:MAX_REFERENCES],
        }
        reply, payload = goto_params(ctx.db, ctx.session, params, {})
        return HandlerResult(reply, payload)


# MC9：这里不做模块级注册。处理器是否生效由 handlers.sync_media_handlers()
# 按 DLAB_AGENT_MEDIA_CHAT_ENABLED 统一决定，避免「import 即注册」绕过开关。
__all__ = [
    'ACTIVE_TASK_STATUSES',
    'FORCE_MODE',
    'MvChatHandler',
    'advance_after_resolution',
    'advance_chain_offer',
    'advance_keyframes',
    'create_mv_confirmation',
    'ensure_keyframe_confirmation',
    'expire_keyframe_cards',
    'extract_theme',
    'extract_lyrics',
    'get_mv_state',
    'goto_params',
    'keyframe_question',
    'load_task',
    'params_summary',
    'probe_summary',
    'regenerate_keyframes',
    'resolve_audio_source',
    'set_mv_state',
    'submit_mv',
]
