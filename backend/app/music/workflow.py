"""MiniMax Music 3 API-format 工作流构建。

与仓库现有工作流契约保持一致：直接提交 ComfyUI `/prompt` 所需的 API 格式
（节点 id -> {class_type, inputs}），不使用官方模板的 UI 格式 / subgraph。
节点与参数取自 ComfyUI 内置节点源码（nodes_minimax_music.py / nodes_audio.py）。
"""
from __future__ import annotations

from app.core.config import Settings


def build_workflow(
    settings: Settings,
    *,
    caption: str,
    lyrics: str,
    duration_seconds: float,
    seed: int,
    tiled_decode: bool,
    filename_prefix: str,
) -> dict:
    decode_node = "8"
    decode_class = "VAEDecodeAudioTiled" if tiled_decode else "VAEDecodeAudio"
    decode_inputs: dict = {"samples": ["7", 0], "vae": ["3", 0]}
    if tiled_decode:
        decode_inputs.update({"tile_size": 1536, "overlap": 64})

    return {
        "1": {
            "class_type": "UNETLoader",
            "inputs": {
                "unet_name": settings.music_unet_name,
                "weight_dtype": "default",
            },
        },
        "2": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": settings.music_text_encoder_name,
                "type": "minimax",
                "device": "default",
            },
        },
        "3": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": settings.music_vae_name},
        },
        "4": {
            "class_type": "MiniMaxMusic3TextEncode",
            "inputs": {
                "clip": ["2", 0],
                "caption": caption,
                "lyrics": lyrics,
                "seed": int(seed),
                "max_duration": float(duration_seconds),
                "cfg_scale": 1.7,
                "top_k": 50,
            },
        },
        "5": {
            "class_type": "ConditioningZeroOut",
            "inputs": {"conditioning": ["4", 0]},
        },
        "6": {
            "class_type": "EmptyMiniMaxMusic3LatentAudio",
            "inputs": {"seconds": ["4", 1], "batch_size": 1},
        },
        "7": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["1", 0],
                "positive": ["4", 0],
                "negative": ["5", 0],
                "latent_image": ["6", 0],
                "seed": int(seed),
                "steps": 30,
                "cfg": 1.7,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 1.0,
            },
        },
        decode_node: {
            "class_type": decode_class,
            "inputs": decode_inputs,
        },
        "9": {
            # SaveAudioMP3 的输入结构稳定（audio/filename_prefix/quality），
            # 仓库内 TTS 工作流已在用；SaveAudioAdvanced 的 format 是
            # COMFY_DYNAMICCOMBO_V3，API 格式下传 dict 会被校验丢弃。
            "class_type": "SaveAudioMP3",
            "inputs": {
                "audio": [decode_node, 0],
                "filename_prefix": filename_prefix,
                "quality": "320k",
            },
        },
    }


def output_node_id() -> str:
    """音频产物所在节点（executor 提取输出时使用）。"""
    return "9"
