"""一次性演示：用 render_mock 跑通 digital/sing 全链路，把成片落到 /tmp 供查看。

不修改任何生产数据：使用临时 SQLite + 临时媒体目录，结尾清理。
"""
from __future__ import annotations

import hashlib
import io
import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.database import make_engine
from app.models.base import Base
from app.models.mv import MvTask
from app.mv import executor as mv_executor
from app.mv import media as mv_media
from app.mv import service


def _make_wav(path, seconds):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-nostdin", "-f", "lavfi",
                    "-i", f"sine=frequency=440:duration={seconds}",
                    "-c:a", "pcm_s16le", str(path)], check=True, capture_output=True, timeout=120)


def _make_mp4(path, seconds):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-nostdin", "-f", "lavfi",
                    "-i", f"testsrc=size=512x288:rate=24:duration={seconds}",
                    "-r", "24", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)],
                   check=True, capture_output=True, timeout=300)
    return path.read_bytes()


def _png(color):
    b = io.BytesIO(); Image.new("RGB", (64, 36), color).save(b, "PNG"); return b.getvalue()


def _ref(tmp, tag, color):
    p = tmp / f"ref_{tag}.png"; data = _png(color); p.write_bytes(data)
    return p, hashlib.sha256(data).hexdigest()


def _wire(tmp, monkeypatch_like):
    media = tmp / "media"; media.mkdir()
    engine = make_engine(f"sqlite:///{tmp/'d.db'}"); Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    s = Settings(data_dir=tmp, media_dir=media, render_mock=True, mv_tool_enabled=True,
                 mv_history_limit=10, mv_max_segments=8, mv_digital_max_segments=8,
                 mv_audio_max_seconds=60, mv_digital_max_seconds=60, mv_min_free_bytes=0)
    service.get_settings = lambda: s
    mv_executor.get_settings = lambda: s
    mv_media.get_settings = lambda: s
    mv_executor.SessionLocal = factory
    import app.mv.assets as assets
    assets.generate_asset_specs = lambda theme, lyrics="": {"characters": [], "scenes": [], "props": []}
    return factory, tmp


def _run(kind, out_path):
    tmp = Path(tempfile.mkdtemp(prefix=f"mockdemo_{kind}_"))
    factory, tmp = _wire(tmp, None)
    db = factory()
    clip = _make_mp4(tmp / "clip.mp4", 20.0); png = _png((5, 5, 5))
    import app.services.mock_render as mr
    mr.mock_outputs = lambda outputs, job_id: [{"content": png if next(iter(outputs)) == "cover" else clip}]
    wav = tmp / "a.wav"; _make_wav(wav, 6.0)
    if kind == "digital":
        ref, h = _ref(tmp, "p", (120, 80, 40)); ref2, h2 = _ref(tmp, "s", (40, 80, 120))
        task = service.create_task_from_paths(db, audio_tmp_path=wav, audio_source="upload",
            theme="口播演示", lyrics="大家好，这是口播全链路 mock 演示。",
            reference_tmp_paths=[(ref, h), (ref2, h2)], reference_roles=["portrait", "scene"],
            task_type="digital", aspect_ratio="9:16", review_mode="manual",
            expression_style="lively", commit=True)
    else:
        ref, h = _ref(tmp, "c", (90, 60, 30))
        task = service.create_task_from_paths(db, audio_tmp_path=wav, audio_source="upload",
            theme="唱歌演示", lyrics="啦啦啦 这是一段演示歌词",
            reference_tmp_paths=[(ref, h)], reference_roles=["composite"],
            task_type="sing", aspect_ratio="9:16", singing_style="rock",
            singing_mood="passionate", motion_level="large", commit=True)
    tid = task.id
    service.claim_next_task(db); mv_executor.execute_task(tid); db.expire_all()
    st = db.get(MvTask, tid).status
    if kind == "digital":
        service.confirm_master(db, tid)
    else:
        service.confirm_keyframes(db, tid)
    while True:
        picked = service.claim_next_subtask(db)
        if picked is None:
            break
        mv_executor.execute_subtask(tid, picked[1].id); db.expire_all()
    service.claim_next_task(db); mv_executor.execute_task(tid); db.expire_all()
    final = db.get(MvTask, tid)
    db.close()
    info = dict(kind=kind, status=final.status, err=final.error_message,
                master_status=st, segs=len(service.list_segments(db, tid)) if False else final.segment_count)
    if final.output_path and Path(final.output_path).is_file():
        shutil.copy(final.output_path, out_path)
        info["out"] = str(out_path)
        info["size"] = Path(out_path).stat().st_size
    return info


if __name__ == "__main__":
    for kind, out in (("digital", "/tmp/mock_digital_成片.mp4"), ("sing", "/tmp/mock_sing_成片.mp4")):
        r = _run(kind, out)
        print(r)
