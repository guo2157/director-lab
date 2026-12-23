#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Director-Lab Qwen3-TTS VoiceDesign / VoiceClone 部署脚本（DarioFT 兼容版）。

重要：本脚本按 director-lab 当前内置 API Format 工作流编写，使用
DarioFT/ComfyUI-Qwen3-TTS 的节点类型，而不是 Wanaigc 节点包的另一套命名。

Director-Lab 实际需要的节点：
    Qwen3Loader
    Qwen3VoiceDesign
    Qwen3VoiceClone
    LoadAudio          (ComfyUI 音频输入节点)
    SaveAudioMP3       (ComfyUI 音频输出节点)

对应模型：
    design -> Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign
    clone  -> Qwen/Qwen3-TTS-12Hz-1.7B-Base

模型目录严格匹配 DarioFT 节点的 get_local_model_path():
    ComfyUI/models/Qwen3-TTS/Qwen3-TTS-12Hz-1.7B-VoiceDesign
    ComfyUI/models/Qwen3-TTS/Qwen3-TTS-12Hz-1.7B-Base

不会安装/升级 torch，不会删除现有节点目录或模型文件。模型完整存在时跳过；
部分下载时使用 huggingface_hub snapshot_download 续传/补齐。

用法：
    python cloudstudio_comfyui_qwen21_h3_setup.py
        # 不带子命令时，默认直接完整部署（自动补依赖、安装节点、下载缺失模型）
    python cloudstudio_comfyui_qwen21_h3_setup.py --comfy-dir /workspace/ComfyUI plan
    python cloudstudio_comfyui_qwen21_h3_setup.py --comfy-dir /workspace/ComfyUI install
    python cloudstudio_comfyui_qwen21_h3_setup.py --comfy-dir /workspace/ComfyUI install --install-deps
    python cloudstudio_comfyui_qwen21_h3_setup.py --comfy-dir /workspace/ComfyUI download --models design clone
    python cloudstudio_comfyui_qwen21_h3_setup.py --comfy-dir /workspace/ComfyUI verify
    python cloudstudio_comfyui_qwen21_h3_setup.py check-nodes --port 8188

若 ComfyUI 使用独立 Python 环境：
    python cloudstudio_comfyui_qwen21_h3_setup.py --comfy-dir /workspace/ComfyUI \
        --python /workspace/ComfyUI/.venv/bin/python install --install-deps

环境变量：
    COMFY_DIR             ComfyUI 根目录
    COMFY_PYTHON          ComfyUI 实际使用的 Python
    COMFY_TTS_NODE_DIR    自定义节点目录名，默认 ComfyUI-Qwen3-TTS
    HF_ENDPOINT           Hugging Face 下载端点，例如 https://hf-mirror.com
    HF_TOKEN              Hugging Face Read Token（可选）
    HF_MAX_WORKERS        下载并发数，默认 3
"""

from __future__ import annotations

import argparse
import importlib.util
import inspect
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Iterable

__version__ = "2026.12.23.5"

NODE_REPO = os.environ.get(
    "COMFY_TTS_NODE_REPO",
    "https://github.com/DarioFT/ComfyUI-Qwen3-TTS.git",
)
NODE_DIRNAME = os.environ.get("COMFY_TTS_NODE_DIR", "ComfyUI-Qwen3-TTS")
# 这三个 type 与 director-lab 的工作流 class_type 完全一致。
REQUIRED_CUSTOM_NODE_TYPES = (
    "Qwen3Loader",
    "Qwen3VoiceDesign",
    "Qwen3VoiceClone",
)
# director-lab 两份工作流还依赖这两个 ComfyUI 音频节点。
REQUIRED_WORKFLOW_NODE_TYPES = REQUIRED_CUSTOM_NODE_TYPES + (
    "LoadAudio",
    "SaveAudioMP3",
)

MODEL_REPOS = {
    "design": "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign",
    "clone": "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
}

# 模型仓库真实文件布局。大小阈值用于识别明显未完成的权重文件，
# 不用精确字节数，避免模型仓库更新小文件后造成误判。
MODEL_REQUIRED = (
    ("config.json", 1),
    ("model.safetensors", 3_500_000_000),
    ("tokenizer_config.json", 1),
    ("vocab.json", 1),
    ("speech_tokenizer/config.json", 1),
    ("speech_tokenizer/model.safetensors", 600_000_000),
)
SNAPSHOT_ALLOW_PATTERNS = [
    "config.json",
    "generation_config.json",
    "merges.txt",
    "model.safetensors",
    "preprocessor_config.json",
    "tokenizer_config.json",
    "vocab.json",
    "speech_tokenizer/**",
]


def log(message: str = "") -> None:
    print(message, flush=True)


def human(num: float) -> str:
    value = float(num)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024 or unit == "TiB":
            return f"{int(value)} B" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{num} B"


def run(cmd: list[str], *, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    log("$ " + " ".join(str(x) for x in cmd))
    return subprocess.run(
        [str(x) for x in cmd],
        cwd=str(cwd) if cwd else None,
        check=check,
        text=True,
    )


def detect_comfy_dir(explicit: str | None = None) -> Path:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    if os.environ.get("COMFY_DIR"):
        candidates.append(Path(os.environ["COMFY_DIR"]).expanduser())
    candidates.extend(
        [
            Path.cwd() / "ComfyUI",
            Path("/workspace/ComfyUI"),
            Path("/content/ComfyUI"),
            Path("/kaggle/working/ComfyUI"),
        ]
    )
    for candidate in candidates:
        candidate = candidate.resolve()
        if (candidate / "main.py").is_file():
            return candidate
    if explicit:
        raise FileNotFoundError(
            f"指定目录不是 ComfyUI 根目录（找不到 main.py）：{Path(explicit).expanduser()}"
        )
    raise FileNotFoundError(
        "没有找到 ComfyUI。请使用 --comfy-dir /path/to/ComfyUI，或设置 COMFY_DIR。"
    )


def resolve_python(explicit: str | None = None) -> str:
    candidate = explicit or os.environ.get("COMFY_PYTHON") or sys.executable
    resolved = shutil.which(candidate) if not Path(candidate).exists() else candidate
    if not resolved:
        raise FileNotFoundError(f"找不到 Python 解释器：{candidate}")
    return str(Path(resolved).expanduser().resolve())


def node_dir(comfy_dir: Path, node_dirname: str | None = None) -> Path:
    return comfy_dir / "custom_nodes" / (node_dirname or NODE_DIRNAME)


def validate_node_source(path: Path) -> tuple[bool, list[str]]:
    init_file = path / "__init__.py"
    if not init_file.is_file():
        return False, list(REQUIRED_CUSTOM_NODE_TYPES)
    try:
        source = init_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False, list(REQUIRED_CUSTOM_NODE_TYPES)

    missing: list[str] = []
    if "NODE_CLASS_MAPPINGS" not in source:
        missing.append("NODE_CLASS_MAPPINGS")
    for name in REQUIRED_CUSTOM_NODE_TYPES:
        # Require both imported class symbol and registered mapping key.
        if name not in source:
            missing.append(name)
    return not missing, missing


def clone_node_pack(
    comfy_dir: Path,
    *,
    update: bool = False,
    node_dirname: str | None = None,
) -> Path:
    target = node_dir(comfy_dir, node_dirname)
    target.parent.mkdir(parents=True, exist_ok=True)

    if target.exists() and (target / ".git").is_dir():
        valid, missing = validate_node_source(target)
        if not update and valid:
            log(f"[节点] 已存在且包含 Director-Lab 所需节点，跳过：{target}")
            return target
        if update:
            log("[节点] 更新 DarioFT Qwen3-TTS 节点仓库")
            run(["git", "-C", str(target), "pull", "--ff-only"], check=True)
        elif not valid:
            raise RuntimeError(
                f"节点目录已存在，但不是 Director-Lab 需要的 DarioFT 节点映射，缺少：{missing}。\n"
                "脚本不会删除或覆盖它。请先备份/改名该目录，或用 --node-dir 指定新目录。"
            )
    elif target.exists():
        valid, missing = validate_node_source(target)
        if valid and not update:
            log(f"[节点] 目录中已有 DarioFT 所需映射，跳过 Git 操作：{target}")
            return target
        raise RuntimeError(
            f"节点目标目录已存在但不是可更新的 Git 仓库：{target}。缺少映射：{missing}。\n"
            "为避免删除用户文件，脚本不会自动覆盖；请备份后移走该目录，或设置 --node-dir。"
        )
    else:
        if shutil.which("git") is None:
            raise RuntimeError("找不到 git，请先安装 git。")
        urls = [
            NODE_REPO,
            "https://ghfast.top/" + NODE_REPO,
            "https://gh-proxy.com/" + NODE_REPO,
        ]
        last_error: Exception | None = None
        for url in urls:
            try:
                log(f"[节点] 克隆 {url}")
                run(["git", "clone", "--depth", "1", url, str(target)])
                last_error = None
                break
            except Exception as exc:
                last_error = exc
                shutil.rmtree(target, ignore_errors=True)
                log(f"[节点] 克隆失败：{exc}")
        if last_error:
            raise RuntimeError(f"DarioFT Qwen3-TTS 节点仓库克隆失败：{last_error}")

    valid, missing = validate_node_source(target)
    if not valid:
        raise RuntimeError(
            "节点仓库下载完成，但 __init__.py 缺少 Director-Lab 所需节点映射："
            + ", ".join(missing)
        )
    log("[节点] 映射检查通过：" + ", ".join(REQUIRED_CUSTOM_NODE_TYPES))
    return target


def dependency_probe(python_exe: str) -> list[str]:
    code = (
        "import importlib.util;"
        "mods=('qwen_tts','soundfile','transformers','huggingface_hub',"
        "'numpy','accelerate','safetensors','librosa');"
        "print(' '.join(m for m in mods if importlib.util.find_spec(m) is None))"
    )
    result = subprocess.run(
        [python_exe, "-c", code], capture_output=True, text=True, timeout=120
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "unknown").strip()
        raise RuntimeError("无法检查 ComfyUI Python 依赖：" + detail[-1000:])
    return (result.stdout or "").strip().split()


def install_minimal_dependencies(python_exe: str) -> None:
    """安装 DarioFT 所需 Python 包，但绝不安装或升级 torch/CUDA。"""
    missing = dependency_probe(python_exe)
    if not missing:
        log("[依赖] Qwen3-TTS 运行依赖已存在，跳过安装")
        return

    log("[依赖] 缺少核心模块：" + ", ".join(missing))
    # qwen-tts 使用 --no-deps，避免它自行更换 ComfyUI 的 torch/CUDA 版本。
    if "qwen_tts" in missing:
        run([python_exe, "-m", "pip", "install", "--no-deps", "qwen-tts"])

    # 与主部署脚本现有 Qwen3-TTS 依赖基线保持一致；不包含 torch。
    packages = [
        "numpy",
        "safetensors",
        "soundfile",
        "accelerate",
        "librosa",
        "modelscope",
        "sox",
        "transformers==4.57.3",
        "huggingface_hub<2",
        "tensorboard",
    ]
    run([python_exe, "-m", "pip", "install", *packages])

    # 下载器必需 huggingface_hub；DarioFT 节点导入还需 qwen_tts 等。
    check = subprocess.run(
        [
            python_exe,
            "-c",
            "import torch, qwen_tts, soundfile, numpy, transformers, huggingface_hub, accelerate, safetensors, librosa;"
            "print('Director-Lab DarioFT Qwen3-TTS dependencies OK')",
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )
    if check.returncode != 0:
        detail = (check.stderr or check.stdout or "unknown error").strip().splitlines()
        raise RuntimeError(
            "依赖安装后自检失败：" + (detail[-1] if detail else "unknown")
        )
    log("[依赖] 核心依赖自检通过；torch 未被本脚本安装或升级")


def model_dir(comfy_dir: Path, variant: str) -> Path:
    repo = MODEL_REPOS.get(variant)
    if not repo:
        raise ValueError(f"未知模型类型 {variant!r}；可选：{', '.join(MODEL_REPOS)}")
    # DarioFT get_local_model_path() 映射为 models/Qwen3-TTS/<repo basename>
    return comfy_dir / "models" / "Qwen3-TTS" / Path(repo).name


def model_is_complete(comfy_dir: Path, variant: str) -> tuple[bool, list[str]]:
    root = model_dir(comfy_dir, variant)
    issues: list[str] = []
    for relative, minimum_bytes in MODEL_REQUIRED:
        path = root / relative
        if not path.is_file():
            issues.append(f"缺少 {relative}")
            continue
        size = path.stat().st_size
        if size < minimum_bytes:
            issues.append(
                f"文件不完整 {relative}（{human(size)}，要求至少 {human(minimum_bytes)}）"
            )
    return not issues, issues


def download_model(
    comfy_dir: Path,
    variant: str,
    *,
    workers: int = 3,
    force: bool = False,
) -> Path:
    if variant not in MODEL_REPOS:
        raise ValueError(f"未知模型类型 {variant!r}；可选：{', '.join(MODEL_REPOS)}")

    ready, issues = model_is_complete(comfy_dir, variant)
    destination = model_dir(comfy_dir, variant)
    if ready and not force:
        log(f"[跳过] {variant} 模型已完整下载，无需重复下载：{destination}")
        return destination

    try:
        from huggingface_hub import snapshot_download
    except Exception as exc:
        raise RuntimeError(
            "无法导入 huggingface_hub。请先使用 --python 指定 ComfyUI Python，"
            "并运行 install --install-deps。"
        ) from exc

    endpoint = os.environ.get("HF_ENDPOINT", "https://huggingface.co").rstrip("/")
    token = os.environ.get("HF_TOKEN", "").strip() or None
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "60")

    destination.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(str(destination)).free
    log("=" * 68)
    log(f"[模型] 类型：{variant}")
    log(f"[模型] 仓库：{MODEL_REPOS[variant]}")
    log(f"[模型] DarioFT 加载目录：{destination}")
    log(f"[模型] HF 端点：{endpoint}")
    log(f"[模型] 磁盘剩余：{human(free)}")
    if issues:
        log("[模型] 待补齐：" + "；".join(issues))
    log("[模型] 自动下载缺失文件；已存在的文件复用，未完成的下载自动续传")
    log("=" * 68)

    parameters = inspect.signature(snapshot_download).parameters
    kwargs = {
        "repo_id": MODEL_REPOS[variant],
        "local_dir": str(destination),
        "max_workers": max(1, int(workers)),
        "allow_patterns": SNAPSHOT_ALLOW_PATTERNS,
    }
    if "token" in parameters and token:
        kwargs["token"] = token
    if "local_dir_use_symlinks" in parameters:
        kwargs["local_dir_use_symlinks"] = False
    if force and "force_download" in parameters:
        kwargs["force_download"] = True

    last_error: Exception | None = None
    for attempt in range(1, 4):
        try:
            log(f"[模型] 下载尝试 {attempt}/3")
            snapshot_download(**kwargs)
            last_error = None
            break
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            last_error = exc
            log(f"[模型] 下载失败：{type(exc).__name__}: {exc}")
            if attempt < 3:
                time.sleep(attempt * 5)
    if last_error:
        raise RuntimeError(f"{variant} 模型下载失败：{last_error}") from last_error

    ready, issues = model_is_complete(comfy_dir, variant)
    if not ready:
        raise RuntimeError(
            f"{variant} 模型下载后校验未通过：" + "；".join(issues)
        )
    log(f"[模型] {variant} 下载并校验通过")
    return destination


def verify_models(
    comfy_dir: Path,
    variants: Iterable[str] = MODEL_REPOS.keys(),
) -> bool:
    all_ok = True
    for variant in variants:
        ready, issues = model_is_complete(comfy_dir, variant)
        log(("[校验] OK   " if ready else "[校验] ERROR") + f" {variant}")
        if not ready:
            all_ok = False
            for issue in issues:
                log("         " + issue)
    return all_ok


def check_runtime_nodes(port: int = 8188) -> bool:
    """检查 Director-Lab 实际工作流的所有节点是否在运行中的 ComfyUI 注册。"""
    missing: list[str] = []
    for node_type in REQUIRED_WORKFLOW_NODE_TYPES:
        url = f"http://127.0.0.1:{int(port)}/object_info/{node_type}"
        try:
            request = urllib.request.Request(
                url, headers={"User-Agent": "director-lab-qwen3-tts-setup/1.0"}
            )
            with urllib.request.urlopen(request, timeout=8) as response:
                data = json.loads(response.read().decode("utf-8") or "{}")
            if node_type in data:
                log("[节点检查] 已注册：" + node_type)
            else:
                log("[节点检查] 未注册：" + node_type)
                missing.append(node_type)
        except Exception as exc:
            log(f"[节点检查] 无法检查 {node_type}：{exc}")
            missing.append(node_type)
    if missing:
        log("[节点检查] 工作流所需节点不齐或 ComfyUI 未运行：" + ", ".join(missing))
        return False
    log("[节点检查] Director-Lab VoiceDesign / VoiceClone 工作流节点全部注册")
    return True


def print_plan(comfy_dir: Path, python_exe: str, node_dirname: str | None = None) -> None:
    log("Director-Lab Qwen3-TTS VoiceDesign / VoiceClone 部署计划")
    log(f"ComfyUI：{comfy_dir}")
    log(f"Python：{python_exe}")
    log(f"DarioFT 节点仓库：{NODE_REPO}")
    log(f"节点目录：{node_dir(comfy_dir, node_dirname)}")
    log("工作流节点：" + ", ".join(REQUIRED_WORKFLOW_NODE_TYPES))
    for variant, repo in MODEL_REPOS.items():
        log(f"{variant:8} {repo}")
        log(f"         -> {model_dir(comfy_dir, variant)}")
    log("注意：这是 Director-Lab 当前 DarioFT API Format 工作流使用的目录，不是 Wanaigc 的 models/TTS/Qwen 目录。")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="为 Director-Lab 部署 DarioFT Qwen3-TTS VoiceDesign / VoiceClone 工作流依赖"
    )
    parser.add_argument(
        "--comfy-dir",
        default=os.environ.get("COMFY_DIR"),
        help="ComfyUI 根目录（包含 main.py）；也可设置 COMFY_DIR",
    )
    parser.add_argument(
        "--python",
        default=os.environ.get("COMFY_PYTHON"),
        help="ComfyUI 实际运行的 Python；默认当前 Python 或 COMFY_PYTHON",
    )
    parser.add_argument(
        "--node-dir",
        default=NODE_DIRNAME,
        help="custom_nodes 下的节点目录名；默认与主部署脚本一致",
    )
    sub = parser.add_subparsers(dest="command", required=False)

    sub.add_parser("plan", help="显示节点、模型和目录计划")

    p = sub.add_parser("install", help="安装 DarioFT 节点并下载所选模型")
    p.add_argument("--models", nargs="+", choices=list(MODEL_REPOS), default=["design", "clone"])
    p.add_argument("--workers", type=int, default=int(os.environ.get("HF_MAX_WORKERS", "3")))
    p.add_argument("--install-deps", action="store_true", help="安装/修复依赖；不会安装或升级 torch")
    p.add_argument("--update", action="store_true", help="更新现有 DarioFT Git 节点仓库")
    p.add_argument("--no-download", action="store_true", help="只安装节点，不下载模型")

    p = sub.add_parser("node", help="只安装/检查 DarioFT 节点包")
    p.add_argument("--update", action="store_true")
    p.add_argument("--install-deps", action="store_true")

    p = sub.add_parser("download", help="下载 VoiceDesign / VoiceClone 模型")
    p.add_argument("--models", nargs="+", choices=list(MODEL_REPOS), default=list(MODEL_REPOS))
    p.add_argument("--workers", type=int, default=int(os.environ.get("HF_MAX_WORKERS", "3")))
    p.add_argument("--force", action="store_true")

    p = sub.add_parser("verify", help="校验模型文件完整性")
    p.add_argument("--models", nargs="+", choices=list(MODEL_REPOS), default=list(MODEL_REPOS))

    p = sub.add_parser("check-nodes", help="检查运行中的 ComfyUI 工作流节点")
    p.add_argument("--port", type=int, default=int(os.environ.get("COMFY_PORT", "8188")))

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(raw_argv)

    if args.command is None:
        # 无子命令时直接执行完整部署，不显示菜单、不等待用户输入。
        # 自动检查并补齐 DarioFT 运行依赖，然后安装节点并下载/补齐两个模型。
        # install_minimal_dependencies() 会先检测模块；已安装的依赖会直接跳过。
        log(f"\n[默认操作] 直接执行完整部署（Qwen3-TTS v{__version__}）")
        log("[默认操作] 自动安装/补齐依赖、DarioFT 节点、VoiceDesign 与 Clone 模型。")
        next_argv = raw_argv + ["install", "--install-deps"]
        return main(next_argv)

    if args.command == "check-nodes":
        return 0 if check_runtime_nodes(args.port) else 1

    comfy_dir = detect_comfy_dir(args.comfy_dir)
    python_exe = resolve_python(args.python)

    if args.command == "plan":
        print_plan(comfy_dir, python_exe, args.node_dir)
        return 0

    if args.command == "node":
        if args.install_deps:
            install_minimal_dependencies(python_exe)
        target = clone_node_pack(
            comfy_dir, update=args.update, node_dirname=args.node_dir
        )
        log(f"[完成] DarioFT 节点已安装：{target}")
        log("[提示] 完全重启 ComfyUI 后运行 check-nodes。")
        return 0

    if args.command == "install":
        if args.install_deps:
            install_minimal_dependencies(python_exe)
        else:
            missing = dependency_probe(python_exe)
            if missing:
                raise RuntimeError(
                    "ComfyUI Python 缺少依赖模块：" + ", ".join(missing) + "。\n"
                    "请使用 --python 指定 ComfyUI 实际 Python，并加 --install-deps。"
                )
        clone_node_pack(
            comfy_dir, update=args.update, node_dirname=args.node_dir
        )
        if not args.no_download:
            for variant in args.models:
                download_model(comfy_dir, variant, workers=args.workers)
        log("[完成] Director-Lab DarioFT Qwen3-TTS 节点与模型部署完成。")
        log("[重要] 完全重启 ComfyUI，然后检查：")
        log(
            f"  {Path(__file__).name} --comfy-dir {comfy_dir} "
            f"--python {python_exe} check-nodes --port {os.environ.get('COMFY_PORT', '8188')}"
        )
        return 0

    if args.command == "download":
        for variant in args.models:
            download_model(
                comfy_dir,
                variant,
                workers=args.workers,
                force=args.force,
            )
        return 0

    if args.command == "verify":
        return 0 if verify_models(comfy_dir, args.models) else 1

    parser.print_help()
    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        log("\n[中断] 用户停止操作；Hugging Face 下载缓存会保留，可重新运行续传。")
        raise SystemExit(130)
    except Exception as exc:
        log(f"[失败] {type(exc).__name__}: {exc}")
        raise SystemExit(1)
