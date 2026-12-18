"""Mock 渲染服务：render_mock 开启时替代真实 ComfyUI 渲染，生成可辨识的占位产物。

设计约定（DECISIONS.md D-11）：
- 拦截点在 worker 执行器内部（上传/提交/轮询/下载整体跳过），任务照常走
  queued → running → succeeded 状态机，产物照常入库，SSE 与前端零改动。
- 占位产物按输出名区分类型：cover → PNG 图（Pillow 绘制任务标识），
  clip → MP4 测试视频（ffmpeg testsrc），voice/bgm/sfx → WAV 测试音频（ffmpeg 正弦波）。
- 产物内容必须可辨识（含 job id 与输出名），避免与真实产物混淆。
- ffmpeg 不可用时视频/音频生成直接报错，与真实模式行为一致，不静默伪造。
"""
import io
import subprocess

# 输出名 → mock 产物类型（与 executor 的 asset_type_map 对齐）
_MOCK_KIND = {
    "cover": "image",
    "clip": "video",
    "voice": "audio",
    "bgm": "audio",
    "sfx": "audio",
}


def _mock_image(job_id: str, out_name: str, width: int = 512, height: int = 288) -> bytes:
    """生成带任务标识的占位 PNG。

    尺寸按工作流真实画幅传入（见 `_frame_size_from_definition`），避免
    mock 产物尺寸与真实产物不一致导致下游按宽高比/分辨率做的校验失败。
    """
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (width, height), color=(36, 41, 51))
    draw = ImageDraw.Draw(img)
    # 边框与角标，肉眼可辨识为 mock 产物
    draw.rectangle([2, 2, width - 3, height - 3], outline=(255, 170, 0), width=4)
    draw.text((16, 16), "[MOCK]", fill=(255, 170, 0))
    draw.text((16, 48), f"job: {job_id[-8:]}", fill=(230, 230, 230))
    draw.text((16, 68), f"out: {out_name}", fill=(230, 230, 230))
    draw.text((16, 88), f"{width}x{height}", fill=(150, 150, 150))
    # 大号居中水印：即使缩略图也能看出是占位产物，不会被误当真实出图
    label = "MOCK / 占位图"
    try:
        bbox = draw.textbbox((0, 0), label)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    except Exception:
        tw, th = len(label) * 6, 11
    draw.text(((width - tw) / 2, (height - th) / 2), label, fill=(255, 170, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _run_ffmpeg(args: list[str], fmt: str, stdin: bytes | None = None) -> bytes:
    """执行 ffmpeg 生成到 stdout 管道，返回文件内容。"""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args, "-f", fmt, "pipe:1"]
    proc = subprocess.run(cmd, input=stdin, capture_output=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 生成 mock 产物失败: {proc.stderr.decode(errors='replace')[:300]}")
    return proc.stdout


def _mock_video(job_id: str, out_name: str) -> bytes:
    """生成 5 秒带标识的测试视频（MP4），分辨率 ≥256×256 以通过尾帧提取校验。

    标识帧由 Pillow 绘制后通过管道送入 ffmpeg，避免 drawtext 依赖 fontconfig：
    Windows/精简版 ffmpeg 常因缺少 fontconfig 配置直接失败。

    视频内嵌一条静音 AAC 音轨：真实 H3 VA 视频自带内嵌音轨（audio_source=h3_va），
    对白/旁白镜头依赖它满足 shot_ready 的音频必需性；mock 若不生成音轨，
    ffprobe 会把 audio_source 回写为 none，对白镜头永远停在 pending 被合成排除。
    """
    png = _mock_image(job_id, out_name, 512, 288)
    return _run_ffmpeg([
        "-f", "image2pipe", "-framerate", "24", "-vcodec", "png", "-i", "pipe:0",
        "-f", "lavfi", "-i", "anullsrc=channel_layout=mono:sample_rate=16000",
        "-vf", "loop=loop=119:size=1:start=0,format=yuv420p",
        "-r", "24", "-t", "5",
        "-c:v", "libx264",
        "-g", "12",
        "-c:a", "aac", "-shortest",
        "-movflags", "frag_keyframe+empty_moov",
    ], "mp4", stdin=png)


def _mock_audio(job_id: str, out_name: str) -> bytes:
    """生成 1 秒 440Hz 正弦波测试音频（WAV）。"""
    return _run_ffmpeg([
        "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
        "-ar", "16000", "-ac", "1",
        "-c:a", "pcm_s16le",
    ], "wav")


def _frame_size_from_definition(definition: dict | None) -> tuple[int, int] | None:
    """从工作流定义里读生图节点的 width/height（EmptyLatentImage 等）。

    mock 产物必须与真实产物同画幅，否则下游按宽高比/分辨率做的校验
    （例如视频阶段对关键帧的尺寸要求）会把占位图判成不合格。
    """
    if not isinstance(definition, dict):
        return None
    for node in definition.values():
        if not isinstance(node, dict):
            continue
        inputs = node.get("inputs") or {}
        w, h = inputs.get("width"), inputs.get("height")
        if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
            return w, h
    return None


def mock_outputs(
    output_map: dict[str, str],
    job_id: str,
    definition: dict | None = None,
) -> list[dict]:
    """按输出名映射生成 mock 产物列表，结构与 executor 的 downloaded 记录一致。

    返回：[{"out_name": ..., "item": {"filename": ..., "subfolder": "", "type": "output"}, "content": bytes}]
    """
    size = _frame_size_from_definition(definition) or (512, 288)
    records = []
    for out_name in output_map:
        kind = _MOCK_KIND.get(out_name, "image")
        if kind == "image":
            content, ext = _mock_image(job_id, out_name, size[0], size[1]), "png"
        elif kind == "video":
            content, ext = _mock_video(job_id, out_name), "mp4"
        else:
            content, ext = _mock_audio(job_id, out_name), "wav"
        records.append({
            "out_name": out_name,
            "item": {
                "filename": f"mock_{job_id[-8:]}_{out_name}.{ext}",
                "subfolder": "",
                "type": "output",
            },
            "content": content,
        })
    return records
