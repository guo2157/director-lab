"""云端兼容 H3 模板（标准节点替代 SelfLiftH3Sampler）与模板能力自动选择。"""
from __future__ import annotations

import json
from pathlib import Path

from app.mv import workflow as mv_workflow
from app.services.workflow_inject import find_output_nodes, parse_workflow

WF_DIR = Path(__file__).resolve().parents[1] / "data" / "workflows"


class FakeClient:
    def __init__(self, available: set[str], base_url: str = "http://fake"):
        self.base_url = base_url
        self.available = available
        self.calls: list[str] = []

    def _request(self, method: str, path: str):
        node = path.rsplit("/", 1)[-1]
        self.calls.append(node)
        return {node: {}} if node in self.available else {}


def test_cloud_template_is_standard_nodes_and_valid_markers():
    wf = json.loads((WF_DIR / mv_workflow.CLOUD_SEGMENT_TEMPLATE).read_text())
    classes = {node["class_type"] for node in wf.values()}
    assert "SelfLiftH3Sampler" not in classes
    assert {"SamplerCustomAdvanced", "CFGGuider", "RandomNoise"} <= classes
    assert wf["45"]["inputs"]["latent_image"] == ["6", 1]
    assert wf["12"]["inputs"]["av_latent"] == ["45", 0]
    assert wf["43"]["_meta"]["title"].startswith("$seed")

    parsed = parse_workflow(wf)
    assert parsed.errors == []
    assert {"prompt", "length", "width", "height", "seed"} <= set(parsed.params)
    assert "clip" in parsed.outputs


def test_build_segment_workflow_injects_seed_into_random_noise():
    wf, node_id, _prompt = mv_workflow.build_segment_workflow(
        prompt="数字人口播。<Picture 1> 是唯一人物参考。根据 <Audio 1> 精确同步嘴型。",
        seed=777,
        target_frames=243,
        keyframe_name="key.png",
        reference_names=[],
        audio_name="voice.wav",
        width=1024,
        height=1792,
        template=mv_workflow.CLOUD_SEGMENT_TEMPLATE,
    )
    noise_nodes = [n for n in wf.values() if n["class_type"] == "RandomNoise"]
    assert noise_nodes and noise_nodes[0]["inputs"]["noise_seed"] == 777
    assert wf["6"]["inputs"]["length"] == 243
    assert node_id == find_output_nodes(wf)["clip"]


def test_resolve_segment_template_switches_only_when_selflift_missing():
    with_selflift = FakeClient({"SelfLiftH3Sampler", "SamplerCustomAdvanced", "CFGGuider", "RandomNoise"},
                                base_url="http://a")
    assert mv_workflow.resolve_segment_template(with_selflift, None) == mv_workflow.SEGMENT_TEMPLATE

    cloud = FakeClient({"SamplerCustomAdvanced", "CFGGuider", "RandomNoise"}, base_url="http://b")
    assert mv_workflow.resolve_segment_template(cloud, None) == mv_workflow.CLOUD_SEGMENT_TEMPLATE

    # 两者都不具备时保持默认模板（由提交阶段报错，不静默换坏模板）
    bare = FakeClient(set(), base_url="http://c")
    assert mv_workflow.resolve_segment_template(bare, None) == mv_workflow.SEGMENT_TEMPLATE

    # 唱歌质量模板也有标准采样等价版：缺 SelfLift 时替换为云端质量模板；
    # 有 SelfLift 时保持显式模板；没有等价模板的显式模板始终不替换
    assert mv_workflow.resolve_segment_template(cloud, "sing_h3_ref2va_quality_10s.json") == (
        "sing_h3_ref2va_quality_cloud_10s.json"
    )
    assert mv_workflow.resolve_segment_template(with_selflift, "sing_h3_ref2va_quality_10s.json") == (
        "sing_h3_ref2va_quality_10s.json"
    )
    assert mv_workflow.resolve_segment_template(cloud, "wf_video_h3_ref2va_quality_5s.json") == (
        "wf_video_h3_ref2va_quality_5s.json"
    )


def test_node_support_probe_is_cached_per_base_url():
    mv_workflow._NODE_SUPPORT_CACHE.clear()
    client = FakeClient({"SamplerCustomAdvanced"}, base_url="http://cached")
    assert mv_workflow._client_supports_node(client, "SamplerCustomAdvanced") is True
    assert mv_workflow._client_supports_node(client, "SamplerCustomAdvanced") is True
    assert client.calls == ["SamplerCustomAdvanced"]

    missing = FakeClient(set(), base_url="http://cached2")
    assert mv_workflow._client_supports_node(missing, "SelfLiftH3Sampler") is False
    mv_workflow._NODE_SUPPORT_CACHE.clear()
