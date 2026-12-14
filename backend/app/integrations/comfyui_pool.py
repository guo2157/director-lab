"""ComfyUI 实例池：多实例加权负载均衡与故障转移（替代原三方通道降级机制）。
- 实例配置：[{base_url, weight, enabled}]，经设置页管理，运行时生效
- 选择策略：加权轮询（weighted round-robin），权重为正整数
- 故障转移：获取客户端时探测实例，不可达则按权重尝试其余实例
- 未配置实例时回退到 comfyui_base_url 单实例（兼容旧配置）
- 健康检查熔断（D-19）：后台心跳探测实例可达性，连续失败 N 次熔断摘除，
  半开探测恢复；acquire_client 优先选择健康实例，全部熔断时降级为直接尝试
"""
import json
import os
import random
import threading
import time
from pathlib import Path

from app.core.config import get_settings, save_runtime_settings, clear_settings_cache
from app.integrations.comfyui import ComfyUIClient, ComfyUIError

_lock = threading.Lock()
_rr_counter = 0

# ---- 健康检查熔断状态（进程内缓存 + 跨进程共享文件） ----
# 多 worker 部署时，每个进程原先各自维护一份健康状态：进程 A 熔断的实例，
# 进程 B 仍会去探测/调度；心跳也在每个进程重复跑。现在状态落盘共享，
# 并通过租约保证同一时刻只有一个进程执行心跳探测。
_health_lock = threading.Lock()
_health_state: dict[str, dict] = {}  # base_url -> {fail_count, last_check, circuit_open, open_until, queue_load, load_at}
_last_shared_load = 0.0
_SHARED_LOAD_INTERVAL = 3.0     # 跨进程状态刷新间隔（秒）
_HEARTBEAT_LEASE_SECONDS = 90.0 # 心跳租约（秒），只有持有者执行探测

HEARTBEAT_INTERVAL = 30.0       # 心跳探测间隔（秒）
FAILURE_THRESHOLD = 3           # 连续失败次数达到阈值后熔断
CIRCUIT_OPEN_DURATION = 60.0    # 熔断持续时间（秒），过后进入半开
HALF_OPEN_PROBE_INTERVAL = 10.0 # 半开状态下探测间隔（秒）

PROBE_TIMEOUT = 2.0             # 单次连通性探测超时默认值（秒），可被 settings 覆盖
FAILOVER_BUDGET_SECONDS = 8.0   # 一次 acquire 的故障转移总耗时预算默认值（秒），可被 settings 覆盖


def probe_timeout() -> float:
    """单次探测超时：远端代理链路（如 AutoDL 转发）单次往返可能 5s+，
    固定 2s 会把健康实例误判成不可用，故改为读配置。"""
    return float(getattr(get_settings(), "comfyui_probe_timeout_seconds", PROBE_TIMEOUT) or PROBE_TIMEOUT)


def failover_budget_seconds() -> float:
    """一次 acquire 的故障转移总预算（秒），读配置，缺省沿用常量。"""
    return float(
        getattr(get_settings(), "comfyui_failover_budget_seconds", FAILOVER_BUDGET_SECONDS)
        or FAILOVER_BUDGET_SECONDS
    )


def _shared_files() -> tuple[Path, Path]:
    root = Path(get_settings().data_dir)
    return root / "comfyui_health.json", root / "comfyui_heartbeat.lease"


def _atomic_write_json(path: Path, payload: dict) -> None:
    """原子写 JSON：临时文件 + os.replace，避免其它进程读到半截内容。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _read_shared_health() -> dict:
    path, _ = _shared_files()
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _refresh_shared_health(force: bool = False) -> None:
    """把其它进程写入的健康状态合并进来（按 last_check 取最新）。"""
    global _last_shared_load
    now = time.time()
    if not force and now - _last_shared_load < _SHARED_LOAD_INTERVAL:
        return
    _last_shared_load = now
    shared = _read_shared_health()
    with _health_lock:
        for url, row in shared.items():
            if not isinstance(row, dict):
                continue
            local = _health_state.get(url)
            if local is None or float(row.get("last_check") or 0) > float(local.get("last_check") or 0):
                _health_state[url] = {
                    "fail_count": int(row.get("fail_count") or 0),
                    "last_check": float(row.get("last_check") or 0),
                    "circuit_open": bool(row.get("circuit_open")),
                    "open_until": float(row.get("open_until") or 0),
                    "queue_load": row.get("queue_load"),
                    "load_at": float(row.get("load_at") or 0),
                }


def _persist_health() -> None:
    """把本地健康状态与磁盘快照合并后写回（每实例取 last_check 更新者）。"""
    path, _ = _shared_files()
    shared = _read_shared_health()
    with _health_lock:
        merged = dict(shared)
        for url, row in _health_state.items():
            old = shared.get(url) if isinstance(shared.get(url), dict) else {}
            if float(row.get("last_check") or 0) >= float(old.get("last_check") or 0):
                merged[url] = dict(row)
    _atomic_write_json(path, merged)


def _acquire_heartbeat_lease() -> bool:
    """心跳租约：同一时刻只允许一个进程做真实探测，其余进程只读共享状态。"""
    _, lease_path = _shared_files()
    now = time.time()
    try:
        lease = json.loads(lease_path.read_text("utf-8"))
        holder = int(lease.get("pid") or 0)
        expires = float(lease.get("expires") or 0)
    except (OSError, ValueError, TypeError):
        holder, expires = 0, 0.0
    if holder != os.getpid() and expires > now:
        return False
    _atomic_write_json(lease_path, {"pid": os.getpid(), "expires": now + _HEARTBEAT_LEASE_SECONDS})
    return True


def _record_load(base_url: str, load: int) -> None:
    with _health_lock:
        h = _health_state.get(base_url)
        if h is not None:
            h["queue_load"] = load
            h["load_at"] = time.time()
    _persist_health()


def _cached_load(base_url: str) -> int | None:
    """只读心跳缓存负载；超过两个心跳周期未更新则视为未知。"""
    h = _get_health(base_url)
    load = h.get("queue_load")
    if load is None or time.time() - float(h.get("load_at") or 0) > HEARTBEAT_INTERVAL * 2:
        return None
    return int(load)


def _normalize(raw: list) -> list[dict]:
    instances: list[dict] = []
    for it in raw:
        if not isinstance(it, dict):
            continue
        base_url = (it.get("base_url") or "").strip()
        if not base_url:
            continue
        try:
            weight = max(1, int(it.get("weight", 1)))
        except (TypeError, ValueError):
            weight = 1
        instances.append({
            "base_url": base_url,
            "weight": weight,
            "enabled": bool(it.get("enabled", True)),
        })
    return instances


def list_instances() -> list[dict]:
    """读取全部实例配置；未配置时回退到 comfyui_base_url 单实例。"""
    s = get_settings()
    try:
        raw = json.loads(s.comfyui_instances_json or "[]")
    except (TypeError, ValueError):
        raw = []
    instances = _normalize(raw if isinstance(raw, list) else [])
    if not instances and s.comfyui_base_url:
        instances = [{"base_url": s.comfyui_base_url, "weight": 1, "enabled": True}]
    return instances


def set_instances(instances: list[dict]) -> list[dict]:
    """保存实例配置（运行时生效，写入缓存的 Settings 对象）。
    保存后清空 comfyui_base_url 防止 list_instances() 回退到旧地址，
    并清除进程内 Settings 缓存确保跨进程立即感知变更。"""
    normalized = _normalize(instances)
    s = get_settings()
    s.comfyui_instances_json = json.dumps(normalized, ensure_ascii=False)
    s.comfyui_base_url = ""  # 清除旧回退地址，防止已删除的地址仍然可用
    save_runtime_settings(s)
    clear_settings_cache()  # 强制刷新进程内缓存，确保后续 get_settings() 返回最新值
    return normalized


def enabled_instances() -> list[dict]:
    return [i for i in list_instances() if i["enabled"]]


def _get_health(base_url: str) -> dict:
    """获取或初始化实例的健康状态（先合并其它进程的最新快照）。"""
    _refresh_shared_health()
    with _health_lock:
        if base_url not in _health_state:
            _health_state[base_url] = {
                "fail_count": 0,
                "last_check": 0.0,
                "circuit_open": False,
                "open_until": 0.0,
                "queue_load": None,
                "load_at": 0.0,
            }
        return _health_state[base_url]


def _record_success(base_url: str) -> None:
    """记录实例探测成功，重置失败计数并关闭熔断。"""
    with _health_lock:
        h = _health_state.get(base_url)
        if h:
            h["fail_count"] = 0
            h["circuit_open"] = False
            h["open_until"] = 0.0
            h["last_check"] = time.time()
    _persist_health()


def _record_failure(base_url: str) -> None:
    """记录实例探测失败，达到阈值后熔断。"""
    with _health_lock:
        h = _health_state.get(base_url)
        if not h:
            return
        h["fail_count"] += 1
        h["last_check"] = time.time()
        if h["fail_count"] >= FAILURE_THRESHOLD and not h["circuit_open"]:
            h["circuit_open"] = True
            h["open_until"] = time.time() + CIRCUIT_OPEN_DURATION
    _persist_health()


def is_circuit_open(base_url: str) -> bool:
    """判断实例是否处于熔断状态。"""
    _refresh_shared_health()
    changed = False
    with _health_lock:
        h = _health_state.get(base_url)
        if not h or not h["circuit_open"]:
            return False
        # 熔断时间已过，进入半开状态（允许探测）
        if time.time() >= h["open_until"]:
            h["circuit_open"] = False
            h["fail_count"] = FAILURE_THRESHOLD - 1  # 半开：再失败一次即重新熔断
            changed = True
        else:
            return True
    if changed:
        _persist_health()
    return False


def get_health_summary() -> list[dict]:
    """获取所有实例的健康摘要（供监控面板/进度接口使用，只读缓存不发请求）。"""
    summary = []
    for inst in list_instances():
        url = inst["base_url"]
        h = _get_health(url)
        summary.append({
            "base_url": url,
            "weight": inst["weight"],
            "enabled": inst["enabled"],
            "fail_count": h["fail_count"],
            "circuit_open": h["circuit_open"],
            "last_check": h["last_check"],
            "queue_load": h.get("queue_load"),
            "load_at": h.get("load_at"),
            "healthy": (not h["circuit_open"]) if inst["enabled"] else False,
        })
    return summary


def health_overview() -> dict:
    """健康摘要的聚合视图：总数/可用数/熔断数/启用数 + 最忙负载。"""
    items = get_health_summary()
    enabled = [i for i in items if i["enabled"]]
    open_count = sum(1 for i in enabled if i["circuit_open"])
    loads = [i["queue_load"] for i in enabled if i.get("queue_load") is not None]
    overview = {
        "total": len(items),
        "enabled": len(enabled),
        "healthy": len(enabled) - open_count,
        "circuit_open": open_count,
        "queue_load": max(loads) if loads else None,
        "instances": items,
    }
    # Mock 渲染不经过 ComfyUI：即使实例探测失败/熔断，也不应让前端提示
    # 「生成服务不可用」（实测 mock 下出图成功但横幅显示「1 个实例熔断」）。
    if get_settings().render_mock:
        overview["healthy"] = len(enabled)
        overview["circuit_open"] = 0
        overview["queue_load"] = None
    return overview


def _probe_instance(base_url: str) -> bool:
    """探测单个实例可达性（短超时，避免拖慢心跳/故障转移）。"""
    try:
        ComfyUIClient(base_url=base_url, timeout=probe_timeout()).test_connection()
        _record_success(base_url)
        return True
    except Exception:
        _record_failure(base_url)
        return False


def _probe_and_build(inst: dict) -> ComfyUIClient:
    """用短超时探测实例，连通后返回带常规超时的新客户端。

    探测超时与业务超时分离：探测失败要快速转移，实际提交/轮询仍按配置超时。
    """
    base_url = inst["base_url"]
    ComfyUIClient(base_url=base_url, timeout=probe_timeout()).test_connection()
    return ComfyUIClient(base_url=base_url)


def _describe_probe_failure(base_url: str, exc: Exception) -> str:
    """把单实例探测异常翻译成可行动的一句话诊断。

    历史问题：`_failover_acquire` 曾用裸 `except ComfyUIError` 丢弃每个实例的
    具体原因，最终只报「所有 ComfyUI 实例均不可用」。于是三种完全不同的故障
    （隧道域名已注销 / 返回 403 授权页 / 连得上但超时）在用户和日志里长得一模一样，
    排查时必须手工逐个实例 curl 才能分辨。这里保留原始 code/message 并归类。
    """
    code = getattr(exc, "code", None) or type(exc).__name__
    msg = str(getattr(exc, "message", None) or exc)
    low = msg.lower()
    if "name or service not known" in low or "nodename nor servname" in low or "name resolution" in low:
        hint = "域名无法解析（隧道多半已关闭，需换新隧道地址）"
    elif "http 403" in low or "http 401" in low:
        hint = "返回授权页（隧道失效或需要鉴权）"
    elif code == "comfy_timeout":
        hint = "探测超时（实例过载或网络不通）"
    elif "connection refused" in low or "connect call failed" in low:
        hint = "端口拒绝连接（ComfyUI 进程未启动）"
    else:
        hint = "连接失败"
    return f"{base_url} → {hint}：{code}: {msg[:160]}"


def _refresh_load(url: str) -> None:
    """心跳顺带刷新队列负载，调度时只读缓存、不再同步查 ComfyUI。"""
    try:
        queue = ComfyUIClient(base_url=url, timeout=probe_timeout()).get_queue()
        load = len(queue.get("queue_pending", [])) + len(queue.get("queue_running", []))
        _record_load(url, load)
    except Exception:
        pass


def _heartbeat_loop() -> None:
    """后台心跳：租约持有者定期探测实例并刷新负载缓存。"""
    # Mock 渲染不依赖 ComfyUI，探测只会把真实实例误标为熔断（前端横幅误报），
    # 直接不启动探测循环。
    if get_settings().render_mock:
        return
    while True:
        time.sleep(HEARTBEAT_INTERVAL)
        try:
            if not _acquire_heartbeat_lease():
                continue  # 其它进程在探测，本进程只读共享状态
            for inst in enabled_instances():
                url = inst["base_url"]
                h = _get_health(url)
                # 熔断中且未到半开时间，跳过探测
                if h["circuit_open"] and time.time() < h["open_until"]:
                    continue
                # 半开状态下限制探测频率
                if not h["circuit_open"] and h["fail_count"] >= FAILURE_THRESHOLD - 1:
                    if time.time() - h["last_check"] < HALF_OPEN_PROBE_INTERVAL:
                        continue
                if _probe_instance(url):
                    _refresh_load(url)
        except Exception:
            pass  # 心跳循环不因单次异常退出


_heartbeat_thread: threading.Thread | None = None
_heartbeat_started = False


def start_heartbeat() -> None:
    """启动后台心跳线程（幂等，worker 启动时调用）。"""
    global _heartbeat_thread, _heartbeat_started
    with _health_lock:
        if _heartbeat_started:
            return
        _heartbeat_started = True
    _heartbeat_thread = threading.Thread(target=_heartbeat_loop, daemon=True, name="comfyui-heartbeat")
    _heartbeat_thread.start()


def pick_instance() -> dict | None:
    """加权轮询选择一个启用且未熔断的实例。"""
    global _rr_counter
    pool = [i for i in enabled_instances() if not is_circuit_open(i["base_url"])]
    if not pool:
        # 全部熔断时降级：仍从全部启用实例中选择（直接尝试）
        pool = enabled_instances()
    if not pool:
        return None
    if len(pool) == 1:
        return pool[0]
    seq: list[int] = []
    for idx, inst in enumerate(pool):
        seq.extend([idx] * inst["weight"])
    with _lock:
        pick = seq[_rr_counter % len(seq)]
        _rr_counter += 1
    return pool[pick]


def _pick_among(candidates: list[dict]) -> dict | None:
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    return random.choices(candidates, weights=[c["weight"] for c in candidates], k=1)[0]


def get_instance_load(inst: dict) -> int | None:
    """查询实例实时负载（显式调用，供运维接口使用；调度路径请用缓存）。"""
    try:
        client = ComfyUIClient(base_url=inst["base_url"], timeout=5.0)
        queue = client.get_queue()
        pending = len(queue.get("queue_pending", []))
        running = len(queue.get("queue_running", []))
        return pending + running
    except Exception:
        return None


def pick_instance_by_load(exclude: list[str] | None = None) -> dict | None:
    """按心跳缓存负载选择实例（least-connections）。

    调度路径不再同步查询每个实例的 /queue：那会在提交热路径上叠加 N 次网络
    往返，实例越多越慢。负载由心跳持有者定期刷新并跨进程共享；缓存缺失或
    过期时降级为加权轮询。
    exclude 为要排除的 base_url 列表（任务级故障转移重试时跳过已失败实例）。"""
    excluded = set(exclude or [])
    pool = [i for i in enabled_instances()
            if not is_circuit_open(i["base_url"]) and i["base_url"] not in excluded]
    if not pool:
        pool = [i for i in enabled_instances() if i["base_url"] not in excluded]
    if not pool:
        return None
    if len(pool) == 1:
        return pool[0]
    best, best_score = None, None
    for inst in pool:
        load = _cached_load(inst["base_url"])
        if load is None:
            continue
        # 评分：实际负载 / 权重（权重越高可承担越多负载），同分时取权重高者
        score = (load / inst["weight"], -inst["weight"])
        if best_score is None or score < best_score:
            best, best_score = inst, score
    return best if best is not None else pick_instance()


def _failover_acquire(inst: dict | None, exclude: list[str] | None) -> tuple[ComfyUIClient, dict]:
    """按候选实例逐个探测，成功即返回；总耗时不超过 FAILOVER_BUDGET_SECONDS。

    没有总预算时，最坏耗时 = 实例数 × 单次探测超时，会在用户同步请求路径上
    堆积成数十秒的挂起；这里用预算保证快速失败。
    """
    tried: list[str] = list(exclude or [])
    failures: list[str] = []
    budget = failover_budget_seconds()
    deadline = time.monotonic() + budget
    while inst is not None:
        if time.monotonic() >= deadline:
            break
        base_url = inst["base_url"]
        try:
            client = _probe_and_build(inst)
            _record_success(base_url)
            return client, inst
        except ComfyUIError as exc:
            # 保留每个实例的具体失败原因：只报「所有实例均不可用」时，
            # 隧道关闭 / 403 授权页 / 探测超时三种故障无法区分（见 _describe_probe_failure）。
            failures.append(_describe_probe_failure(base_url, exc))
            _record_failure(base_url)
            tried.append(base_url)
            remaining = [
                i for i in enabled_instances()
                if i["base_url"] not in tried and not is_circuit_open(i["base_url"])
            ]
            if not remaining:
                remaining = [i for i in enabled_instances() if i["base_url"] not in tried]
            inst = _pick_among(remaining)
    detail = "；".join(failures) if failures else "没有可尝试的启用实例"
    raise ComfyUIError(
        "comfy_unreachable",
        f"所有 ComfyUI 实例均不可用（已尝试 {len(tried)} 个，"
        f"故障转移预算 {budget:.0f}s 已耗尽）。逐个实例诊断：{detail}",
    )


def acquire_client_by_load(preferred: dict | None = None, exclude: list[str] | None = None) -> tuple[ComfyUIClient, dict]:
    """按实时负载获取客户端：优先 preferred（或 least-connections 选择），
    探测失败时按权重尝试其余启用实例，全部失败或超出预算抛 comfy_unreachable。
    探测结果同步更新健康状态。
    exclude 为要排除的 base_url 列表（任务级故障转移重试时使用）。"""
    inst = preferred if preferred else pick_instance_by_load(exclude=exclude)
    return _failover_acquire(inst, exclude)


def acquire_client(preferred: dict | None = None) -> tuple[ComfyUIClient, dict]:
    """获取可用实例的客户端：优先 preferred（或加权轮询选择），
    探测失败时按权重尝试其余启用实例，全部失败或超出预算抛 comfy_unreachable。
    探测结果同步更新健康状态（成功重置计数，失败累计计数）。"""
    inst = preferred if preferred else pick_instance()
    return _failover_acquire(inst, None)
