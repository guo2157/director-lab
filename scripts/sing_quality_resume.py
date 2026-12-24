#!/usr/bin/env python3
"""重提唱歌 quality 真实样片（20 步非 Turbo，标准采样云端模板的等价工作流）。

用法（在仓库根目录，工作空间重新打开后）：
    cd backend && .venv/bin/python ../scripts/sing_quality_resume.py \
        --image /home/ubuntu/.hermes/cache/scratch/sing_ab/ref_suwan.png \
        --audio /home/ubuntu/.hermes/cache/scratch/sing_ab/song_pilot.wav \
        --out /home/ubuntu/.hermes/cache/scratch/sing_ab/clip_pilot_quality.mp4

步骤：校验实例可用（工作空间停止时 CloudStudio 返回 403）→ 上传参考图/音频 →
把工作流 LoadImage/LoadAudio 指向新上传文件名 → POST /prompt → 轮询并下载 mp4。
工作流固化在 docs/samples/sing-video/20261224/wf_pilot_quality.json（同 fast 的
输入/seed/提示词，仅 steps=20、无 Turbo LoRA、标准采样节点）。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "backend"))

from app.integrations.comfyui import ComfyUIClient  # noqa: E402

DEFAULT_BASE_URL = "https://19eadedf31ad4bc2b80aba2e0b31951f--8188.ap-shanghai2.cloudstudio.club/"
DEFAULT_WF = REPO / "docs" / "samples" / "sing-video" / "20261224" / "wf_pilot_quality.json"


def find_node(wf: dict, class_type: str) -> tuple[str, dict]:
    for node_id, node in wf.items():
        if isinstance(node, dict) and node.get("class_type") == class_type:
            return node_id, node
    raise KeyError(class_type)


def patch_media(wf: dict, image_name: str, audio_name: str) -> None:
    _, image_node = find_node(wf, "LoadImage")
    image_node["inputs"]["image"] = image_name
    _, audio_node = find_node(wf, "LoadAudio")
    audio_node["inputs"]["audio"] = audio_name


def dry_run(wf_path: Path) -> int:
    wf = json.loads(wf_path.read_text(encoding="utf-8"))
    img_id, img = find_node(wf, "LoadImage")
    aud_id, aud = find_node(wf, "LoadAudio")
    h3_id, h3 = find_node(wf, "MiniMaxH3ReferenceToVideo")
    sched = find_node(wf, "BasicScheduler")[1]["inputs"]
    noise = find_node(wf, "RandomNoise")[1]["inputs"]
    classes = {n.get("class_type") for n in wf.values() if isinstance(n, dict)}
    assert "LoraLoaderModelOnly" not in classes
    assert "SelfLiftH3Sampler" not in classes
    assert {"SamplerCustomAdvanced", "RandomNoise"} <= classes
    assert classes & {"BasicGuider", "CFGGuider"}
    assert sched["steps"] == 20
    print(
        json.dumps(
            {
                "wf": str(wf_path),
                "nodes": len(wf),
                "image": [img_id, img["inputs"]["image"]],
                "audio": [aud_id, aud["inputs"]["audio"]],
                "h3": [h3_id, {k: h3["inputs"].get(k) for k in ("width", "height", "length", "audio_vae")}],
                "steps": sched["steps"],
                "seed": noise["noise_seed"],
                "prompt_head": h3["inputs"]["prompt"].splitlines()[0],
            },
            ensure_ascii=False,
        )
    )
    return 0


def run(args: argparse.Namespace) -> int:
    wf_path = Path(args.wf)
    wf = json.loads(wf_path.read_text(encoding="utf-8"))
    client = ComfyUIClient(args.base_url, timeout=120)
    try:
        stats = client._request("GET", "/system_stats")  # noqa: SLF001
    except Exception as exc:  # noqa: BLE001
        print(f"[resume] 实例不可用：{exc}", file=sys.stderr)
        return 2
    if not stats:
        print("[resume] /system_stats 为空（工作空间可能已停止）", file=sys.stderr)
        return 2
    img_name = client.upload_image(args.image)
    audio_name = client.upload_audio(args.audio)
    patch_media(wf, img_name, audio_name)
    prompt_id = client.submit_prompt(wf, client_id="director-lab:sing-ab:quality-resume")
    print(f"[resume] submitted prompt_id={prompt_id} image={img_name} audio={audio_name}", flush=True)
    if args.wait <= 0:
        return 0
    deadline = time.time() + args.wait
    while time.time() < deadline:
        time.sleep(10)
        history = client.get_history(prompt_id)
        if history is None:
            continue
        done, error = client.is_job_done(history)
        if not done:
            continue
        if error:
            print(f"[resume] exec error: {error}", file=sys.stderr)
            return 1
        items = []
        for node_items in client.extract_outputs(history).values():
            items.extend(node_items)
        video = next(
            (i for i in items if str(i.get("filename", "")).lower().endswith((".mp4", ".webm", ".mov"))),
            None,
        )
        if video is None:
            print("[resume] 输出里没有视频文件", file=sys.stderr)
            return 1
        content = client.download_file(video["filename"], video.get("subfolder", ""), video.get("type", "output"))
        Path(args.out).write_bytes(content)
        print(f"[resume] done -> {args.out} ({len(content)} bytes)", flush=True)
        return 0
    print("[resume] 等待超时（远程任务可能仍在跑，可用 prompt_id 复查 history）", file=sys.stderr)
    return 3


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--wf", default=str(DEFAULT_WF))
    parser.add_argument("--image", default="/home/ubuntu/.hermes/cache/scratch/sing_ab/ref_suwan.png")
    parser.add_argument("--audio", default="/home/ubuntu/.hermes/cache/scratch/sing_ab/song_pilot.wav")
    parser.add_argument("--out", default="/home/ubuntu/.hermes/cache/scratch/sing_ab/clip_pilot_quality.mp4")
    parser.add_argument("--wait", type=int, default=0, help="秒；0 只提交不等待")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.dry_run:
        return dry_run(Path(args.wf))
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
