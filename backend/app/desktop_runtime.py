"""桌面运行期控制：保存 Uvicorn Server 引用，供更新安装触发优雅退出。"""
from __future__ import annotations

import threading
import time

_lock = threading.Lock()
_server = None
_shutdown_requested = False


def set_server(server) -> None:
    global _server
    with _lock:
        _server = server


def get_server():
    with _lock:
        return _server


def request_shutdown() -> bool:
    """请求 Uvicorn 优雅退出；返回是否找到运行中的 Server。"""
    global _shutdown_requested
    with _lock:
        server = _server
        _shutdown_requested = True
    if server is not None:
        server.should_exit = True
        return True
    return False


def request_shutdown_after(delay: float = 1.0) -> None:
    def _run() -> None:
        time.sleep(max(0.0, float(delay)))
        request_shutdown()

    threading.Thread(target=_run, name="dlab-update-shutdown", daemon=True).start()


def shutdown_requested() -> bool:
    with _lock:
        return _shutdown_requested


def reset_for_tests() -> None:
    global _server, _shutdown_requested
    with _lock:
        _server = None
        _shutdown_requested = False
