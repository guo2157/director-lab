'''MC3 媒体任务桥单元测试。

覆盖 docs/agent-media/media-chat-plan.md §MC3 验收清单：
- 音乐 / MV 状态推进映射到统一 TaskStage，进度只增不减
- 产物只写一次（重复同步、恢复对账都不重复写消息）
- 钩子抛异常不影响媒体任务本身
- 页面发起的任务（没挂 TaskStage）完全不处理
- 会话已归档时不写消息，只推进 Task
- 消息取号连续不冲突
- eta_seconds 把短剧队列算进去（P15）
- 恢复对账能闭环媒体任务
- task_payload 带媒体信息块（P30）
'''
from datetime import datetime, timedelta

import pytest
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.models import Base, ids
from app.models.agent import AgentMessage, AgentSession
from app.models.music import MusicTask
from app.models.mv import MvSegment, MvTask
from app.models.narrative import Project
from app.models.production import Job
from app.models.task import Task
from app.services import media_task_bridge as bridge
from app.services import task_orchestrator as orch


@pytest.fixture()
def db(tmp_path):
    engine = make_engine('sqlite:///' + str(tmp_path / 'bridge.db'))
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    yield session
    session.close()


def _mk_session(db, *, status='active'):
    row = AgentSession(id=ids.new_id('ses'), title='测试会话', status=status)
    db.add(row)
    db.commit()
    return row


def _mk_music(db, *, status='queued', progress=0.0, audio_path=None, **kw):
    row = MusicTask(
        id=ids.music_task_id(),
        session_id='ses_page',
        fingerprint='fp',
        title='测试歌曲',
        status=status,
        progress=progress,
        audio_path=audio_path,
        **kw,
    )
    db.add(row)
    db.commit()
    return row


def _mk_mv(db, *, status='queued', progress=0.0, output_path=None, **kw):
    row = MvTask(
        id=ids.mv_task_id(),
        machine_id='machine',
        audio_path='/tmp/a.wav',
        audio_hash='h' * 8,
        audio_duration_ms=15000,
        theme='海边',
        fingerprint='fp',
        status=status,
        progress=progress,
        output_path=output_path,
        **kw,
    )
    db.add(row)
    db.commit()
    return row


def _mk_host_task(db, session_id, *, task_type='music', title='音乐生成'):
    task = orch.create_task(db, session_id=session_id, task_type=task_type, title=title)
    db.commit()
    return task


def _attach_music(db, session, music):
    task = _mk_host_task(db, session.id, task_type='music')
    stage = bridge.attach_media_stage(
        db,
        task=task,
        ref_type=bridge.REF_MUSIC,
        ref_id=music.id,
        stage_key='music',
        stage_name='音乐生成',
    )
    db.commit()
    return task, stage


def _attach_mv(db, session, mv):
    task = _mk_host_task(db, session.id, task_type='mv', title='MV 生成')
    stage = bridge.attach_media_stage(
        db,
        task=task,
        ref_type=bridge.REF_MV,
        ref_id=mv.id,
        stage_key='mv',
        stage_name='MV 生成',
    )
    db.commit()
    return task, stage


def _assistant_messages(db):
    return (
        db.query(AgentMessage)
        .filter(AgentMessage.role == 'assistant')
        .order_by(AgentMessage.seq)
        .all()
    )


def test_music_status_maps_to_stage(db):
    session = _mk_session(db)
    music = _mk_music(db, status='queued')
    task, stage = _attach_music(db, session, music)
    # 排队期阶段保持 pending：卡片应显示排队中而不是执行中
    assert stage.status == 'pending'
    assert task.status == 'queued'

    music.status = 'running'
    music.progress = 0.4
    db.commit()
    assert bridge.on_music_status(db, music.id) == 1
    db.refresh(stage)
    db.refresh(task)
    assert stage.status == 'running'
    assert stage.progress == 40
    assert task.status == 'running'

    music.status = 'succeeded'
    music.progress = 1.0
    music.audio_path = '/tmp/music.mp3'
    db.commit()
    assert bridge.on_music_status(db, music.id) == 1
    db.refresh(stage)
    db.refresh(task)
    assert stage.status == 'succeeded'
    assert task.status == 'completed'


def test_media_progress_never_goes_back(db):
    session = _mk_session(db)
    music = _mk_music(db, status='running', progress=0.8)
    _task, stage = _attach_music(db, session, music)
    bridge.on_music_status(db, music.id)
    db.refresh(stage)
    assert stage.progress == 80

    # 重新生成会把媒体侧进度归零，卡片进度不能跟着倒退
    music.progress = 0.1
    db.commit()
    bridge.on_music_status(db, music.id)
    db.refresh(stage)
    assert stage.progress == 80


def test_page_task_without_stage_is_ignored(db):
    music = _mk_music(db, status='succeeded', audio_path='/tmp/x.mp3')
    assert bridge.on_music_status(db, music.id) == 0
    assert db.query(Task).count() == 0
    assert db.query(AgentMessage).count() == 0


def test_hook_swallows_sync_error(db, monkeypatch):
    session = _mk_session(db)
    music = _mk_music(db, status='running')
    _attach_music(db, session, music)

    def _boom(*args, **kwargs):
        raise RuntimeError('boom')

    monkeypatch.setattr(bridge, 'sync_music_task', _boom)
    # 桥接失败必须被吞掉：钩子返回 0，媒体任务状态不受影响
    assert bridge.on_music_status(db, music.id) == 0
    db.refresh(music)
    assert music.status == 'running'


def test_archived_session_skips_artifact_message(db):
    session = _mk_session(db, status='archived')
    music = _mk_music(db, status='running')
    task, _stage = _attach_music(db, session, music)

    music.status = 'succeeded'
    music.progress = 1.0
    music.audio_path = '/tmp/m.mp3'
    db.commit()
    bridge.on_music_status(db, music.id)

    # 归档会话不写消息，但统一任务仍要闭环
    assert db.query(AgentMessage).count() == 0
    db.refresh(task)
    assert task.status == 'completed'


def test_music_artifact_written_once(db):
    session = _mk_session(db)
    music = _mk_music(db, status='running')
    _attach_music(db, session, music)

    music.status = 'succeeded'
    music.progress = 1.0
    music.audio_path = '/tmp/m.mp3'
    db.commit()
    bridge.on_music_status(db, music.id)
    # 重复同步（重试、恢复对账）不得再写一条气泡
    bridge.on_music_status(db, music.id)
    bridge.on_music_status(db, music.id)

    rows = _assistant_messages(db)
    assert len(rows) == 1
    artifacts = rows[0].payload['artifacts']
    assert len(artifacts) == 1
    assert artifacts[0]['kind'] == 'music_song'
    assert artifacts[0]['ref_id'] == music.id
    # 媒体产物不绑项目（P29）
    assert artifacts[0]['project_id'] is None


def test_mv_keyframes_and_output_artifacts(db):
    session = _mk_session(db)
    mv = _mk_mv(db, status='queued')
    task, stage = _attach_mv(db, session, mv)

    seg = MvSegment(
        id='mvs_test0001',
        task_id=mv.id,
        seq=1,
        start_ms=0,
        end_ms=15000,
        target_frames=362,
        description='海边日落',
        status='keyframe_ready',
        keyframe_path='/tmp/kf1.png',
    )
    db.add(seg)
    mv.status = 'awaiting_keyframe_confirmation'
    mv.progress = 0.3
    db.commit()
    bridge.on_mv_status(db, mv.id)

    rows = _assistant_messages(db)
    assert len(rows) == 1
    assert rows[0].payload['artifacts'][0]['kind'] == 'mv_keyframes'

    mv.status = 'succeeded'
    mv.progress = 1.0
    mv.output_path = '/tmp/mv.mp4'
    db.commit()
    bridge.on_mv_status(db, mv.id)

    rows = _assistant_messages(db)
    assert len(rows) == 2
    assert rows[-1].payload['artifacts'][0]['kind'] == 'mv_output'
    db.refresh(stage)
    db.refresh(task)
    assert stage.status == 'succeeded'
    assert task.status == 'completed'


def test_mv_segment_status_refreshes_stage(db):
    session = _mk_session(db)
    mv = _mk_mv(db, status='generating_segments', progress=0.3)
    task, stage = _attach_mv(db, session, mv)

    done = MvSegment(
        id='mvs_seg00001', task_id=mv.id, seq=1, start_ms=0, end_ms=15000,
        target_frames=362, status='succeeded', video_path='/tmp/s1.mp4',
        keyframe_path='/tmp/k1.png',
    )
    running = MvSegment(
        id='mvs_seg00002', task_id=mv.id, seq=2, start_ms=15000, end_ms=30000,
        target_frames=362, status='generating_video', keyframe_path='/tmp/k2.png',
    )
    db.add_all([done, running])
    db.commit()

    bridge.on_mv_segment_status(db, running.id)
    db.refresh(stage)
    db.refresh(task)
    assert stage.status == 'running'
    # 2 段里 1 段完成 → 50%
    assert stage.progress == 50
    assert '1/2' in (task.current_message or '')


def test_reconcile_closes_media_task(db):
    session = _mk_session(db)
    music = _mk_music(db, status='running')
    task, _stage = _attach_music(db, session, music)

    # 模拟桥接丢失：媒体任务已经完成，统一任务还停在初始态
    music.status = 'succeeded'
    music.progress = 1.0
    music.audio_path = '/tmp/m.mp3'
    db.commit()

    closed = orch.reconcile_orphan_tasks(db)
    assert closed == 1
    db.refresh(task)
    assert task.status == 'completed'


def test_message_seq_is_continuous(db):
    session = _mk_session(db)

    music = _mk_music(db, status='running')
    _attach_music(db, session, music)
    music.status = 'succeeded'
    music.progress = 1.0
    music.audio_path = '/tmp/m.mp3'
    db.commit()
    bridge.on_music_status(db, music.id)

    mv = _mk_mv(db, status='queued')
    _attach_mv(db, session, mv)
    mv.status = 'succeeded'
    mv.progress = 1.0
    mv.output_path = '/tmp/mv.mp4'
    db.commit()
    bridge.on_mv_status(db, mv.id)

    seqs = [m.seq for m in _assistant_messages(db)]
    assert len(seqs) == 2
    assert seqs == list(range(1, len(seqs) + 1))
    assert len(set(seqs)) == len(seqs)


def test_eta_counts_pipeline_queue(db):
    finished = _mk_music(db, status='succeeded', audio_path='/tmp/done.mp3')
    finished.started_at = datetime.now() - timedelta(seconds=60)
    finished.finished_at = datetime.now()
    db.commit()

    music = _mk_music(db, status='queued')
    baseline = bridge.eta_seconds(db, bridge.REF_MUSIC, music.id)
    assert baseline is not None

    project = Project(
        id=ids.project_id(),
        name='项目',
        aspect_ratio='9:16',
        creation_type='script',
        status='active',
        created_at=datetime.now(),
        updated_at=datetime.now(),
    )
    db.add(project)
    db.flush()
    db.add(
        Job(
            id=ids.job_id(),
            project_id=project.id,
            job_type='generate',
            status='queued',
            attempts=0,
            priority=0,
            submission_state='not_submitted',
            created_at=datetime.now(),
        )
    )
    db.commit()

    with_queue = bridge.eta_seconds(db, bridge.REF_MUSIC, music.id)
    # 短剧还有排队任务时 worker 不会认领音乐，预计剩余必须相应变大（P15）
    assert with_queue is not None
    assert with_queue > baseline


def test_task_payload_media_block(db):
    session = _mk_session(db)
    music = _mk_music(db, status='queued')
    task, _stage = _attach_music(db, session, music)

    payload = orch.task_payload(db, task)
    assert payload['project_id'] is None
    assert payload['stages'][0]['ref_type'] == bridge.REF_MUSIC
    assert payload['stages'][0]['ref_id'] == music.id
    assert payload['media']['ref_type'] == bridge.REF_MUSIC
    assert payload['media']['ref_id'] == music.id
    assert payload['media']['queue_position'] == 1
    assert 'eta_seconds' in payload['media']
