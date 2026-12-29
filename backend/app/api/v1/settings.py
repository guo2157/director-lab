"""设置管理接口：API.md §11 字段级契约。
- GET/PUT /api/settings：全局配置读写，密钥掩码
- POST test-comfyui/test-llm：连通性测试
- GET/PUT /api/settings/comfyui-instances：多 ComfyUI 实例配置（加权负载均衡）
- POST comfyui-instances/test：逐实例连通性测试
- POST clear-upload-cache：清理上传缓存
- GET /api/health：健康状态
"""
import time
import os
import shutil
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from app.core.config import get_settings, save_runtime_settings
from app.core.database import get_db, engine
from app.services import errors
from app.integrations import comfyui_pool
import httpx

router = APIRouter(prefix="/api/settings", tags=["settings"])

_last_cache_clear: dict | None = None
_last_cache_clear_time: float = 0


def _mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "*" * len(key)
    return key[:4] + "*" * (len(key) - 8) + key[-4:]


def _derive_provider(base_url: str) -> str:
    """根据 base_url 推导提供商（兼容旧配置未持久化 llm_provider 时的回显）。"""
    u = (base_url or "").lower()
    if not u:
        return ""
    if "deepseek" in u:
        return "deepseek"
    if "openai" in u:
        return "openai"
    if "dashscope" in u or "aliyun" in u:
        return "qwen"
    if "11434" in u or "ollama" in u:
        return "ollama"
    return "custom"


def _parse_llm_instances(s) -> list[dict]:
    """解析 llm_instances_json（多 LLM 实例配置），失败返回空列表。"""
    import json
    raw = getattr(s, "llm_instances_json", "") or ""
    if not raw.strip():
        return []
    try:
        items = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(items, list):
        return []
    return [i for i in items if isinstance(i, dict)]


def _normalize_base_url(url: str | None) -> str:
    """base_url 规范化：去尾部斜杠、scheme 与 host 转小写（FX8）。"""
    from urllib.parse import urlsplit

    raw = (url or "").strip().rstrip("/")
    if not raw:
        return ""
    parts = urlsplit(raw)
    if not parts.scheme or not parts.netloc:
        return raw.lower()
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{parts.path.rstrip('/')}"


def _is_masked_key(value) -> bool:
    """掩码值（前端回显的 ****）不能当真实 Key 使用。"""
    return isinstance(value, str) and "*" in value


def _saved_key_for_base_url(s, base_url: str) -> str | None:
    """只有目标地址与已保存地址一致时，才把已保存的 Key 发出去（FX8）。

    否则任何人传入 base_url=https://攻击者服务器 就能把 Key 发到自己的服务器上
    （部署在公网端口且没有鉴权时尤其危险）。
    """
    target = _normalize_base_url(base_url)
    if not target:
        return None
    if target == _normalize_base_url(getattr(s, "llm_base_url", "")):
        return getattr(s, "llm_api_key", "") or None
    for inst in _parse_llm_instances(s):
        if target == _normalize_base_url(inst.get("base_url")):
            key = inst.get("api_key") or ""
            if key and not _is_masked_key(key):
                return key
            # 实例回显的是掩码：回退到单实例已保存密钥
            return getattr(s, "llm_api_key", "") or None
    return None


def _resolve_probe_api_key(s, base_url: str, requested) -> tuple[str | None, bool]:
    """决定「测试连接 / 取模型列表」携带哪个 Key。

    返回 (api_key, used_saved)。请求里显式给了非掩码 Key 就用它；否则只有目标地址
    等于已保存地址（或某个实例地址）时才带已保存 Key；其余情况一律不带 Authorization，
    对方返回 401 时提示用户填写该地址的 Key。
    """
    if isinstance(requested, str) and requested.strip() and not _is_masked_key(requested):
        return requested.strip(), False
    saved = _saved_key_for_base_url(s, base_url)
    return saved, bool(saved)


def _llm_instances_to_list(s) -> list[dict]:
    """多 LLM 实例配置回显：api_key 掩码 + api_key_set 标志。"""
    result = []
    for inst in _parse_llm_instances(s):
        key = inst.get("api_key") or ""
        result.append({
            "id": inst.get("id") or "",
            "name": inst.get("name") or "",
            "provider": inst.get("provider") or "",
            "base_url": inst.get("base_url") or "",
            "api_key": _mask_key(key),
            "api_key_set": bool(key),
            "model": inst.get("model") or "",
            "enabled": bool(inst.get("enabled")),
        })
    return result


def _settings_to_dict(s) -> dict:
    return {
        "llm_instances": _llm_instances_to_list(s),
        "comfyui_base_url": s.comfyui_base_url,
        "comfyui_timeout_seconds": s.comfyui_timeout_seconds,
        "comfyui_job_timeout_seconds": s.comfyui_job_timeout_seconds,
        "llm_provider": s.llm_provider or _derive_provider(s.llm_base_url),
        "llm_base_url": s.llm_base_url,
        "llm_api_key": _mask_key(s.llm_api_key),
        "llm_api_key_set": bool(s.llm_api_key),
        "llm_model": s.llm_model,
        "llm_timeout_seconds": s.llm_timeout_seconds,
        # 解析相关预算：max_tokens 与思考链开关、单批集数，前端设置页可直接看到并调
        "llm_max_tokens": s.llm_max_tokens,
        "llm_disable_thinking": s.llm_disable_thinking,
        "max_episodes_per_batch": s.max_episodes_per_batch,
        "llm_parse_max_tokens": s.llm_parse_max_tokens,
        "llm_parse_hard_max_tokens": s.llm_parse_hard_max_tokens,
        "llm_parse_retry_limit": s.llm_parse_retry_limit,
        "llm_parse_concurrency": s.llm_parse_concurrency,
        "agent_first_batch_auto": s.agent_first_batch_auto,
        "script_evaluation_enabled": s.script_evaluation_enabled,
        "worker_shutdown_grace_seconds": s.worker_shutdown_grace_seconds,
        "render_concurrency": s.render_concurrency,
        "worker_poll_interval_seconds": s.worker_poll_interval_seconds,
        "job_max_attempts": s.job_max_attempts,
        "consistency_pass_threshold": s.consistency_pass_threshold,
        "consistency_review_threshold": s.consistency_review_threshold,
        "agent_media_chat_enabled": s.agent_media_chat_enabled,
        "agent_talking_chat_enabled": s.agent_talking_chat_enabled,
        "agent_singing_chat_enabled": s.agent_singing_chat_enabled,
        "music_tool_enabled": s.music_tool_enabled,
        "mv_tool_enabled": s.mv_tool_enabled,
        "default_concurrency": s.render_concurrency,
    }


@router.get("")
def get_settings_api() -> dict:
    s = get_settings()
    return _settings_to_dict(s)


@router.put("")
def update_settings_api(payload: dict) -> dict:
    s = get_settings()
    # 真实写入 Settings 对象并持久化到 data/runtime_settings.json（重启后保留）
    updatable = [
        "comfyui_base_url", "comfyui_timeout_seconds", "comfyui_job_timeout_seconds",
        "llm_provider", "llm_base_url", "llm_model", "llm_timeout_seconds",
        # 解析预算三件套：此前不在白名单里，前端传了会被静默丢弃（表现为「改了没用」）
        "llm_max_tokens", "llm_disable_thinking", "max_episodes_per_batch",
        "llm_parse_max_tokens", "llm_parse_hard_max_tokens",
        "llm_parse_retry_limit", "llm_parse_concurrency", "agent_first_batch_auto",
        "script_evaluation_enabled",
        "worker_shutdown_grace_seconds",
        "job_max_attempts", "consistency_pass_threshold", "consistency_review_threshold",
        "agent_media_chat_enabled",
        "agent_talking_chat_enabled",
        "agent_singing_chat_enabled",
        "music_tool_enabled",
        "mv_tool_enabled",
    ]
    for key in updatable:
        if key in payload:
            setattr(
                s,
                key,
                bool(payload[key])
                if key in ("agent_media_chat_enabled", "agent_talking_chat_enabled",
                           "agent_singing_chat_enabled", "music_tool_enabled", "mv_tool_enabled")
                else payload[key],
            )
    if "llm_api_key" in payload:
        if payload["llm_api_key"] == "":
            s.llm_api_key = ""
        elif payload["llm_api_key"] and not str(payload["llm_api_key"]).startswith("*"):
            s.llm_api_key = str(payload["llm_api_key"])
    # 多 LLM 实例配置（卡片式）：同一时刻仅一个启用，保存时同步到单实例 llm_* 字段
    if "llm_instances" in payload:
        import json as _json
        items = payload.get("llm_instances")
        if not isinstance(items, list):
            items = []
        old_instances = _parse_llm_instances(s)
        cleaned = []
        for idx, inst in enumerate(items):
            if not isinstance(inst, dict):
                continue
            key = inst.get("api_key") or ""
            if "*" in str(key):
                # 掩码回显（前4位+星号+后4位，不以星号开头）：按 id 保留已保存的真实密钥
                old = next(
                    (o for o in old_instances if inst.get("id") and o.get("id") == inst.get("id")),
                    None,
                )
                key = (old or {}).get("api_key") or ""
            cleaned.append({
                "id": str(inst.get("id") or f"llm-{int(time.time() * 1000)}-{idx}"),
                "name": str(inst.get("name") or ""),
                "provider": str(inst.get("provider") or ""),
                "base_url": str(inst.get("base_url") or ""),
                "api_key": key,
                "model": str(inst.get("model") or ""),
                "enabled": bool(inst.get("enabled")),
            })
        # 同一时刻仅允许一个启用：保留第一个 enabled，其余强制关闭
        enabled_seen = False
        for inst in cleaned:
            if inst["enabled"] and not enabled_seen:
                enabled_seen = True
            else:
                inst["enabled"] = False
        s.llm_instances_json = _json.dumps(cleaned, ensure_ascii=False)
        # 同步启用实例到单实例 llm_* 字段，保证旧读取路径与前后端一致
        active = next((i for i in cleaned if i["enabled"]), None)
        if active is not None:
            s.llm_provider = active["provider"] or _derive_provider(active["base_url"])
            s.llm_base_url = active["base_url"]
            if active["api_key"]:
                s.llm_api_key = active["api_key"]
            s.llm_model = active["model"]
    save_runtime_settings(s)
    return _settings_to_dict(s)


@router.post("/test-comfyui")
async def test_comfyui(payload: dict = None) -> dict:
    s = get_settings()
    # 优先使用请求中的 base_url；否则从实例池取第一个启用实例；最后回退单实例配置
    requested = (payload or {}).get("base_url")
    if requested:
        base_url = requested
    else:
        pool = comfyui_pool.enabled_instances()
        base_url = pool[0]["base_url"] if pool else s.comfyui_base_url
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(f"{base_url.rstrip('/')}/system_stats")
            resp.raise_for_status()
            return {"ok": True, "latency_ms": int(resp.elapsed.total_seconds() * 1000)}
    except httpx.ConnectError:
        raise errors.AppError("connection_refused", "ComfyUI 连接被拒绝", 502, reason="connection_refused")
    except httpx.TimeoutException:
        raise errors.AppError("timeout", "ComfyUI 连接超时", 504, reason="timeout")
    except Exception as e:
        raise errors.AppError("invalid_response", f"ComfyUI 响应异常: {e}", 502, reason="invalid_response")


@router.post("/test-llm")
async def test_llm(payload: dict = None) -> dict:
    s = get_settings()
    base_url = (payload or {}).get("base_url", s.llm_base_url)
    model = (payload or {}).get("model", s.llm_model)
    # FX8：不再无条件带已保存的 Key——只有目标地址与已保存地址一致时才带
    api_key, _used_saved = _resolve_probe_api_key(
        s, base_url, (payload or {}).get("api_key")
    )
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{base_url.rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
                json={"model": model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 5},
            )
            resp.raise_for_status()
            data = resp.json()
            content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
            return {"ok": True, "latency_ms": int(resp.elapsed.total_seconds() * 1000), "echo": content}
    except httpx.ConnectError:
        raise errors.AppError("connection_refused", "语言模型连接被拒绝", 502, reason="connection_refused")
    except httpx.TimeoutException:
        raise errors.AppError("timeout", "语言模型连接超时", 504, reason="timeout")
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 401:
            if not api_key:
                raise errors.AppError(
                    "unauthorized", "请填写该地址的 API Key", 401, reason="unauthorized"
                )
            raise errors.AppError("unauthorized", "API Key 无效", 401, reason="unauthorized")
        raise errors.AppError("invalid_response", f"语言模型响应异常: {e}", 502, reason="invalid_response")
    except Exception as e:
        raise errors.AppError("invalid_response", f"语言模型响应异常: {e}", 502, reason="invalid_response")


@router.post("/llm-models")
async def list_llm_models(payload: dict = None) -> dict:
    """查询语言模型列表（OpenAI 兼容 /models 接口），供前端模型名称下拉选择。"""
    s = get_settings()
    base_url = (payload or {}).get("base_url", s.llm_base_url)
    # FX8：只有目标地址与已保存地址一致时才带已保存的 Key
    api_key, _used_saved = _resolve_probe_api_key(
        s, base_url, (payload or {}).get("api_key")
    )
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(
                f"{base_url.rstrip('/')}/models",
                headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
            )
            resp.raise_for_status()
            data = resp.json()
            items = data.get("data", [])
            models = sorted(
                [str(m.get("id")) for m in items if m.get("id")],
            )
            return {"ok": True, "models": models}
    except httpx.ConnectError:
        raise errors.AppError("connection_refused", "语言模型连接被拒绝", 502, reason="connection_refused")
    except httpx.TimeoutException:
        raise errors.AppError("timeout", "语言模型连接超时", 504, reason="timeout")
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 401:
            raise errors.AppError("unauthorized", "API Key 无效", 401, reason="unauthorized")
        raise errors.AppError("invalid_response", f"语言模型响应异常: {e}", 502, reason="invalid_response")
    except Exception as e:
        raise errors.AppError("invalid_response", f"语言模型响应异常: {e}", 502, reason="invalid_response")


# --- ComfyUI 实例池（多实例加权负载均衡，替代原三方通道） ---
@router.get("/comfyui-instances")
def list_comfyui_instances() -> list[dict]:
    return comfyui_pool.list_instances()


@router.get("/comfyui-instances/status")
def comfyui_instances_status() -> list[dict]:
    """实例监控面板（D-23）：健康摘要 + 实时系统状态（显存/队列深度/在线状态）。"""
    from app.integrations.comfyui import ComfyUIClient, ComfyUIError

    result = []
    for inst in comfyui_pool.list_instances():
        url = inst["base_url"]
        entry = {
            "base_url": url,
            "weight": inst["weight"],
            "enabled": inst["enabled"],
            "online": False,
            "system_stats": None,
            "queue_pending": None,
            "queue_running": None,
        }
        if inst["enabled"]:
            try:
                client = ComfyUIClient(base_url=url, timeout=5.0)
                stats = client.test_connection()
                entry["online"] = True
                entry["system_stats"] = {
                    "system": stats.get("system", {}),
                    "devices": [
                        {
                            "name": d.get("name"),
                            "type": d.get("type"),
                            "vram_total": d.get("vram_total"),
                            "vram_free": d.get("vram_free"),
                        }
                        for d in stats.get("devices", [])
                    ],
                }
                queue = client.get_queue()
                entry["queue_pending"] = len(queue.get("queue_pending", []))
                entry["queue_running"] = len(queue.get("queue_running", []))
            except (ComfyUIError, Exception):
                pass
        result.append(entry)
    # 合并健康熔断状态
    health = {h["base_url"]: h for h in comfyui_pool.get_health_summary()}
    for entry in result:
        h = health.get(entry["base_url"])
        if h:
            entry["fail_count"] = h["fail_count"]
            entry["circuit_open"] = h["circuit_open"]
    return result


@router.put("/comfyui-instances")
def update_comfyui_instances(instances: list[dict]) -> list[dict]:
    return comfyui_pool.set_instances(instances)


@router.post("/comfyui-instances/test")
async def test_comfyui_instances() -> dict:
    """逐实例测试连通性，返回每个实例的测试结果。"""
    results: list[dict] = []
    for inst in comfyui_pool.list_instances():
        item = {"base_url": inst["base_url"], "enabled": inst["enabled"], "weight": inst["weight"]}
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(f"{inst['base_url'].rstrip('/')}/system_stats")
                resp.raise_for_status()
                item.update({"ok": True, "latency_ms": int(resp.elapsed.total_seconds() * 1000)})
        except httpx.ConnectError:
            item.update({"ok": False, "reason": "connection_refused", "message": "连接被拒绝"})
        except httpx.TimeoutException:
            item.update({"ok": False, "reason": "timeout", "message": "连接超时"})
        except Exception as e:
            item.update({"ok": False, "reason": "invalid_response", "message": f"响应异常: {e}"})
        results.append(item)
    return {"ok": all(r.get("ok") for r in results) if results else False, "instances": results}


@router.post("/clear-upload-cache")
def clear_upload_cache() -> dict:
    global _last_cache_clear, _last_cache_clear_time
    now = time.time()
    if _last_cache_clear and (now - _last_cache_clear_time) < 60:
        result = dict(_last_cache_clear)
        result["cached"] = True
        return result

    s = get_settings()
    media_dir = Path(s.media_dir)
    freed = 0
    removed = 0
    skipped = 0
    if media_dir.exists():
        for f in media_dir.iterdir():
            if f.is_file() and f.suffix in (".tmp", ".upload"):
                try:
                    size = f.stat().st_size
                    f.unlink()
                    freed += size
                    removed += 1
                except OSError:
                    skipped += 1
    result = {"freed_bytes": freed, "removed_files": removed, "skipped_in_use": skipped}
    _last_cache_clear = dict(result)
    _last_cache_clear_time = now
    return result


import threading
_backup_lock = threading.Lock()


@router.get("/prompts")
def list_prompts_endpoint() -> list[dict]:
    """列出全部提示词（D-15）：名称、是否已外置、内容哈希。"""
    from app.services import prompt_store
    return prompt_store.list_prompts()


@router.get("/prompts/{name}")
def get_prompt_endpoint(name: str) -> dict:
    """读取提示词当前内容（外置文件优先，缺失回退内置默认值）。"""
    from app.services import prompt_store
    try:
        content = prompt_store.get_prompt(name)
    except FileNotFoundError:
        raise errors.AppError("not_found", f"提示词不存在: {name}", 404)
    return {"name": name, "content": content}


@router.put("/prompts/{name}")
def write_prompt_endpoint(name: str, payload: dict) -> dict:
    """写入提示词（保存即生效，无需重启）；写入前自动备份当前版本。"""
    from app.services import prompt_store
    content = payload.get("content")
    if not isinstance(content, str) or not content.strip():
        raise errors.AppError("invalid_request", "content 必须为非空字符串", 400)
    try:
        return prompt_store.write_prompt(name, content)
    except FileNotFoundError:
        raise errors.AppError("not_found", f"提示词不存在: {name}", 404)
    except ValueError as e:
        raise errors.AppError("invalid_request", str(e), 400)


@router.post("/prompts/{name}/reset")
def reset_prompt_endpoint(name: str) -> dict:
    """重置提示词为内置默认值（删除外置文件）。"""
    from app.services import prompt_store
    try:
        return prompt_store.reset_prompt(name)
    except FileNotFoundError:
        raise errors.AppError("not_found", f"提示词不存在: {name}", 404)


@router.post("/backup", status_code=202)
def backup_settings() -> dict:
    """手动触发一次备份（API.md §11）：备份数据库到 data/backups/。
    并发触发时若已有备份任务在跑，返回 409 invalid_state_transition。
    """
    if not _backup_lock.acquire(blocking=False):
        raise errors.AppError("invalid_state_transition", "已有备份任务在执行中", 409)
    try:
        import hashlib
        s = get_settings()
        backup_dir = Path(s.data_dir) / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        db_path = Path(s.database_url.split("///", 1)[1])
        db_backup = backup_dir / f"director_lab_{ts}.db"
        # sqlite3 backup API 在线一致性快照：自动合并 WAL 内容，不复制 -wal/-shm
        # （避免多连接场景下复制 WAL/SHM 导致的 inode 竞态与数据可见性问题）
        import sqlite3
        src = sqlite3.connect(str(db_path))
        try:
            dst = sqlite3.connect(str(db_backup))
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        size = db_backup.stat().st_size if db_backup.exists() else 0
        checksum = ""
        if db_backup.exists():
            h = hashlib.sha256()
            with open(db_backup, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            checksum = f"sha256:{h.hexdigest()}"
        result = {
            "file_path": str(db_backup),
            "size_bytes": size,
            "checksum": checksum,
        }
        return {
            "id": f"job_backup_{ts}",
            "job_type": "backup",
            "status": "succeeded",
            "result": result,
        }
    finally:
        _backup_lock.release()


# --- Health (separate prefix) ---
health_router = APIRouter(prefix="/api", tags=["health"])


@health_router.get("/health")
def health_check() -> dict:
    s = get_settings()
    db_ok = True
    try:
        from sqlalchemy import text
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception:
        db_ok = False

    comfyui_ok = True
    try:
        import httpx as _httpx
        from app.integrations.comfyui import ComfyUIError
        comfyui_instances_status = []
        for inst in comfyui_pool.list_instances():
            inst_ok = False
            inst_detail = None
            try:
                # 复用 ComfyUIClient.test_connection：它已校验响应确实是 ComfyUI
                # 的 system_stats（dict 且含 system 键）。2026-12-15 实测：
                # CloudStudio / Colab 隧道过期后反代返回 HTTP 200 + 平台登录页 HTML，
                # 只看 raise_for_status 会让 health 假报 comfyui: ok，而任务
                # 全部停在 queued 零进展（ep1 12 镜 / ep3 13 镜实测 20 分钟不动）。
                from app.integrations.comfyui import ComfyUIClient
                ComfyUIClient(base_url=inst["base_url"], timeout=5).test_connection()
                inst_ok = True
            except Exception as exc:  # noqa: BLE001
                # 保留具体原因：只报 unreachable 时，「隧道域名已注销 / 403 授权页 /
                # 实例过载超时」三种故障在健康检查里无法区分，必须逐个 curl 才知道。
                # 复用实例池的归类逻辑，保证 health 与任务失败信息同一口径。
                inst_detail = comfyui_pool._describe_probe_failure(
                    inst["base_url"], ComfyUIError("comfy_unreachable", f"{type(exc).__name__}: {exc}")
                )
            entry = {
                "base_url": inst["base_url"],
                "enabled": inst["enabled"],
                "weight": inst["weight"],
                "status": "ok" if inst_ok else "unreachable",
            }
            if inst_detail:
                entry["detail"] = inst_detail
            comfyui_instances_status.append(entry)
        comfyui_ok = any(i["status"] == "ok" for i in comfyui_instances_status)
    except Exception:
        comfyui_ok = False
        comfyui_instances_status = []

    disk_ok = True
    try:
        usage = shutil.disk_usage("/")
        disk_percent = (usage.free / usage.total) * 100
        disk_ok = disk_percent > 5
    except Exception:
        disk_ok = True

    # worker 真实状态：读调度进程写下的心跳文件，而不是硬编码 "ok"。
    #
    # 历史问题：这里曾固定返回 "ok"，worker 未启动时任务会一直停在 queued，
    # 而健康检查依然报 healthy，用户和前端都无从判断「后端没在消费任务」。
    # 判定标准：心跳文件存在且距今不超过 worker_heartbeat_stale_seconds。
    worker_status = "unknown"
    worker_last_beat = None
    agent_resume_last_beat = None
    try:
        from app.services.agent_heartbeat import read_heartbeat_file
        from app.worker.scheduler import heartbeat_path

        hb = heartbeat_path()
        if hb.exists():
            beats = read_heartbeat_file(hb)
            beat = beats.get("worker")
            worker_last_beat = beat
            agent_resume_last_beat = beats.get("agent_resume")
            stale_after = float(getattr(s, "worker_heartbeat_stale_seconds", 120.0) or 120.0)
            if beat is None:
                worker_status = "unknown"
            else:
                worker_status = "ok" if (time.time() - beat) <= stale_after else "stale"
        else:
            worker_status = "not_running"
    except Exception:
        worker_status = "unknown"

    # 数据库不可用视为 down；其余任一依赖异常为 degraded（API.md：healthy/degraded/down 三态）
    # worker 不是 down 的依据：它不参与 API 可用性，只影响任务消费，故仅降级。
    if not db_ok:
        status = "down"
    elif all([comfyui_ok, disk_ok, worker_status == "ok"]):
        status = "healthy"
    else:
        status = "degraded"
    return {
        "status": status,
        "database": "ok" if db_ok else "error",
        "comfyui": "ok" if comfyui_ok else "unreachable",
        "comfyui_instances": comfyui_instances_status,
        "worker": worker_status,
        "worker_last_beat": worker_last_beat,
        "agent_resume_last_beat": agent_resume_last_beat,
        "disk": "ok" if disk_ok else "low",
    }
