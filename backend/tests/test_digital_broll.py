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
