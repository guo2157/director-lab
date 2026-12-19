'''音乐音频接口的 Content-Type 回归测试（MC7 冒烟过程中发现的真实缺陷）。

缺陷：`app/music/api.py::get_audio` 把 media_type 硬编码成 `audio/mpeg`，
mock 渲染产出的是 WAV，浏览器会按 MP3 解析而播不出声（实测响应头
`content-type: audio/mpeg`、body 却是 RIFF/WAVE）。真实链路一旦产出
wav/flac 也会中招。修复后按实际后缀推断，推断不出时回退 audio/mpeg，
与 `app/mv/api.py::_media_response` 保持同一策略。

测试走真实 HTTP 端点，只把数据库与媒体目录指到临时目录。
'''
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from app.models import Base
from app.models.music import MusicTask


@pytest.fixture()
def env(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app

    media_dir = tmp_path / 'media'
    media_dir.mkdir()
    monkeypatch.setenv('DLAB_MEDIA_DIR', str(media_dir))
    monkeypatch.setenv('DLAB_MUSIC_TOOL_ENABLED', 'true')
    clear_settings_cache()

    engine = db_mod.make_engine('sqlite:///' + str(tmp_path / 'music_api.db'))
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(db_mod, 'engine', engine)
    monkeypatch.setattr(db_mod, 'SessionLocal', factory)

    yield TestClient(app), factory, media_dir
    clear_settings_cache()


def _create_task(factory, media_dir, filename: str) -> tuple[str, str]:
    '''造一条成功任务并把音频文件落到 media_dir/music 下。

    audio_path 存绝对路径：接口用 `relative_to(media_dir)` 做越界校验，
    相对路径会按进程 CWD 解析而被判成越界。
    '''
    task_id = 'mus_' + uuid.uuid4().hex[:8]
    audio = media_dir / 'music' / filename
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b'RIFF' + b'\x00' * 32 + b'WAVEfmt ' + b'\x00' * 16)
    session = factory()
    try:
        session.add(
            MusicTask(
                id=task_id,
                session_id='sess_ct',
                fingerprint='fp_' + task_id,
                title='',
                lyrics='',
                caption='',
                style='',
                mood='',
                vocal_gender='',
                free_text='',
                duration_seconds=3.0,
                seed=0,
                tiled_decode=False,
                status='succeeded',
                progress=1.0,
                audio_path=audio.as_posix(),
            )
        )
        session.commit()
    finally:
        session.close()
    return task_id, audio.as_posix()


def _content_type(resp) -> str:
    return (resp.headers.get('content-type') or '').split(';')[0].strip()


# Python 3.12 的 mimetypes 对 .wav 返回 audio/wav，部分系统 mime.types 仍为
# audio/x-wav；两者都是浏览器可播放的 WAV 类型，断言接受任一即可。
WAV_CONTENT_TYPES = {'audio/wav', 'audio/x-wav'}


def test_wav产物按后缀返回wav音频类型(env):
    client, factory, media_dir = env
    task_id, _ = _create_task(factory, media_dir, 'sample.wav')

    resp = client.get('/api/music/tasks/' + task_id + '/audio')

    assert resp.status_code == 200, resp.text
    assert _content_type(resp) in WAV_CONTENT_TYPES


def test_mp3产物仍是audio_mpeg基线不变(env):
    client, factory, media_dir = env
    task_id, _ = _create_task(factory, media_dir, 'sample.mp3')

    resp = client.get('/api/music/tasks/' + task_id + '/audio')

    assert resp.status_code == 200, resp.text
    assert _content_type(resp) == 'audio/mpeg'


def test_无法推断后缀时回退audio_mpeg(env):
    '''真实产物与 mock 产物都没有后缀时，仍要能播，不能给出 octet-stream。'''
    client, factory, media_dir = env
    task_id, _ = _create_task(factory, media_dir, 'noext')

    resp = client.get('/api/music/tasks/' + task_id + '/audio')

    assert resp.status_code == 200, resp.text
    assert _content_type(resp) == 'audio/mpeg'


def test_下载模式带附件文件名与正确后缀(env):
    client, factory, media_dir = env
    task_id, _ = _create_task(factory, media_dir, 'dl.wav')

    resp = client.get('/api/music/tasks/' + task_id + '/audio?download=1')

    assert resp.status_code == 200, resp.text
    disposition = resp.headers.get('content-disposition') or ''
    assert 'attachment' in disposition
    assert ('music_' + task_id + '.wav') in disposition
    assert _content_type(resp) in WAV_CONTENT_TYPES


def test_音频文件缺失时返回404(env):
    client, factory, media_dir = env
    task_id, audio_path = _create_task(factory, media_dir, 'gone.wav')
    from pathlib import Path

    Path(audio_path).unlink()

    resp = client.get('/api/music/tasks/' + task_id + '/audio')

    assert resp.status_code == 404
    assert resp.json()['detail']['code'] == 'music_audio_not_found'
