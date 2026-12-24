"""B-roll 镜头插图：工作流构建（纯函数）+ 生成流程（替身客户端）。"""
from __future__ import annotations

import pytest

from app.integrations.comfyui import ComfyUIError
from app.mv import broll
from app.mv import workflow as mv_workflow
from app.services.workflow_inject import parse_workflow


def test_broll_workflow_uses_master_canvas_per_aspect():
    wf, node_id = mv_workflow.build_broll_workflow(
        visual_brief="原子结构示意图", aspect_ratio="9:16", script_text="原子由核与电子组成", seed=11
    )
    parsed = parse_workflow(wf)
    assert parsed.errors == []
    assert node_id in wf
    from app.mv.workflow import digital_master_size

    width, height = digital_master_size("9:16")
    dims = {
        (n["inputs"].get("width"), n["inputs"].get("height"))
        for n in wf.values()
        if isinstance(n.get("inputs"), dict) and "width" in n["inputs"]
    }
    assert (width, height) in dims

    prompt = mv_workflow.build_broll_prompt(
        visual_brief="原子结构示意图", script_text="原子由核与电子组成", aspect_ratio="9:16"
    )
    assert "原子结构示意图" in prompt and "竖屏" in prompt and "无任何文字" in prompt


def test_broll_workflow_builds_with_empty_brief():
    # 空 brief 的拒绝在 generate_broll_image 层（ValueError），工作流构建本身不炸
    wf, node_id = mv_workflow.build_broll_workflow(visual_brief="", aspect_ratio="16:9", seed=1)
    assert node_id and wf


class FakeClient:
    def __init__(self, *, fail_error: str | None = None, history: dict | None = None):
        self.fail_error = fail_error
        self.history = history
        self.submitted: list[tuple[str, dict]] = []
        self.downloads: list[str] = []

    def submit_prompt(self, wf, client_id="x"):
        self.submitted.append((client_id, wf))
        return "pid_1"

    def wait_for_job_http(self, prompt_id, poll_deadline=None):
        if self.fail_error:
            return False, self.fail_error
        return True, None

    def get_history(self, prompt_id):
        return self.history

    def extract_outputs(self, history):
        return history.get("outputs", {}) if history else {}

    def download_file(self, filename, subfolder="", file_type="output"):
        self.downloads.append(filename)
        return b"\x89PNG\r\n\x1a\n" + b"0" * 32


def _history(node_id="9"):
    return {"outputs": {node_id: [{"filename": "broll_00001_.png", "subfolder": "", "type": "output"}]}}


def test_generate_broll_image_writes_file(tmp_path):
    _wf, node_id = mv_workflow.build_broll_workflow(visual_brief="示意图", aspect_ratio="1:1", seed=3)
    client = FakeClient(history=_history(node_id))
    out = broll.generate_broll_image(
        client, shot_seq=2, visual_brief="示意图", aspect_ratio="1:1",
        out_path=tmp_path / "broll.png", seed=5, client_id="cid",
    )
    assert out.is_file() and out.read_bytes().startswith(b"\x89PNG")
    assert client.submitted[0][0] == "cid"
    assert client.downloads == ["broll_00001_.png"]


def test_generate_broll_image_errors(tmp_path):
    with pytest.raises(ValueError, match="缺少画面说明"):
        broll.generate_broll_image(
            FakeClient(), shot_seq=1, visual_brief="  ", aspect_ratio="9:16", out_path=tmp_path / "x.png"
        )
    with pytest.raises(ComfyUIError):
        broll.generate_broll_image(
            FakeClient(fail_error="oom"), shot_seq=1, visual_brief="示意图", aspect_ratio="9:16",
            out_path=tmp_path / "x.png",
        )
    with pytest.raises(ComfyUIError, match="history"):
        broll.generate_broll_image(
            FakeClient(history=None), shot_seq=1, visual_brief="示意图", aspect_ratio="9:16",
            out_path=tmp_path / "x.png",
        )
    # 输出节点无产物
    empty = FakeClient(history={"outputs": {"1": [{"filename": "a.png"}]}})
    with pytest.raises(ComfyUIError, match="无产物"):
        broll.generate_broll_image(
            empty, shot_seq=1, visual_brief="示意图", aspect_ratio="9:16", out_path=tmp_path / "x.png"
        )


def test_fill_task_broll_images(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.models import Base
    from app.models.digital import DigitalShot
    from app.models.mv import MvTask
    from app.mv import broll as broll_module

    engine = create_engine(f"sqlite:///{tmp_path / 'broll.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = factory()
    task = MvTask(
        id="task_broll", machine_id="m", task_type="digital", status="generated",
        aspect_ratio="9:16", fingerprint="f" * 64, audio_hash="h" * 64,
        audio_path=str(tmp_path / "audio.wav"), audio_duration_ms=4000,
    )
    db.add(task)
    db.flush()
    db.add(DigitalShot(
        id="dsh_1", task_id="task_broll", seq=1, shot_type="presenter",
        start_ms=0, end_ms=2000, script_text="口播", visual_brief="", caption_text="口播",
    ))
    db.add(DigitalShot(
        id="dsh_2", task_id="task_broll", seq=2, shot_type="broll_image",
        start_ms=2000, end_ms=4000, script_text="插图", visual_brief="原子结构示意图",
        caption_text="插图",
    ))
    db.commit()

    settings = type("S", (), {"media_dir": tmp_path / "media"})()
    monkeypatch.setattr("app.mv.service.get_settings", lambda: settings)
    monkeypatch.setattr("app.mv.service.task_dir", lambda task_id: tmp_path / "media" / task_id)

    class _Client(FakeClient):
        pass

    _wf, node_id = mv_workflow.build_broll_workflow(visual_brief="x", aspect_ratio="9:16", seed=1)
    client = _Client(history=_history(node_id))
    filled = broll_module.fill_task_broll_images(db, task, client_factory=lambda: (client, {"base_url": "http://x"}))
    assert filled == [2]
    shot = db.get(DigitalShot, "dsh_2")
    assert shot.image_path and shot.image_path.endswith("dsh_2.png")
    assert (tmp_path / "media" / "task_broll" / "shots" / "dsh_2.png").is_file()
    # 已有图的镜头再跑一次不会被覆盖
    assert broll_module.fill_task_broll_images(db, task, client_factory=lambda: (client, {})) == []
    db.close()


def test_generate_shot_broll_image_single_shot(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.models import Base
    from app.models.digital import DigitalShot
    from app.models.mv import MvTask
    from app.mv import broll as broll_module

    engine = create_engine(f"sqlite:///{tmp_path / 'broll2.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = factory()
    task = MvTask(
        id="task_single", machine_id="m", task_type="digital", status="generated",
        aspect_ratio="9:16", fingerprint="f" * 64, audio_hash="h" * 64,
        audio_path=str(tmp_path / "audio.wav"), audio_duration_ms=6000,
    )
    db.add(task)
    db.flush()
    db.add(DigitalShot(
        id="dsh_p", task_id="task_single", seq=1, shot_type="presenter",
        start_ms=0, end_ms=2000, script_text="口播", visual_brief="", caption_text="口播",
    ))
    db.add(DigitalShot(
        id="dsh_b", task_id="task_single", seq=2, shot_type="broll_image",
        start_ms=2000, end_ms=4000, script_text="插图", visual_brief="示意图",
        caption_text="插图",
    ))
    db.add(DigitalShot(
        id="dsh_briefless", task_id="task_single", seq=3, shot_type="broll_image",
        start_ms=4000, end_ms=6000, script_text="插图", visual_brief="",
        caption_text="插图",
    ))
    db.commit()

    settings = type("S", (), {"media_dir": tmp_path / "media"})()
    monkeypatch.setattr("app.mv.service.get_settings", lambda: settings)
    monkeypatch.setattr("app.mv.service.task_dir", lambda task_id: tmp_path / "media" / task_id)
    shots_dir = tmp_path / "media" / "task_single" / "shots"
    shots_dir.mkdir(parents=True)
    old_file = shots_dir / "dsh_b.png"
    old_file.write_bytes(b"OLD-IMAGE")
    shot = db.get(DigitalShot, "dsh_b")
    shot.image_path = old_file.as_posix()
    db.commit()

    _wf, node_id = mv_workflow.build_broll_workflow(visual_brief="x", aspect_ratio="9:16", seed=1)

    # 失败：保留旧图与旧 image_path，只记录 error_*，并清掉临时文件
    failing = FakeClient(fail_error="oom", history=_history(node_id))
    with pytest.raises(ComfyUIError):
        broll_module.generate_shot_broll_image(
            db, task, shot, client_factory=lambda: (failing, {})
        )
    db.refresh(shot)
    assert shot.image_path == old_file.as_posix()
    assert old_file.read_bytes() == b"OLD-IMAGE"
    assert shot.error_code == "broll_generation_failed" and "oom" in shot.error_message
    assert not (shots_dir / "dsh_b.tmp.png").exists()

    # 成功：原子替换旧图并清掉错误
    client = FakeClient(history=_history(node_id))
    broll_module.generate_shot_broll_image(db, task, shot, client_factory=lambda: (client, {}))
    db.refresh(shot)
    assert shot.image_path == (shots_dir / "dsh_b.png").as_posix()
    assert old_file.read_bytes().startswith(b"\x89PNG")
    assert shot.error_code is None and shot.error_message is None
    assert not (shots_dir / "dsh_b.tmp.png").exists()

    # 主播镜头 / 缺画面说明的插图镜头分别被拒
    with pytest.raises(HTTPException) as exc:
        broll_module.generate_shot_broll_image(
            db, task, db.get(DigitalShot, "dsh_p"), client_factory=lambda: (client, {})
        )
    assert exc.value.detail["code"] == "digital_shot_material_invalid"
    with pytest.raises(HTTPException) as exc:
        broll_module.generate_shot_broll_image(
            db, task, db.get(DigitalShot, "dsh_briefless"), client_factory=lambda: (client, {})
        )
    assert exc.value.detail["code"] == "digital_broll_brief_required"
    db.close()
