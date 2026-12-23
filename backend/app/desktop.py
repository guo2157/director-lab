"""Windows 桌面版启动器（PyInstaller 打包入口）。

职责：
- 数据目录固定到 %APPDATA%\\DirectorLab，避免写入只读的程序目录
- 把打包内的 ffmpeg/ffprobe 目录注入 PATH（业务代码用 shutil.which 探测）
- 启动 uvicorn（显式 Server 实例，可被更新安装流程优雅关闭），服务真正 started 后
  写入更新握手状态并自动打开浏览器
- 调度进程由 API lifespan 自动拉起（见 app/main.py），无需单独的子进程
"""
from __future__ import annotations

import argparse
import logging
import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

APP_DIR_NAME = "DirectorLab"
DEFAULT_PORT = 8765

_LOG_STREAM = None


def _bundle_dir() -> Path:
    """打包后的资源根目录；开发态为 backend/ 目录。"""
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        return Path(bundle)
    return Path(__file__).resolve().parents[1]


def _app_root() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    root = Path(base) / APP_DIR_NAME
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / "logs").mkdir(parents=True, exist_ok=True)
    return root


def _redirect_output(root: Path) -> None:
    """窗口模式（无控制台）下 sys.stdout/stderr 为 None，统一重定向到日志文件。"""
    global _LOG_STREAM
    if sys.stdout is not None and sys.stderr is not None:
        return
    _LOG_STREAM = open(root / "logs" / "desktop.log", "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = _LOG_STREAM
    if sys.stderr is None:
        sys.stderr = _LOG_STREAM


def _prepare_environment() -> Path:
    root = _app_root()
    data_dir = root / "data"
    bundle = _bundle_dir()

    # ./data 类相对路径（runtime_settings.json、默认 SQLite 路径）统一落到 APPDATA
    os.chdir(root)

    bin_dir = bundle / "bin"
    if bin_dir.is_dir():
        os.environ["PATH"] = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"

    os.environ.setdefault("DLAB_DATA_DIR", str(data_dir))
    os.environ.setdefault("DLAB_DATABASE_URL", f"sqlite:///{(data_dir / 'director_lab.db').as_posix()}")
    os.environ.setdefault("DLAB_MEDIA_DIR", str(data_dir / "media"))
    workflows = bundle / "data" / "workflows"
    if workflows.is_dir():
        os.environ.setdefault("DLAB_WORKFLOW_DIR", str(workflows))
    return root


def _pick_port(start: int = DEFAULT_PORT, tries: int = 20) -> int:
    for port in range(start, start + tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError(f"端口 {start}-{start + tries - 1} 均被占用，请关闭占用程序后重试")


def _fatal(message: str) -> None:
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, message, "Director Lab 启动失败", 0x10)
    except Exception:  # noqa: BLE001
        print(message, file=sys.stderr)


def _open_url(port: int) -> str:
    from app.core.config import get_settings

    cfg = get_settings()
    if not (cfg.comfyui_base_url or cfg.comfyui_instances_json):
        return f"http://127.0.0.1:{port}/settings"
    return f"http://127.0.0.1:{port}/"


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--update-run-id", dest="update_run_id", default=None)
    parser.add_argument("--no-browser", dest="no_browser", action="store_true")
    parser.add_argument("--agent-doctor", dest="agent_doctor", action="store_true")
    parser.add_argument("--fix", dest="doctor_fix", action="store_true")
    parser.add_argument("--hours", dest="doctor_hours", type=float, default=6.0)
    parser.add_argument("--json", dest="doctor_json", action="store_true")
    args, _unknown = parser.parse_known_args(argv)
    return args


def _run_agent_doctor(root: Path, args: argparse.Namespace) -> int:
    """打包 exe 下的运维体检入口：不启动服务，报告同时写入 logs/agent_doctor.log。"""
    from app.services.agent_doctor import format_report, report_json, run_doctor

    if args.doctor_hours <= 0:
        print("--hours 必须大于 0", file=sys.stderr)
        return 2
    report = run_doctor(fix=args.doctor_fix, hours=args.doctor_hours)
    text = report_json(report) if args.doctor_json else format_report(report)
    log_path = root / "logs" / "agent_doctor.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")
        fh.write(text)
        fh.write("\n")
    print(text)
    return 0


def _watch_startup(server, port: int, run_id: str | None, no_browser: bool) -> None:
    """等待 Uvicorn 真正 ready 后再写握手状态并打开浏览器。"""
    deadline = time.time() + 60.0
    while time.time() < deadline:
        if getattr(server, "started", False):
            break
        if getattr(server, "should_exit", False):
            return
        time.sleep(0.05)
    if not getattr(server, "started", False):
        logging.getLogger("director-lab.desktop").error("服务启动超时，未写入启动握手状态")
        return
    if run_id:
        logger = logging.getLogger("director-lab.desktop")
        try:
            from app.core.version import get_app_version
            from app.main import get_startup_report
            from app.services.update.handshake import write_startup_status

            migration_error = (get_startup_report() or {}).get("migration_error")
            if migration_error:
                # Alembic 迁移失败绝不能写入成功握手，否则更新器会把坏版本判为成功
                write_startup_status(
                    run_id=run_id,
                    port=port,
                    version=get_app_version(),
                    pid=os.getpid(),
                    status="failed",
                    error=f"数据库迁移失败：{migration_error}",
                )
                logger.error("数据库迁移失败，已写入失败握手（将由更新器回滚）: %s", migration_error)
                return
            write_startup_status(
                run_id=run_id,
                port=port,
                version=get_app_version(),
                pid=os.getpid(),
            )
            logger.info(
                "更新启动握手已写入: run_id=%s port=%s version=%s", run_id, port, get_app_version()
            )
        except Exception:  # noqa: BLE001
            logger.exception("写入更新启动握手失败")
    if not no_browser:
        time.sleep(0.2)
        try:
            webbrowser.open(_open_url(port))
        except Exception:  # noqa: BLE001
            logging.getLogger("director-lab.desktop").exception("打开浏览器失败")


def main() -> int:
    args = _parse_args(sys.argv[1:])
    if args.update_run_id:
        os.environ["DLAB_UPDATE_RUN_ID"] = args.update_run_id

    root = _prepare_environment()
    _redirect_output(root)

    if args.agent_doctor:
        try:
            return _run_agent_doctor(root, args)
        except Exception as exc:  # noqa: BLE001
            logging.getLogger("director-lab.desktop").exception("Agent Doctor 执行失败")
            print(f"Agent Doctor 执行失败：{exc}", file=sys.stderr)
            return 1

    import uvicorn

    from app import desktop_runtime
    from app.main import app

    port = _pick_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="info", access_log=False)
    server = uvicorn.Server(config)
    desktop_runtime.set_server(server)
    threading.Thread(
        target=_watch_startup,
        args=(server, port, args.update_run_id, args.no_browser),
        name="dlab-startup-watch",
        daemon=True,
    ).start()
    server.run()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        _fatal(f"应用启动失败：{exc}")
        raise
