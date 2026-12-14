"""故障转移诊断信息回归：comfy_unreachable 必须保留每个实例的具体失败原因。

背景（2026-12-14）：`_failover_acquire` 曾用裸 `except ComfyUIError` 丢弃单实例
异常，最终只抛「所有 ComfyUI 实例均不可用」。于是三种完全不同的故障在用户和
日志里长得一模一样：

- 隧道域名已注销（`Name or service not known`）
- 隧道返回 403 授权页（`HTTP 403`）
- 实例过载导致探测超时（`comfy_timeout`）

排查时必须手工逐个实例 curl 才能分辨，任务侧只看到一句笼统的「不可达」。
本文件锁住「诊断串必须带实例地址 + 归类原因 + 原始 code」这一契约。
"""
from __future__ import annotations

import pytest

from app.integrations import comfyui_pool
from app.integrations.comfyui import ComfyUIError


def _inst(url: str) -> dict:
    return {"base_url": url, "weight": 1, "enabled": True}


def _patch_pool(monkeypatch, instances: list[dict]) -> None:
    """把实例池收敛到给定列表，并让熔断/负载探测不干扰。"""
    monkeypatch.setattr(comfyui_pool, "enabled_instances", lambda: list(instances))
    monkeypatch.setattr(comfyui_pool, "is_circuit_open", lambda url: False)
    monkeypatch.setattr(comfyui_pool, "_record_failure", lambda url: None)
    monkeypatch.setattr(comfyui_pool, "_record_success", lambda url: None)
    monkeypatch.setattr(comfyui_pool, "failover_budget_seconds", lambda: 5.0)


def test_failover_reports_per_instance_dns_failure(monkeypatch):
    """DNS 解析失败要归类为「域名无法解析」，不能只说「均不可用」。"""
    url = "https://dead-tunnel.trycloudflare.com/"
    _patch_pool(monkeypatch, [_inst(url)])

    def _boom(_inst):
        raise ComfyUIError(
            "comfy_unreachable",
            "连接失败: [Errno -2] Name or service not known",
        )

    monkeypatch.setattr(comfyui_pool, "_probe_and_build", _boom)

    with pytest.raises(ComfyUIError) as ei:
        comfyui_pool.acquire_client_by_load()

    assert ei.value.code == "comfy_unreachable"
    msg = ei.value.message
    # 必须带上实例地址，否则多实例时无法定位是哪一个坏了
    assert url in msg
    assert "域名无法解析" in msg
    # 原始错误也要保留，便于二次排查
    assert "Name or service not known" in msg


def test_failover_reports_auth_page(monkeypatch):
    """403 授权页要与「连不上」区分开（隧道失效而非网络不通）。"""
    url = "https://cloudstudio.example/"
    _patch_pool(monkeypatch, [_inst(url)])
    monkeypatch.setattr(
        comfyui_pool,
        "_probe_and_build",
        lambda _i: (_ for _ in ()).throw(
            ComfyUIError("comfy_execution_error", "HTTP 403: <html>login</html>")
        ),
    )

    with pytest.raises(ComfyUIError) as ei:
        comfyui_pool.acquire_client_by_load()

    assert "返回授权页" in ei.value.message
    assert url in ei.value.message


def test_failover_reports_timeout(monkeypatch):
    """探测超时归为过载/网络不通，而不是「域名不存在」。"""
    url = "http://10.0.0.9:8188/"
    _patch_pool(monkeypatch, [_inst(url)])
    monkeypatch.setattr(
        comfyui_pool,
        "_probe_and_build",
        lambda _i: (_ for _ in ()).throw(ComfyUIError("comfy_timeout", "请求超时: read timeout")),
    )

    with pytest.raises(ComfyUIError) as ei:
        comfyui_pool.acquire_client_by_load()

    assert "探测超时" in ei.value.message


def test_failover_accumulates_all_instances(monkeypatch):
    """多实例时每条诊断都要出现，不能只留最后一条。"""
    a, b = "http://a:8188/", "http://b:8188/"
    _patch_pool(monkeypatch, [_inst(a), _inst(b)])

    def _boom(inst):
        if inst["base_url"] == a:
            raise ComfyUIError("comfy_unreachable", "连接失败: [Errno -2] Name or service not known")
        raise ComfyUIError("comfy_timeout", "请求超时: read timeout")

    monkeypatch.setattr(comfyui_pool, "_probe_and_build", _boom)

    with pytest.raises(ComfyUIError) as ei:
        comfyui_pool.acquire_client_by_load()

    msg = ei.value.message
    assert a in msg and b in msg
    assert "域名无法解析" in msg and "探测超时" in msg
    # 预算内两个实例都应被尝试
    assert "已尝试 2 个" in msg


def test_failover_no_enabled_instances(monkeypatch):
    """零实例时给出明确提示，而不是空诊断串。"""
    _patch_pool(monkeypatch, [])

    with pytest.raises(ComfyUIError) as ei:
        comfyui_pool.acquire_client_by_load()

    assert "没有可尝试的启用实例" in ei.value.message
