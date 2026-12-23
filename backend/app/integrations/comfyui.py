"""ComfyUI 客户端：远端渲染底座的全部远程交互封装。

错误码映射（ARCHITECTURE.md §5.5 失败分类表）：
- 连接失败/超时 → comfy_unreachable / comfy_timeout
- 提交成功但本地未保存 → submission_unknown（由调用方处理）
- 产物缺失/类型不符 → output_missing / output_type_mismatch
纪律（AGENTS.md §3-4）：所有网络调用在短数据库事务之外执行。
"""
import json
import logging
import threading
import time
from typing import Any

import httpx

from app.core.config import get_settings

logger = logging.getLogger(__name__)

# 瞬时网络错误重试：仅对幂等请求生效，避免 POST /prompt 重试导致同一工作流重复提交。
_RETRYABLE_METHODS = {"GET", "HEAD", "OPTIONS"}
_RETRY_ATTEMPTS = 3          # 总尝试次数（含首次）
_RETRY_BACKOFF_SECONDS = 0.3  # 指数退避基数


def format_comfy_execution_error(messages: Any) -> str:
    """把 ComfyUI 的 execution_error 事件整理成可读错误信息。

    ComfyUI 的 status.messages 是 [type, data] 列表，整段 json.dumps 后截断会丢掉
    exception_message（真正的失败原因），前端只能看到半截 JSON。这里优先提取
    execution_error / execution_interrupted 的节点与异常信息，未知结构再回退原文。
    """
    err_data: dict | None = None
    interrupted: dict | None = None
    if isinstance(messages, list):
        for item in messages:
            if isinstance(item, list) and len(item) >= 2:
                mtype, data = item[0], item[1]
            elif isinstance(item, dict):
                mtype, data = item.get("type"), item.get("data")
            else:
                continue
            if mtype == "execution_error" and isinstance(data, dict):
                err_data = data
            elif mtype == "execution_interrupted" and isinstance(data, dict):
                interrupted = data
    elif isinstance(messages, dict):
        err_data = messages

    def _node_label(data: dict) -> str:
        node_type = data.get("node_type") or ""
        node_id = data.get("node_id")
        if node_type and node_id is not None:
            return f"{node_type}#{node_id}"
        return node_type or ""

    def _describe(data: dict) -> str:
        node = _node_label(data)
        exc_type = str(data.get("exception_type") or "").strip()
        exc_msg = " ".join(str(data.get("exception_message") or "").split())
        text = ": ".join(x for x in (exc_type, exc_msg) if x) or json.dumps(
            data, ensure_ascii=False
        )
        return f"{node}: {text}" if node else text

    if err_data is not None:
        return f"ComfyUI 节点执行失败（{_describe(err_data)}）"[:1000]
    if interrupted is not None:
        node = _node_label(interrupted)
        return f"ComfyUI 任务被中断（{node}）" if node else "ComfyUI 任务被中断"
    return json.dumps(messages, ensure_ascii=False)[:1000]

# 进程内共享 httpx.Client：复用连接池，避免每次请求新建/销毁 TCP 连接。
# key = (base_url, timeout, trust_env)
_shared_clients: dict[tuple[str, float, bool], httpx.Client] = {}
_shared_clients_lock = threading.Lock()
_POOL_LIMITS = httpx.Limits(
    max_connections=32, max_keepalive_connections=16, keepalive_expiry=30.0
)


def _shared_client(base_url: str, timeout: float, trust_env: bool = False) -> httpx.Client:
    """取（或创建）进程内复用的 httpx 客户端。"""
    key = (base_url, float(timeout), trust_env)
    with _shared_clients_lock:
        client = _shared_clients.get(key)
        if client is None or client.is_closed:
            client = httpx.Client(timeout=timeout, trust_env=trust_env, limits=_POOL_LIMITS)
            _shared_clients[key] = client
        return client


def close_shared_clients() -> None:
    """关闭并清空共享连接池（进程退出或测试隔离时调用）。"""
    with _shared_clients_lock:
        for client in _shared_clients.values():
            client.close()
        _shared_clients.clear()


class ComfyUIError(Exception):
    """ComfyUI 交互错误，携带失败分类错误码。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class ComfyUIClient:
    def __init__(self, base_url: str | None = None, timeout: float | None = None):
        settings = get_settings()
        self.base_url = (base_url or settings.comfyui_base_url).rstrip("/")
        self.timeout = timeout or settings.comfyui_timeout_seconds

    def _request(self, method: str, path: str, **kwargs) -> Any:
        url = f"{self.base_url}{path}"
        attempts = _RETRY_ATTEMPTS if method.upper() in _RETRYABLE_METHODS else 1
        error: ComfyUIError | None = None
        cause: Exception | None = None
        for attempt in range(attempts):
            try:
                resp = _shared_client(self.base_url, self.timeout).request(method, url, **kwargs)
                break
            except httpx.TimeoutException as e:
                error, cause = ComfyUIError("comfy_timeout", f"请求超时: {e}"), e
            except httpx.ConnectError as e:
                error, cause = ComfyUIError("comfy_unreachable", f"连接失败: {e}"), e
            except httpx.TransportError as e:
                error, cause = ComfyUIError("comfy_unreachable", f"网络错误: {e}"), e
            except httpx.HTTPError as e:
                error, cause = ComfyUIError("comfy_unreachable", f"网络错误: {e}"), e
            if attempt + 1 < attempts:
                time.sleep(_RETRY_BACKOFF_SECONDS * (2 ** attempt))
        else:
            assert error is not None
            raise error from cause
        if resp.status_code >= 400:
            raise ComfyUIError("comfy_execution_error", f"HTTP {resp.status_code}: {resp.text[:300]}")
        if resp.headers.get("content-type", "").startswith("application/json"):
            return resp.json()
        return resp.content

    def test_connection(self) -> dict:
        """连通性测试：拉取系统状态，并校验响应确实是 ComfyUI。

        2026-12-15 实测：CloudStudio / Colab 隧道域名过期后，平台反代会返回
        **HTTP 200 + 登录页 HTML**（title「CloudStudio」）。`_request` 因
        content-type 不是 application/json 而返回原始 bytes，`raise_for_status`
        也全绿 → 探活判定「ok」，任务却全部停在 queued 零进展（ep1 12 镜 /
        ep3 13 镜实测 20 分钟不动，日志无任何错误）。health 面板同时假报绿。

        判据：必须是 dict 且含 `system` 键，否则按不可达处理并带出诊断信息。
        """
        payload = self._request("GET", "/system_stats")
        if not isinstance(payload, dict) or "system" not in payload:
            preview = ""
            if isinstance(payload, (bytes, bytearray)):
                preview = payload[:200].decode("utf-8", "replace")
            else:
                preview = str(payload)[:200]
            raise ComfyUIError(
                "comfy_unreachable",
                "响应不是 ComfyUI system_stats（疑似隧道已过期、反代返回登录页）："
                f"{preview}",
            )
        return payload

    def submit_prompt(self, workflow: dict, client_id: str = "director-lab") -> str:
        """提交工作流，返回远端 prompt_id。"""
        payload = {"prompt": workflow, "client_id": client_id}
        result = self._request("POST", "/prompt", json=payload)
        prompt_id = result.get("prompt_id")
        if not prompt_id:
            raise ComfyUIError("comfy_execution_error", f"提交响应缺少 prompt_id: {result}")
        return prompt_id

    def get_history(self, prompt_id: str) -> dict | None:
        """查询任务历史。返回 None 表示任务尚未完成（仍在队列或执行中）。"""
        result = self._request("GET", f"/history/{prompt_id}")
        if not result:
            return None
        return result.get(prompt_id)

    def get_queue(self) -> dict:
        """查询当前队列状态。"""
        return self._request("GET", "/queue")

    def free_memory(self) -> Any:
        """卸载 ComfyUI 中残留的闲置模型并释放显存缓存。

        视频二采（SelfLiftH3Sampler）进入高分辨率阶段前需要大块临时显存；
        上一个任务（TTS/生图/上一镜视频）留下的模型权重会占住显存，导致
        ComfyUI 的高分块规划误判为 1 块而 OOM。视频任务串行提交前先清空
        闲置模型，让当前 prompt 只按需加载用到的模型。
        """
        return self._request(
            "POST",
            "/free",
            json={"unload_models": True, "free_memory": True},
        )

    def find_recent_prompt(self, client_id: str, history_limit: int = 50) -> str | None:
        """按 client_id 回查最近提交的 prompt_id（提交响应丢失时避免重复提交）。

        POST /prompt 请求超时不等于服务端未接收：请求可能已入队或已在执行。
        先查 /queue 的 running/pending，再查最近 history，命中即返回，
        调用方可续跑原任务，而不是换实例重复提交或直接判失败留下孤儿任务。
        """
        def _extra_cid(extra) -> str | None:
            return extra.get("client_id") if isinstance(extra, dict) else None

        try:
            queue = self.get_queue()
        except ComfyUIError:
            queue = {}
        best: tuple[int, str] | None = None
        if isinstance(queue, dict):
            for key in ("queue_running", "queue_pending"):
                for entry in queue.get(key) or []:
                    if not isinstance(entry, list) or len(entry) < 4:
                        continue
                    num, pid, extra = entry[0], entry[1], entry[3]
                    if not pid or _extra_cid(extra) != client_id:
                        continue
                    n = num if isinstance(num, int) else 0
                    if best is None or n > best[0]:
                        best = (n, pid)
        if best is not None:
            return best[1]

        try:
            history = self._request("GET", "/history", params={"max_items": history_limit})
        except ComfyUIError:
            return None
        if not isinstance(history, dict):
            return None
        newest: tuple[int, str] | None = None
        for pid, entry in history.items():
            if not isinstance(entry, dict):
                continue
            prompt = entry.get("prompt")
            if not isinstance(prompt, list) or len(prompt) < 4:
                continue
            if _extra_cid(prompt[3]) != client_id:
                continue
            num = prompt[0] if isinstance(prompt[0], int) else 0
            if newest is None or num > newest[0]:
                newest = (num, pid)
        return newest[1] if newest is not None else None

    def interrupt(self) -> None:
        """全局中断（会中断 ComfyUI 上所有正在执行的任务，调用方需二次确认）。"""
        self._request("POST", "/interrupt")

    def cancel_prompt(self, prompt_id: str) -> bool:
        """取消指定任务：排队中从队列删除；确认正在运行后再中断，避免误伤其他任务。"""
        cancelled = False
        try:
            self._request("POST", "/queue", json={"delete": [prompt_id]})
            cancelled = True
        except ComfyUIError:
            pass
        try:
            running = (self.get_queue() or {}).get("queue_running", [])
            for entry in running:
                if isinstance(entry, list) and len(entry) > 1 and entry[1] == prompt_id:
                    self.interrupt()
                    cancelled = True
                    break
        except ComfyUIError:
            pass
        return cancelled

    def upload_image(self, file_path: str, filename: str | None = None, subfolder: str = "", overwrite: bool = True) -> str:
        """上传媒体文件，返回 ComfyUI 侧文件名。"""
        import os
        name = filename or os.path.basename(file_path)
        with open(file_path, "rb") as f:
            files = {"image": (name, f)}
            data = {
                "subfolder": subfolder,
                "overwrite": "true" if overwrite else "false",
                "type": "input",
            }
            result = self._request("POST", "/upload/image", files=files, data=data)
        comfy_name = result.get("name")
        if not comfy_name:
            raise ComfyUIError("comfy_upload_failed", f"上传响应缺少文件名: {result}")
        return comfy_name

    def upload_audio(self, file_path: str, filename: str | None = None) -> str:
        """上传音频到 input 目录；ComfyUI 的图片/音频上传共用该端点。"""
        return self.upload_image(file_path, filename=filename)

    def download_file(self, filename: str, subfolder: str = "", file_type: str = "output") -> bytes:
        """下载产物文件内容。"""
        params = {"filename": filename, "subfolder": subfolder, "type": file_type}
        result = self._request("GET", "/view", params=params)
        if not isinstance(result, bytes):
            raise ComfyUIError("output_missing", f"产物下载失败: {filename}")
        return result

    def extract_outputs(self, history_entry: dict) -> dict:
        """从历史记录提取产物清单：节点 ID → 产物列表（images/videos/audio）。"""
        outputs = history_entry.get("outputs", {})
        result = {}
        for node_id, node_out in outputs.items():
            items = []
            for kind in ("images", "videos", "audio", "gifs"):
                for item in node_out.get(kind, []):
                    items.append({
                        "kind": kind.rstrip("s"),
                        "filename": item.get("filename"),
                        "subfolder": item.get("subfolder", ""),
                        "type": item.get("type", "output"),
                    })
            if items:
                result[node_id] = items
        return result

    def wait_for_job_ws(
        self,
        prompt_id: str,
        client_id: str = "director-lab",
        on_progress=None,
        poll_deadline: float | None = None,
    ) -> tuple[bool, str | None]:
        """通过 WebSocket 等待任务完成，返回 (是否完成, 失败错误码或 None)。

        - 订阅 ComfyUI 的 /ws?clientId=... 事件流，接收进度事件（progress/executing/executed）
        - on_progress(payload) 回调用于进度上报（如 {"value": 3, "max": 5, "node": "12"}）
        - WebSocket 异常或超时时降级为 HTTP 轮询 get_history，保证任务不因 WS 断连而丢失
        - poll_deadline 为 Unix 时间戳截止时刻；None 表示不设截止（由调用方控制）
        """
        import asyncio
        import time as _time

        ws_url = self.base_url.replace("http://", "ws://", 1).replace("https://", "wss://", 1)

        async def _run() -> tuple[bool, str | None]:
            try:
                import websockets

                async with websockets.connect(
                    f"{ws_url}/ws?clientId={client_id}",
                    open_timeout=10,
                    close_timeout=5,
                    max_size=2**22,
                ) as ws:
                    while True:
                        if poll_deadline is not None and _time.time() >= poll_deadline:
                            return False, None
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                        except asyncio.TimeoutError:
                            continue
                        if isinstance(raw, bytes):
                            continue  # 预览帧二进制数据，跳过
                        try:
                            msg = json.loads(raw)
                        except (TypeError, ValueError):
                            continue
                        mtype = msg.get("type", "")
                        data = msg.get("data", {}) or {}
                        if mtype == "progress" and on_progress:
                            # 同一 ComfyUI 实例上的所有任务共享同一条 /ws 事件流，
                            # progress 事件必须按 prompt_id 过滤；否则多任务并存时
                            # 排队任务会收到其它正在运行任务的进度，本地进度百分比失真。
                            _evt_pid = data.get("prompt_id")
                            if _evt_pid and _evt_pid != prompt_id:
                                continue
                            try:
                                on_progress({
                                    "value": data.get("value"),
                                    "max": data.get("max"),
                                    "node": data.get("node"),
                                })
                            except Exception:
                                pass
                        elif mtype == "executing":
                            # node=None 且 prompt_id 匹配表示该任务执行完毕
                            if data.get("prompt_id") == prompt_id and data.get("node") is None:
                                # 执行结束，通过 history 确认终态
                                return True, None
                        elif mtype == "execution_error":
                            if data.get("prompt_id") == prompt_id:
                                detail = format_comfy_execution_error(data)
                                return True, f"comfy_execution_error:{detail}"
                        elif mtype == "execution_success":
                            if data.get("prompt_id") == prompt_id:
                                return True, None
            except Exception as e:
                # WebSocket 不可用：降级为 HTTP 轮询（记录原因，便于观测 WS 加速是否长期失效）
                logger.warning("ComfyUI WebSocket 等待失败，降级为 HTTP 轮询: %s", e)
                return False, None
            return False, None

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            done, err = asyncio.run(_run())
        else:
            # 已处于事件循环中时 asyncio.run 会直接抛错，明确降级而不是炸掉调用方
            logger.warning("wait_for_job_ws 在已有事件循环中调用，降级为 HTTP 轮询")
            done, err = False, None
        if done:
            return True, err
        # WS 未确认终态（断连/超时/无事件）：降级 HTTP 轮询确认
        history = self.get_history(prompt_id)
        if history is None:
            return False, None
        return self.is_job_done(history)

    def is_job_done(self, history_entry: dict) -> tuple[bool, str | None]:
        """判断历史记录是否为终态。返回 (是否完成, 失败错误码或 None)。"""
        status = history_entry.get("status", {})
        status_str = status.get("status_str", "")
        if status_str == "success":
            return True, None
        if status_str == "error":
            messages = status.get("messages", [])
            detail = format_comfy_execution_error(messages) if messages else "未知错误"
            return True, f"comfy_execution_error:{detail}"
        return False, None

    def wait_for_job_http(
        self,
        prompt_id: str,
        on_progress=None,
        poll_interval: float = 3.0,
        poll_deadline: float | None = None,
    ) -> tuple[bool, str | None]:
        """纯 HTTP 轮询等待任务完成（不依赖 WebSocket），返回 (是否完成, 失败错误码或 None)。

        与 wait_for_job_ws 的区别：
        - 不使用 websockets 连接 /ws 事件流
        - 通过 GET /queue 获取队列中任务的实时进度（替代 WS progress 事件）
        - 通过 GET /history/{prompt_id} 轮询判断终态
        - 进度回调 on_progress(payload) 从 /queue 的 running 队列中提取

        Args:
            prompt_id: ComfyUI 任务 ID
            on_progress: 进度回调，payload 格式 {"value": int, "max": int, "node": str}
            poll_interval: 轮询间隔（秒），默认 3.0
            poll_deadline: Unix 时间戳截止时刻；None 表示不设截止（由调用方控制）

        Returns:
            (done: bool, error_code: str | None)
            - (True, None) 任务成功完成
            - (True, "comfy_execution_error:...") 任务失败
            - (False, None) 超时未完成（poll_deadline 到达）
        """
        import time as _time

        while True:
            if poll_deadline is not None and _time.time() >= poll_deadline:
                return False, None

            # 1. 轮询队列获取进度（HTTP GET /queue）
            if on_progress:
                try:
                    queue_data = self._request("GET", "/queue")
                    running_list = (queue_data or {}).get("queue_running", [])
                    for entry in running_list:
                        if not isinstance(entry, list) or len(entry) < 3:
                            continue
                        # ComfyUI 队列条目格式为 [number, prompt_id, prompt, extra_data, outputs]；
                        # 部分旧版本会把 prompt_id 放在首位，这里两种都兼容。
                        pid = entry[1] if isinstance(entry[1], str) else entry[0]
                        if pid != prompt_id:
                            continue
                        # 只有少数分支会在条目里附带 step/total，有则上报；没有就跳过。
                        for item in entry[2:]:
                            if not isinstance(item, dict):
                                continue
                            step = item.get("step")
                            total = item.get("total")
                            if step is None or total is None:
                                continue
                            try:
                                on_progress({
                                    "value": int(step),
                                    "max": int(total),
                                    "node": "queue",
                                })
                            except Exception:
                                pass
                            break
                except ComfyUIError:
                    pass  # /queue 不可用不影响终态判断

            # 2. 轮询 history 判断终态
            try:
                history = self.get_history(prompt_id)
            except ComfyUIError:
                # 网络错误：等待重试
                _time.sleep(min(poll_interval, 2.0))
                continue

            if history is not None:
                done, err = self.is_job_done(history)
                if done:
                    return done, err
                # history 存在但未完成：退出信号（任务仍在执行）
                # 继续轮询

            # 未完成：等待后重试
            _time.sleep(poll_interval)
