'''音乐执行器 mock 渲染测试（D-11 / MC7 冒烟前置）。

背景：MV executor 早就有 render_mock 分支，音乐 executor 没有——无 ComfyUI 的环境里
「写歌 → 出片」永远停在 comfy_unreachable，导致 MC7 的产物截图无法补齐。本文件锁定
补齐后的行为，覆盖：
- mock 开启：不碰 ComfyUI，按任务时长产出 WAV + 波形，状态走到 succeeded；
- 时长钳制：过小回落到 1 秒下限，为 0 时回落到默认时长；
- mock 关闭：仍然走 ComfyUI 分支（不静默走 mock）；
- ffmpeg 失败：落 mock_render_failed，不伪造成功；
- 期间被取消：保持取消语义，不把 cancelled 覆盖成 succeeded；
- 任务桥只触发一次：mock 分支复用 _update，不能额外再触发一轮产物消息。

整条链路真实调用 ffmpeg / ffprobe（与 test_mv_e2e_mock.py 一致），ComfyUI 全部打桩。
'''
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.database import make_engine
from app.integrations.comfyui import ComfyUIError
from app.models.base import Base
from app.models.music import MusicTask
from app.music import executor as music_executor


@pytest.fixture()
def mock_env(tmp_path, monkeypatch):
    media_dir = tmp_path / 'media'
    media_dir.mkdir()
    engine = make_engine('sqlite:///' + str(tmp_path / 'music_mock.db'))
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    settings = Settings(
        data_dir=tmp_path,
        media_dir=media_dir,
        render_mock=True,
        music_tool_enabled=True,
        music_default_duration_seconds=2,
        music_max_duration_seconds=300,
    )
    monkeypatch.setattr(music_executor, 'get_settings', lambda: settings)
    # executor 用模块级 SessionLocal 开短事务，指向同一个临时库
    monkeypatch.setattr(music_executor, 'SessionLocal', factory)
    db = factory()
    try:
        yield db, settings, media_dir, factory
    finally:
        db.close()


def _make_task(db, *, task_id='mus_mock_0001', duration=3.0, status='running'):
    task = MusicTask(
        id=task_id,
        session_id='sess_mock',
        fingerprint='fp_mock',
        title='占位测试曲',
        lyrics='[Verse]\n夏天的风',
        caption='pop, warm',
        duration_seconds=duration,
        seed=7,
        tiled_decode=False,
        status=status,
    )
    db.add(task)
    db.commit()
    return task_id


def _reload(factory, task_id):
    session = factory()
    try:
        return session.get(MusicTask, task_id)
    finally:
        session.close()


def test_mock开启时产出音频与波形并标记成功(mock_env, monkeypatch):
    db, _settings, media_dir, factory = mock_env
    # mock 分支绝不能碰实例池：一旦调用即失败
    import app.integrations.comfyui_pool as pool_mod

    def _boom():
        raise AssertionError('render_mock 开启时不应访问 ComfyUI 实例池')

    monkeypatch.setattr(pool_mod, 'acquire_client_by_load', _boom)

    # 任务桥触发次数：mock 分支复用 _update，成功后只应触发一次
    import app.services.media_task_bridge as bridge_mod

    calls = []

    def _on_music_status(_db, tid):
        calls.append(tid)
        return 1

    monkeypatch.setattr(bridge_mod, 'on_music_status', _on_music_status)

    task_id = _make_task(db, duration=3.0)
    result = music_executor.execute_task(task_id)

    assert result['ok'] is True and result.get('mock') is True
    task = _reload(factory, task_id)
    assert task.status == 'succeeded'
    assert task.progress == 1.0
    assert task.error_code is None
    audio = Path(task.audio_path)
    assert audio.exists() and audio.suffix == '.wav'
    assert audio.parent == media_dir / 'music'
    # ffprobe 实测时长应接近 3 秒（正弦波，允许一定误差）
    assert task.duration_ms is not None and 2700 <= task.duration_ms <= 3300
    assert task.waveform_path is not None
    assert Path(task.waveform_path).exists()
    assert task.finished_at is not None
    assert calls == [task_id]


def test_mock时长下限钳制到1秒(mock_env):
    db, _settings, _media_dir, factory = mock_env
    task_id = _make_task(db, task_id='mus_mock_short', duration=0.2)

    result = music_executor.execute_task(task_id)

    assert result['ok'] is True
    task = _reload(factory, task_id)
    assert task.duration_ms is not None and 900 <= task.duration_ms <= 1200


def test_mock时长为0时回落到默认时长(mock_env):
    db, _settings, _media_dir, factory = mock_env
    # MusicTask.duration_seconds 非空，用 0 触发『取不到』分支
    task_id = _make_task(db, task_id='mus_mock_zero', duration=0.0)

    result = music_executor.execute_task(task_id)

    assert result['ok'] is True
    task = _reload(factory, task_id)
    # 默认时长 2 秒（夹具里改小，避免测试里生成 60 秒音频）
    assert task.duration_ms is not None and 1700 <= task.duration_ms <= 2300


def test_mock关闭时仍走ComfyUI分支(mock_env, monkeypatch):
    db, settings, _media_dir, factory = mock_env
    real_settings = Settings(
        data_dir=settings.data_dir,
        media_dir=settings.media_dir,
        render_mock=False,
        music_tool_enabled=True,
    )
    monkeypatch.setattr(music_executor, 'get_settings', lambda: real_settings)

    import app.integrations.comfyui_pool as pool_mod

    hits = []

    def _unreachable():
        hits.append(1)
        raise ComfyUIError('comfy_unreachable', '实例池为空')

    monkeypatch.setattr(pool_mod, 'acquire_client_by_load', _unreachable)

    task_id = _make_task(db, task_id='mus_real_0001', duration=3.0)
    result = music_executor.execute_task(task_id)

    assert result == {'ok': False, 'reason': 'comfy_unreachable'}
    assert hits == [1]  # 确实走了 ComfyUI 分支
    task = _reload(factory, task_id)
    assert task.status == 'failed'
    assert task.error_code == 'comfy_unreachable'
    # 不能留下任何 mock 产物
    assert task.audio_path is None


def test_mock生成失败时落mock_render_failed(mock_env, monkeypatch):
    db, _settings, _media_dir, factory = mock_env

    class _Proc:
        returncode = 1
        stdout = b''
        stderr = b'No such filter: sine'

    monkeypatch.setattr(music_executor.subprocess, 'run', lambda *a, **k: _Proc())

    task_id = _make_task(db, task_id='mus_mock_fail', duration=3.0)
    result = music_executor.execute_task(task_id)

    assert result == {'ok': False, 'reason': 'mock_render_failed'}
    task = _reload(factory, task_id)
    assert task.status == 'failed'
    assert task.error_code == 'mock_render_failed'
    assert '占位音频' in (task.error_message or '')


def test_mock生成期间被取消不覆盖成成功(mock_env, monkeypatch):
    db, _settings, _media_dir, factory = mock_env
    monkeypatch.setattr(music_executor, '_is_running', lambda _tid: False)

    task_id = _make_task(db, task_id='mus_mock_cancel', duration=3.0)
    result = music_executor.execute_task(task_id)

    assert result == {'ok': False, 'reason': 'cancelled'}
    task = _reload(factory, task_id)
    # 取消语义优先：任务状态交给取消流程处理，不能被改写成 succeeded
    assert task.status == 'running'
    assert task.audio_path is None


def test_非running任务直接返回not_running(mock_env):
    db, _settings, _media_dir, _factory = mock_env
    task_id = _make_task(db, task_id='mus_mock_queued', duration=3.0, status='queued')

    assert music_executor.execute_task(task_id) == {'ok': False, 'reason': 'not_running'}


def test_占位音频是16000赫兹单声道(mock_env):
    '''占位音频规格要与产物展示一致，避免前端播放器/波形出现异常参数。'''
    db, _settings, _media_dir, factory = mock_env
    task_id = _make_task(db, task_id='mus_mock_fmt', duration=1.0)

    assert music_executor.execute_task(task_id)['ok'] is True
    task = _reload(factory, task_id)
    proc = subprocess.run(
        [
            'ffprobe', '-v', 'error', '-select_streams', 'a:0',
            '-show_entries', 'stream=sample_rate,channels,codec_name',
            '-of', 'default=noprint_wrappers=1', str(task.audio_path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0
    assert 'sample_rate=16000' in proc.stdout
    assert 'channels=1' in proc.stdout
