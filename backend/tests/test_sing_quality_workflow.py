"""唱歌专用 H3 Ref2VA 质量工作流（非 Turbo / 20 步）结构回归。

现状：默认模板 wf_video_h3_ref2va_quality_10s.json 挂 8 步 Turbo LoRA，
两者必须并存（默认模板不得被覆盖），差异只在 LoRA / 采样步数 / 二次采样切换步。
另外校验：新模板仍是 H3 Ref2VA + 原生音频参考，图片槽位声明顺序与默认模板一致
（保证提示词 <Picture N> / <Audio 1> 编号不变），且不引入任何其它视频模型。

命名约定：模板文件名不带 `wf_` 前缀 —— MV 模板本来就直接从 workflow_dir 读取、
不注册进 workflow 表（workflow.py 模块说明），这样也不会被 seeding 的 `wf_*.json`
通配读入库、干扰随手生视频（_pick_quick_workflow）的工作流挑选。
"""
import json
import re
from pathlib import Path

from app.mv.workflow import SEGMENT_TEMPLATE
from app.services.workflow_inject import (
    compact_reference_slots,
    find_output_nodes,
    inject_params,
    parse_workflow,
    prune_unbound_media_inputs,
    remap_picture_refs,
)

WF_DIR = Path(__file__).resolve().parents[1] / "data" / "workflows"
SING_QUALITY_TEMPLATE = "sing_h3_ref2va_quality_10s.json"


def _load(name: str) -> dict:
    return json.loads((WF_DIR / name).read_text(encoding="utf-8"))


def _find(wf: dict, class_type: str) -> dict:
    nodes = [node for node in wf.values() if isinstance(node, dict) and node.get("class_type") == class_type]
    assert len(nodes) == 1, class_type
    return nodes[0]


QUALITY_CLOUD_TEMPLATE = "sing_h3_ref2va_quality_cloud_10s.json"


def test_sing_quality_cloud_template_is_standard_node_equivalent():
    wf = _load(QUALITY_CLOUD_TEMPLATE)
    classes = [node.get("class_type") for node in wf.values() if isinstance(node, dict)]
    assert "SelfLiftH3Sampler" not in classes
    assert classes.count("SamplerCustomAdvanced") == 1
    noise = _find(wf, "RandomNoise")
    assert noise["inputs"]["noise_seed"] == 42 and "$seed" in noise["_meta"]["title"]
    guider = _find(wf, "CFGGuider")
    assert guider["inputs"]["cfg"] == 1.0 and guider["inputs"]["positive"] == ["6", 0]
    sep = _find(wf, "LTXVSeparateAVLatent")
    sampler_id = next(k for k, v in wf.items() if isinstance(v, dict) and v.get("class_type") == "SamplerCustomAdvanced")
    assert sep["inputs"]["av_latent"] == [sampler_id, 0]
    # 质量模式定义保持一致：非 Turbo、20 步、LoRA 已移除且 LoRA 引用清空
    assert "LoraLoaderModelOnly" not in classes
    assert _find(wf, "BasicScheduler")["inputs"]["steps"] == 20
    assert _find(wf, "MiniMaxH3SigmaShift")["inputs"]["model"] == ["1", 0]
    # 音频参考与槽位不能因采样节点替换而丢失
    h3 = _find(wf, "MiniMaxH3ReferenceToVideo")
    assert h3["inputs"]["audio_vae"] == ["4", 0]
    assert h3["inputs"]["ref_audios.ref_audio_0"] == ["40", 0]
    parsed = parse_workflow(wf)
    assert parsed.errors == []
    # 节点 11 换成 43/44/45 后声明顺序有变，但可注入参数集合必须与默认模板一致
    assert set(parsed.params) == set(parse_workflow(_load(SEGMENT_TEMPLATE)).params)


def test_cloud_template_fallback_maps_quality_and_default(monkeypatch):
    from app.mv import workflow as mv_workflow

    class _Client:
        def __init__(self, base_url, supported):
            self.base_url = base_url
            self._supported = supported

        def _request(self, method, path):
            name = path.rsplit("/", 1)[-1]
            return {name: {}} if name in self._supported else {}

    standard = {"SamplerCustomAdvanced", "CFGGuider", "RandomNoise"}
    mv_workflow._NODE_SUPPORT_CACHE.clear()
    with_lift = _Client("http://lift-only:8188", standard | {"SelfLiftH3Sampler"})
    cloud_only = _Client("http://cloud-only:8188", standard)

    quality = "sing_h3_ref2va_quality_10s.json"
    # 实例有 SelfLift：显式质量模板与默认模板都保持原样
    assert mv_workflow.resolve_segment_template(with_lift, quality) == quality
    assert mv_workflow.resolve_segment_template(with_lift, None) == mv_workflow.SEGMENT_TEMPLATE
    # 实例缺 SelfLift：默认模板与唱歌质量模板各自映射到标准采样等价模板
    assert mv_workflow.resolve_segment_template(cloud_only, None) == mv_workflow.CLOUD_SEGMENT_TEMPLATE
    assert mv_workflow.resolve_segment_template(cloud_only, quality) == QUALITY_CLOUD_TEMPLATE
    # 没有等价模板的显式模板不替换
    assert mv_workflow.resolve_segment_template(cloud_only, "sing_h3_ref2va_quality_cloud_10s.json") == QUALITY_CLOUD_TEMPLATE
    assert mv_workflow.resolve_segment_template(cloud_only, "wf_video_h3_ref2va_quality_5s.json") == "wf_video_h3_ref2va_quality_5s.json"
    assert mv_workflow.cloud_template_for(quality) == QUALITY_CLOUD_TEMPLATE
    assert mv_workflow.cloud_template_for("unknown.json") is None
    mv_workflow._NODE_SUPPORT_CACHE.clear()


def test_sing_quality_template_is_not_seeded_as_public_workflow():
    # seeding 只 glob wf_*.json；模板不带 wf_ 前缀 → 不写入 workflow 表、不参与随手生成挑选
    assert not SING_QUALITY_TEMPLATE.startswith("wf_")
    assert (WF_DIR / SING_QUALITY_TEMPLATE).is_file()


def test_ref_image_static_picture_number_is_two():
    # 模板声明顺序里首帧槽位是 1 号，ref_image 是 2 号；执行器据此对齐提示词编号
    from app.mv.workflow import picture_number

    assert picture_number("ref_image") == 2
    assert picture_number("ref_identity") == 3


def test_default_template_stays_turbo_8step():
    wf = _load(SEGMENT_TEMPLATE)
    lora = _find(wf, "LoraLoaderModelOnly")
    assert "turbo" in lora["inputs"]["lora_name"]
    assert lora["inputs"]["model"] == ["1", 0]
    assert _find(wf, "BasicScheduler")["inputs"]["steps"] == 8


def test_sing_quality_template_is_non_turbo_20_steps():
    wf = _load(SING_QUALITY_TEMPLATE)
    assert not [n for n in wf.values() if isinstance(n, dict) and n.get("class_type") == "LoraLoaderModelOnly"]
    shift = _find(wf, "MiniMaxH3SigmaShift")
    # LoRA 节点移除后模型链必须直连 UNETLoader（不能留悬空引用）
    assert shift["inputs"]["model"] == ["1", 0]
    assert wf["1"]["class_type"] == "UNETLoader"
    assert _find(wf, "BasicScheduler")["inputs"]["steps"] == 20
    self_lift = _find(wf, "SelfLiftH3Sampler")
    # 8 步模板的二次采样切换步为 6（0.75），20 步同比例缩放到 15
    assert self_lift["inputs"]["transition_step"] == 15
    assert self_lift["inputs"]["model"] == ["5", 0]
    # 不得残留指向被删 LoRA 节点的连线
    for node in wf.values():
        if isinstance(node, dict):
            for key, value in (node.get("inputs") or {}).items():
                assert value != ["35", 0], f"悬空 LoRA 连线: {key}"


def test_sing_quality_template_keeps_h3_ref2va_and_native_audio():
    wf = _load(SING_QUALITY_TEMPLATE)
    h3 = _find(wf, "MiniMaxH3ReferenceToVideo")
    assert h3["inputs"]["audio_vae"] == ["4", 0]
    assert wf["4"]["inputs"]["vae_name"].endswith("audio_vae_fp32.safetensors")
    assert h3["inputs"]["ref_audios.ref_audio_0"] == ["40", 0]
    assert wf["40"]["class_type"] == "LoadAudio"
    assert "$ref_audio_0" in wf["40"]["_meta"]["title"]
    # 9 个图片槽位与默认模板保持相同节点接线
    for index in range(9):
        assert h3["inputs"][f"ref_images.ref_image_{index}"] == _load(SEGMENT_TEMPLATE)["6"]["inputs"][
            f"ref_images.ref_image_{index}"
        ]
    # 不引入其它视频模型族
    classes = {node.get("class_type") for node in wf.values() if isinstance(node, dict)}
    for forbidden in ("Wav2Lip", "SadTalker", "LivePortrait", "MuseTalk", "SyncLabs", "MiniMaxH3FirstLastFrameToVideo"):
        assert forbidden not in classes


def test_sing_quality_template_declares_same_params_and_outputs():
    clean = _load(SING_QUALITY_TEMPLATE)
    base = _load(SEGMENT_TEMPLATE)
    parsed_sing = parse_workflow(clean)
    parsed_base = parse_workflow(base)
    assert parsed_sing.errors == []
    assert list(parsed_sing.params) == list(parsed_base.params)
    assert find_output_nodes(clean).get("clip") == find_output_nodes(base).get("clip")
    assert clean["6"]["class_type"] == "MiniMaxH3ReferenceToVideo"
    # 10 秒档位 / 243 帧不变（画幅在运行时注入）
    assert clean["6"]["inputs"]["length"] == 243
    assert clean["6"]["inputs"]["width"] == 1920 and clean["6"]["inputs"]["height"] == 1088
    assert "ref_scene" not in json.dumps(clean, ensure_ascii=False)


def test_sing_quality_template_maps_audio_and_single_picture_prompt():
    """与 build_segment_workflow 相同的注入管线：音频落 ref_audio_0，提示词编号重排一致。"""
    wf = _load(SING_QUALITY_TEMPLATE)
    # 槽位编号按模板声明顺序（ref_prev_frame=1、ref_image=2…），压缩后重排为 <Picture 1>
    prompt = (
        "任务：唱歌视频。\n"
        "人物定义：<Picture 2> 是唯一人物与场景参考。\n"
        "音频参考：<Audio 1> 是本段唯一演唱依据。"
    )
    slot_values = {
        "ref_image": "keyframe.png",
        "ref_audio_0": "slice_001.wav",
    }
    wf, _pruned = prune_unbound_media_inputs(wf, slot_values)
    wf, mappings = compact_reference_slots(wf)
    final_prompt, dropped, _removed = remap_picture_refs(prompt, mappings)
    assert dropped == []
    injected, _snapshot = inject_params(
        wf,
        {
            "prompt": final_prompt,
            "length": 243,
            "width": 1920,
            "height": 1088,
            **slot_values,
        },
        seed=7,
    )
    h3 = _find(injected, "MiniMaxH3ReferenceToVideo")
    audio_slot = h3["inputs"]["ref_audios.ref_audio_0"]
    audio_node = injected[str(audio_slot[0])]
    assert audio_node["class_type"] == "LoadAudio"
    assert audio_node["inputs"]["audio"] == "slice_001.wav"
    assert h3["inputs"]["audio_vae"] == ["4", 0]
    # 仅剩注入的关键帧一张图，压缩为 <Picture 1>
    picture_slots = sorted(k for k in h3["inputs"] if k.startswith("ref_images."))
    assert picture_slots == ["ref_images.ref_image_0"]
    picture_node = injected[str(h3["inputs"]["ref_images.ref_image_0"][0])]
    assert picture_node["inputs"]["image"] == "keyframe.png"
    assert "<Picture 1>" in h3["inputs"]["prompt"]
    assert "<Picture 2>" not in h3["inputs"]["prompt"]
    assert re.search(r"ref_audio_0", " ".join(h3["inputs"].keys()))
    assert find_output_nodes(injected).get("clip")
