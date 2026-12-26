"""MV 媒体处理：上传校验、H3 帧数计算、FFmpeg 切片、参考图校验、临时文件清理。

依据 docs/music/MV模块开发确认文档.md §3.2 / §3.3：
- 切片使用 FFmpeg 命令行，统一重采样 48kHz / 双声道 PCM WAV（不输出 AAC）；
- 切片目标时长与 H3 档位绑定：15s 档 = 362 帧（15.083 秒），切片 15.0 秒；
- 末尾不足 124 帧的残段用静音补齐到合法帧数，最终拼接时再裁回原始时长；
- 音频 / 参考图上传只写临时目录，校验通过后由 service 移入任务目录；
- 临时上传目录中超过 24 小时未提交的文件由 cleanup_orphan_uploads 清理。

事务纪律：本文件不访问数据库；FFprobe / FFmpeg 调用由路由在短事务之外执行。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from app.core.config import get_settings
from app.services.errors import biz_error

logger = logging.getLogger(__name__)

# H3 合法帧数：fps=24、length 124–362、步长 17（124 + 17n）
FPS = 24
MIN_SEGMENT_FRAMES = 124
MAX_SEGMENT_FRAMES = 362

# V1 固定 10 秒档位；改档位时只改这两个常量（切片时长必须同步）
# 15 秒档（362 帧）在 32GB 卡上会让 H3 采样器 OOM（SamplerCustomAdvanced 申请
# 8.34GiB 失败），模板本身也是按 10 秒 243 帧设计的。
SEGMENT_SECONDS = 10.0
SEGMENT_FRAMES = 243

AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".flac"}
REFERENCE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
REFERENCE_FORMATS = {"JPEG", "PNG", "WEBP"}
REFERENCE_MAX_BYTES = 10 * 1024**2
REFERENCE_MIN_SHORT_SIDE = 256
REFERENCE_RATIO_MIN = 0.4
REFERENCE_RATIO_MAX = 2.5

ORPHAN_MAX_AGE_SECONDS = 24 * 3600


@dataclass(frozen=True)
class AudioInfo:
    duration_ms: int
    codec: str
    format_name: str


def _uploads_root() -> Path:
    return Path(get_settings().media_dir) / "mv" / "_uploads"


def uploads_dir() -> Path:
    root = _uploads_root()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def probe_audio(path: Path) -> AudioInfo:
    """用 ffprobe 校验容器 / 编码 / 时长；非音频或不可解析时返回 422 mv_audio_invalid。"""
    try:
        proc = subprocess.run(
            [
                "ffprobe", "-v", "error", "-print_format", "json",
                "-show_format", "-show_streams", str(path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception as exc:
        raise biz_error(code="mv_audio_invalid", http=422, message="音频探测失败，请确认文件可正常播放") from exc
    if proc.returncode != 0:
        raise biz_error(code="mv_audio_invalid", http=422, message="音频文件无法解析，请换一个文件后重试")
    try:
        payload = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        raise biz_error(code="mv_audio_invalid", http=422, message="音频文件无法解析，请换一个文件后重试") from exc

    audio_stream = next(
        (item for item in (payload.get("streams") or []) if item.get("codec_type") == "audio"),
        None,
    )
    if audio_stream is None:
        raise biz_error(code="mv_audio_invalid", http=422, message="文件不包含音轨，无法作为 MV 音轨")
    try:
        duration = float((payload.get("format") or {}).get("duration") or audio_stream.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        raise biz_error(code="mv_audio_invalid", http=422, message="无法读取音频时长，请换一个文件后重试")
    return AudioInfo(
        duration_ms=round(duration * 1000),
        codec=str(audio_stream.get("codec_name") or ""),
        format_name=str((payload.get("format") or {}).get("format_name") or ""),
    )


def legal_frames(duration_ms: int) -> int:
    """把切片时长换算成 H3 合法帧数（124–362、步长 17），向上取整。"""
    need = max(1, math.ceil(duration_ms * FPS / 1000 - 1e-6))
    if need <= MIN_SEGMENT_FRAMES:
        return MIN_SEGMENT_FRAMES
    step = math.ceil((need - MIN_SEGMENT_FRAMES) / 17)
    return min(MIN_SEGMENT_FRAMES + 17 * step, MAX_SEGMENT_FRAMES)


def build_segment_plan(
    *,
    total_duration_ms: int,
    segment_seconds: float = SEGMENT_SECONDS,
    max_segments: int | None = None,
    max_audio_seconds: float | None = None,
) -> list[dict]:
    """按切片目标时长切分音频，返回每段 start_ms / end_ms / target_frames / pad_ms。

    N = ceil(音频总时长 / 切片目标时长)；超过上限返回 422 mv_audio_too_long。
    pad_ms 是切片 WAV 的目标时长（不超过切片目标时长），用于尾部静音补齐。
    """
    settings = get_settings()
    limit_segments = int(max_segments if max_segments is not None else settings.mv_max_segments)
    limit_seconds = float(
        max_audio_seconds if max_audio_seconds is not None else settings.mv_audio_max_seconds
    )
    limit_seconds = min(limit_seconds, limit_segments * float(segment_seconds))
    if total_duration_ms <= 0:
        raise biz_error(code="mv_audio_invalid", http=422, message="音频时长为空，无法生成 MV")
    total_seconds = total_duration_ms / 1000.0
    if total_seconds > limit_seconds + 1e-6:
        raise biz_error(
            code="mv_audio_too_long",
            http=422,
            message=(
                f"音频时长 {total_seconds:.1f} 秒超过上限 "
                f"{limit_seconds:.0f} 秒（最多 {limit_segments} 段），请裁短后重试"
            ),
            max_segments=limit_segments,
            max_audio_seconds=round(limit_seconds, 3),
        )

    slice_ms = round(float(segment_seconds) * 1000)
    count = max(1, math.ceil(total_duration_ms / slice_ms))
    if count > limit_segments:
        raise biz_error(
            code="mv_audio_too_long",
            http=422,
            message=f"音频过长，最多生成 {limit_segments} 段，请裁短后重试",
            max_segments=limit_segments,
        )

    plan: list[dict] = []
    for index in range(count):
        start_ms = index * slice_ms
        end_ms = min(start_ms + slice_ms, total_duration_ms)
        if end_ms <= start_ms:
            break
        target_frames = legal_frames(end_ms - start_ms)
        # 切片 WAV 目标时长：与视频帧数对齐，但不突破单段切片时长（15 秒）
        pad_ms = min(int(round(target_frames * 1000 / FPS)), slice_ms)
        plan.append(
            {
                "seq": len(plan) + 1,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "target_frames": target_frames,
                "pad_ms": max(pad_ms, end_ms - start_ms),
            }
        )
    return plan


def slice_audio(source: Path, out_dir: Path, plan: list[dict]) -> list[Path]:
    """把音频切成每段 PCM WAV（48kHz 双声道），返回切片路径列表。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    results: list[Path] = []
    for item in plan:
        seq = int(item.get("seq") or 0)
        start_ms = int(item.get("start_ms") or 0)
        pad_ms = int(item.get("pad_ms") or item.get("end_ms", 0) - start_ms)
        out = out_dir / f"slice_{seq:03d}.wav"
        command = [
            "ffmpeg", "-y", "-v", "error", "-nostdin",
            "-ss", f"{start_ms / 1000:.3f}",
            "-i", str(source),
            "-t", f"{pad_ms / 1000:.3f}",
            "-af", "apad",
            "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le",
            str(out),
        ]
        try:
            proc = subprocess.run(command, capture_output=True, text=True, timeout=180)
        except Exception as exc:
            raise biz_error(code="mv_processing_failed", http=500, message="音频切片失败，请稍后重试") from exc
        if proc.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
            logger.warning("MV 音频切片失败 seq=%s: %s", seq, (proc.stderr or "").strip()[:500])
            raise biz_error(code="mv_processing_failed", http=500, message="音频切片失败，请稍后重试")
        results.append(out)
    return results


def _run_ffmpeg(command: list[str], *, timeout: float, action: str) -> None:
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except Exception as exc:
        raise RuntimeError(f"{action}执行失败：{exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip()[:500]
        raise RuntimeError(f"{action}失败：{detail}")


def normalize_segment_video(
    source: Path,
    out: Path,
    *,
    duration_seconds: float,
    width: int,
    height: int,
    timeout: float = 1800.0,
) -> None:
    """剥离段内音轨，并把分段裁剪到音频切片时长、统一到同一画幅 / 帧率 / 像素格式。

    统一参数是 concat demuxer `-c copy` 的前提：分辨率、帧率、pix_fmt 必须一致。
    分段生成帧数由 `legal_frames` 向上取整，因此视频时长不会短于音频切片，
    这里只需 `-t` 裁剪；尾部残段的补齐部分在此裁回真实音频时长。
    """
    out.parent.mkdir(parents=True, exist_ok=True)
    duration = max(0.001, float(duration_seconds))
    command = [
        "ffmpeg", "-y", "-v", "error", "-nostdin",
        "-i", str(source),
        "-t", f"{duration:.3f}",
        "-map", "0:v:0", "-an",
        "-vf", (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={FPS}"
        ),
        "-c:v", "libx264", "-preset", "fast", "-crf", "16", "-pix_fmt", "yuv420p",
        str(out),
    ]
    _run_ffmpeg(command, timeout=timeout, action="分段视频标准化")
    if not out.is_file() or out.stat().st_size == 0:
        raise RuntimeError("分段视频标准化产物为空")


def concat_videos(parts: list[Path], out: Path, *, timeout: float = 1800.0) -> None:
    """按顺序拼接已标准化的分段视频（concat demuxer + 流复制，不重复编码）。"""
    if not parts:
        raise RuntimeError("没有可拼接的分段视频")
    out.parent.mkdir(parents=True, exist_ok=True)
    list_file = out.parent / f"{out.stem}_list.txt"
    # 必须写绝对路径：concat demuxer 会把列表里的相对路径按「列表文件所在目录」解析，
    # 分段本身就在该目录下，相对路径会被再拼一次（如 concat/data/media/...）导致找不到文件。
    list_file.write_text(
        "\n".join(f"file '{Path(item).resolve().as_posix()}'" for item in parts) + "\n",
        encoding="utf-8",
    )
    command = [
        "ffmpeg", "-y", "-v", "error", "-nostdin",
        "-f", "concat", "-safe", "0", "-i", str(list_file),
        "-c", "copy",
        str(out),
    ]
    try:
        _run_ffmpeg(command, timeout=timeout, action="分段视频拼接")
    finally:
        list_file.unlink(missing_ok=True)
    if not out.is_file() or out.stat().st_size == 0:
        raise RuntimeError("分段视频拼接产物为空")


def mux_audio(
    video: Path,
    audio: Path,
    out: Path,
    *,
    duration_seconds: float,
    timeout: float = 1800.0,
) -> None:
    """把用户完整音轨 mux 到成片：只取视频流 + 用户音轨，`-t` 锁定音频总时长。

    最终成片走主业务高质量导出参数（libx264 slow / crf16、AAC 192k、+faststart），
    但不复用 export_executor 的导出 job（MV 没有 Composition / project_id）。
    """
    out.parent.mkdir(parents=True, exist_ok=True)
    duration = max(0.001, float(duration_seconds))
    command = [
        "ffmpeg", "-y", "-v", "error", "-nostdin",
        "-i", str(video),
        "-i", str(audio),
        "-map", "0:v:0", "-map", "1:a:0",
        "-t", f"{duration:.3f}",
        "-c:v", "libx264", "-preset", "slow", "-crf", "16", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        str(out),
    ]
    _run_ffmpeg(command, timeout=timeout, action="成片混音")
    if not out.is_file() or out.stat().st_size == 0:
        raise RuntimeError("成片混音产物为空")


def replace_video_audio(
    video: Path,
    audio: Path,
    out: Path,
    *,
    duration_seconds: float | None = None,
    timeout: float = 600.0,
) -> None:
    """保留视频流不变，把音轨替换为指定音频（唱歌分段使用原曲切片，去掉 H3 生成音轨）。"""
    out.parent.mkdir(parents=True, exist_ok=True)
    command = [
        "ffmpeg", "-y", "-v", "error", "-nostdin",
        "-i", str(video),
        "-i", str(audio),
        "-map", "0:v:0", "-map", "1:a:0",
    ]
    if duration_seconds is not None:
        command += ["-t", f"{max(0.001, float(duration_seconds)):.3f}"]
    command += [
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        str(out),
    ]
    _run_ffmpeg(command, timeout=timeout, action="分段视频替换原曲音轨")
    if not out.is_file() or out.stat().st_size == 0:
        raise RuntimeError("分段视频替换原曲音轨产物为空")


def probe_duration_ms(path: Path) -> int:
    """读取媒体文件时长（毫秒），用于校验成片与音频时长误差。"""
    try:
        proc = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except Exception as exc:
        raise RuntimeError(f"成片时长探测失败：{exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"成片时长探测失败：{(proc.stderr or '').strip()[:300]}")
    try:
        return int(round(float((proc.stdout or "").strip()) * 1000))
    except ValueError as exc:
        raise RuntimeError("成片时长无法解析") from exc


def save_audio_upload(upload, *, max_bytes: int | None = None) -> tuple[Path, str, int]:
    """把上传音频写入临时目录，返回 (临时路径, sha256, 字节数)。"""
    settings = get_settings()
    limit = int(max_bytes if max_bytes is not None else settings.mv_audio_max_bytes)
    filename = str(getattr(upload, "filename", "") or "")
    ext = Path(filename).suffix.lower()
    if ext not in AUDIO_EXTS:
        raise biz_error(
            code="mv_audio_invalid",
            http=422,
            message="音频格式不支持，仅接受 mp3 / wav / m4a / aac / flac",
        )
    dest = uploads_dir() / f"{uuid.uuid4().hex}{ext}"
    size = 0
    digest = hashlib.sha256()
    try:
        with dest.open("wb") as fh:
            while True:
                chunk = upload.file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > limit:
                    raise biz_error(
                        code="file_too_large",
                        http=413,
                        message=f"音频文件超过上限（{limit // (1024 * 1024)}MB）",
                    )
                digest.update(chunk)
                fh.write(chunk)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    if size <= 0:
        dest.unlink(missing_ok=True)
        raise biz_error(code="mv_audio_invalid", http=422, message="音频文件为空")
    return dest, digest.hexdigest(), size


def copy_music_audio(source: Path, *, max_bytes: int | None = None) -> tuple[Path, str, int]:
    """从音乐历史选歌：把音频复制到 MV 临时目录，之后不依赖音乐模块文件。"""
    settings = get_settings()
    limit = int(max_bytes if max_bytes is not None else settings.mv_audio_max_bytes)
    source = Path(source)
    if not source.is_file():
        raise biz_error(code="mv_audio_invalid", http=422, message="音乐文件的音频不存在，请重新生成或上传音频")
    size = source.stat().st_size
    if size > limit:
        raise biz_error(
            code="file_too_large",
            http=413,
            message=f"音频文件超过上限（{limit // (1024 * 1024)}MB）",
        )
    ext = source.suffix.lower()
    if ext not in AUDIO_EXTS:
        ext = ".mp3"
    dest = uploads_dir() / f"{uuid.uuid4().hex}{ext}"
    try:
        shutil.copy2(source, dest)
    except OSError as exc:
        raise biz_error(code="mv_processing_failed", http=500, message="复制音乐文件失败，请稍后重试") from exc
    return dest, _sha256(dest), size


def save_reference_upload(upload) -> tuple[Path, str]:
    """保存并校验一张形象参考图，返回 (临时路径, sha256)。"""
    filename = str(getattr(upload, "filename", "") or "")
    ext = Path(filename).suffix.lower()
    if ext not in REFERENCE_EXTS:
        raise biz_error(
            code="mv_reference_invalid",
            http=422,
            message="参考图格式不支持，仅接受 jpg / png / webp",
        )
    dest = uploads_dir() / f"{uuid.uuid4().hex}{ext}"
    size = 0
    digest = hashlib.sha256()
    try:
        with dest.open("wb") as fh:
            while True:
                chunk = upload.file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > REFERENCE_MAX_BYTES:
                    raise biz_error(
                        code="file_too_large",
                        http=413,
                        message="参考图超过单张上限（10MB）",
                    )
                digest.update(chunk)
                fh.write(chunk)
        if size <= 0:
            raise biz_error(code="mv_reference_invalid", http=422, message="参考图为空")
        _validate_reference_image(dest)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    return dest, digest.hexdigest()


def save_reference_file(source: Path) -> tuple[Path, str]:
    """把已有图片文件（如数字人档案素材）快照成参考图临时文件，返回 (临时路径, sha256)。"""
    path = Path(source)
    ext = path.suffix.lower()
    if ext not in REFERENCE_EXTS:
        raise biz_error(
            code="mv_reference_invalid", http=422, message="参考图格式不支持，仅接受 jpg / png / webp"
        )
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise biz_error(code="mv_reference_invalid", http=422, message="参考图文件缺失") from exc
    if not content:
        raise biz_error(code="mv_reference_invalid", http=422, message="参考图为空")
    if len(content) > REFERENCE_MAX_BYTES:
        raise biz_error(code="file_too_large", http=413, message="参考图超过单张上限（10MB）")
    dest = uploads_dir() / f"{uuid.uuid4().hex}{ext}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(content)
    try:
        _validate_reference_image(dest)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    return dest, hashlib.sha256(content).hexdigest()


def _validate_reference_image(path: Path) -> None:
    try:
        with Image.open(path) as image:
            fmt = (image.format or "").upper()
            width, height = image.size
            image.verify()
    except Exception as exc:
        raise biz_error(code="mv_reference_invalid", http=422, message="参考图无法解析，请换一张图片") from exc
    if fmt not in REFERENCE_FORMATS:
        raise biz_error(code="mv_reference_invalid", http=422, message="参考图格式不支持")
    if width <= 0 or height <= 0:
        raise biz_error(code="mv_reference_invalid", http=422, message="参考图尺寸非法")
    short_side = min(width, height)
    ratio = width / height
    if short_side < REFERENCE_MIN_SHORT_SIDE:
        raise biz_error(
            code="mv_reference_invalid",
            http=422,
            message=f"参考图短边需不小于 {REFERENCE_MIN_SHORT_SIDE}px",
        )
    if not (REFERENCE_RATIO_MIN <= ratio <= REFERENCE_RATIO_MAX):
        raise biz_error(code="mv_reference_invalid", http=422, message="参考图宽高比需在 0.4–2.5 之间")


def ensure_image_size(content: bytes, width: int, height: int) -> tuple[bytes, bool]:
    """把数字人母版归一化到目标画布，返回 (图片字节, 是否改动)。

    模型无视 width/height 参数时（历史双图融合固定出 1792×1024），按 cover 缩放 +
    居中裁切到目标画布，避免把错尺寸母版静默交给 H3 造成拉伸或构图被裁。
    无法解码的字节直接抛 ValueError，由调用方落成明确失败。
    """
    import io

    try:
        with Image.open(io.BytesIO(content)) as image:
            image.load()
            if image.size == (width, height):
                return content, False
            source = image.convert("RGB")
    except Exception as exc:
        raise ValueError(f"母版图无法解码: {exc}") from exc
    src_w, src_h = source.size
    scale = max(width / src_w, height / src_h)
    new_w = max(width, int(round(src_w * scale)))
    new_h = max(height, int(round(src_h * scale)))
    resized = source.resize((new_w, new_h), Image.LANCZOS)
    left = (new_w - width) // 2
    top = (new_h - height) // 2
    cropped = resized.crop((left, top, left + width, top + height))
    buf = io.BytesIO()
    cropped.save(buf, format="PNG")
    return buf.getvalue(), True


def cleanup_orphan_uploads(
    max_age_seconds: int = ORPHAN_MAX_AGE_SECONDS,
    protect: set[str] | None = None,
) -> int:
    """删除临时上传目录中超过 24 小时未被任务引用的文件 / 切片目录。

    protect 为仍需保留的文件名集合（例如未消费未过期的数字人音频草稿），命中则跳过。
    """
    root = _uploads_root()
    if not root.is_dir():
        return 0
    keep = protect or set()
    deadline = time.time() - max_age_seconds
    removed = 0
    for entry in root.iterdir():
        try:
            if entry.name in keep:
                continue
            if entry.stat().st_mtime >= deadline:
                continue
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
            removed += 1
        except OSError:
            continue
    return removed
