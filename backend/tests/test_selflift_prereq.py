"""H3 二采分段模板（SelfLift）前置校验：缺节点/模型时提示安装，不再降级云端模板。"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.integrations.comfyui import ComfyUIError
from app.mv import workflow as mv_workflow
from app.services.workflow_inject import find_output_nodes

WF_DIR = Path(__file__).resolve().parents[1] / "data" / "workflows"


class FakeClient:
    def __init__(self, object_info: dict, base_url: str = "http://fake"):
        self.base_url = base_url
        self.object_info = object_info
        self.calls: list[str] = []

    def _request(self, method: str, path: str):
        node = path.rsplit("/", 1)[-1]
        self.calls.append(node)
        return self.object_info


def _selflift_info(upscaler_choices: list[str]) -> dict:
    return {
        "SelfLiftH3Sampler": {
            "input": {"required": {"upscaler_model": [list(upscaler_choices), {}]}}
        }
    }


@pytest.fixture(autouse=True)
def _clear_caches():
    mv_workflow._NODE_INFO_CACHE.clear()
    mv_workflow._VRAM_CACHE.clear()
    yield
    mv_workflow._NODE_INFO_CACHE.clear()
    mv_workflow._VRAM_CACHE.clear()


def test_segment_template_is_selflift_and_cloud_templates_removed():
    assert mv_workflow.SEGMENT_TEMPLATE == "wf_video_h3_ref2va_quality_10s.json"
    assert (WF_DIR / mv_workflow.SEGMENT_TEMPLATE).is_file()
    assert not (WF_DIR / "wf_video_h3_ref2va_cloud_10s.json").exists()
    assert not (WF_DIR / "sing_h3_ref2va_quality_cloud_10s.json").exists()


def test_validate_segment_template_passes_when_node_and_model_present():
    client = FakeClient(_selflift_info(["none", "h3_upscaler_lms_v0.1.safetensors"]))
    assert mv_workflow.validate_segment_template(client) == mv_workflow.SEGMENT_TEMPLATE


def test_validate_segment_template_prompts_install_when_node_missing():
    client = FakeClient({})
    with pytest.raises(ComfyUIError) as exc:
        mv_workflow.validate_segment_template(client)
    assert exc.value.code == "selflift_node_missing"
    assert "SelfLiftH3Sampler" in exc.value.message
    assert "comfyui-SelfLift" in exc.value.message


def test_validate_segment_template_prompts_install_when_upscaler_model_missing():
    client = FakeClient(_selflift_info(["none"]))
    with pytest.raises(ComfyUIError) as exc:
        mv_workflow.validate_segment_template(client)
    assert exc.value.code == "h3_upscaler_missing"
    assert "h3_upscaler_lms_v0.1.safetensors" in exc.value.message


def test_validate_segment_template_caches_node_probe_per_base_url():
    client = FakeClient(
        _selflift_info(["none", "h3_upscaler_lms_v0.1.safetensors"]), base_url="http://cached"
    )
    assert mv_workflow.validate_segment_template(client) == mv_workflow.SEGMENT_TEMPLATE
    assert mv_workflow.validate_segment_template(client) == mv_workflow.SEGMENT_TEMPLATE
    assert client.calls == ["SelfLiftH3Sampler"]


def test_build_segment_workflow_injects_seed_into_selflift():
    wf, node_id, _prompt = mv_workflow.build_segment_workflow(
        prompt="数字人口播。<Picture 2> 是唯一人物参考。根据 <Audio 1> 精确同步嘴型。",
        seed=777,
        target_frames=243,
        keyframe_name="key.png",
        reference_names=[],
        audio_name="voice.wav",
        width=1024,
        height=1792,
    )
    selflift = next(n for n in wf.values() if n["class_type"] == "SelfLiftH3Sampler")
    assert selflift["inputs"]["seed"] == 777
    assert wf["6"]["inputs"]["length"] == 243
    assert node_id == find_output_nodes(wf)["clip"]


def test_fit_segment_size_lowers_canvas_on_tight_vram_only():
    class StatsClient(FakeClient):
        def __init__(self, total: int, base_url: str):
            super().__init__({}, base_url=base_url)
            self.total = total

        def _request(self, method: str, path: str):
            if path == "/system_stats":
                self.calls.append(path)
                return {"devices": [{"vram_total": self.total}]}
            return {}

    tight = StatsClient(23707451392, base_url="http://vram-tight")
    # 0.6 倍后等比放大回 H3 产品分辨率上限内（与 768p LoRA 训练画幅一致：短边 736）
    assert mv_workflow.fit_segment_size(tight, 1088, 1920) == (736, 1344)
    assert mv_workflow.fit_segment_size(tight, 1920, 1088) == (1344, 736)
    assert mv_workflow.fit_segment_size(tight, 1344, 1344) == (768, 768)

    roomy = StatsClient(48 * 1024**3, base_url="http://vram-roomy")
    assert mv_workflow.fit_segment_size(roomy, 1088, 1920) == (1088, 1920)
