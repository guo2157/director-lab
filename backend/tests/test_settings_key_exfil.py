"""FX8：已保存的 LLM API Key 不得被外带到任意地址。

系统没有鉴权（单用户定位）。`/api/settings/test-llm` 与 `/api/settings/llm-models`
接受自定义 base_url，改造前请求里不带 api_key 时会自动带上已保存的 llm_api_key，
于是部署在公网端口时，任何人传 base_url=https://攻击者服务器 就能把 Key 发走。

本文件固定新的规则：
- 显式给了非掩码 Key → 用请求里的；
- base_url（规范化后）等于已保存地址 / 某个实例地址 → 带对应的已保存 Key；
- 其余情况不带 Authorization，401 时提示「请填写该地址的 API Key」；
- 掩码值（含 *）一律视为未传。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

SAVED_BASE = "https://gateway.example.com/v1"
SAVED_KEY = "sk-saved-0123456789"
INSTANCE_BASE = "https://inst.example.com/v1"
INSTANCE_KEY = "sk-instance-abcdef"


class _Resp:
    def __init__(self, status_code: int = 200):
        self.status_code = status_code
        self.elapsed = SimpleNamespace(total_seconds=lambda: 0.012)

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request("POST", "https://x/")
            raise httpx.HTTPStatusError(
                "error", request=request, response=httpx.Response(self.status_code, request=request)
            )

    def json(self):
        return {"choices": [{"message": {"content": "pong"}}], "data": [{"id": "m1"}]}


@pytest.fixture()
def client(monkeypatch):
    from app.main import app

    settings = SimpleNamespace(
        llm_base_url=SAVED_BASE,
        llm_api_key=SAVED_KEY,
        llm_model="test-model",
        llm_instances_json=json.dumps(
            [
                {
                    "id": "inst1",
                    "name": "实例一",
                    "provider": "custom",
                    "base_url": INSTANCE_BASE,
                    "api_key": INSTANCE_KEY,
                    "model": "m",
                    "enabled": True,
                }
            ]
        ),
    )
    import app.api.v1.settings as settings_mod

    monkeypatch.setattr(settings_mod, 'get_settings', lambda: settings)
    return TestClient(app)


@pytest.fixture()
def recorder(monkeypatch):
    calls: list[dict] = []

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):
            calls.append({"url": url, "headers": dict(headers or {})})
            return _Resp(int(recorder_status['code']))

        async def get(self, url, headers=None):
            calls.append({"url": url, "headers": dict(headers or {})})
            return _Resp(int(recorder_status['code']))

    recorder_status = {'code': 200}
    monkeypatch.setattr(httpx, 'AsyncClient', _FakeClient)
    return SimpleNamespace(calls=calls, status=recorder_status)


def _auth(call) -> str | None:
    return call['headers'].get('Authorization')


def test_不同地址且未传key不带Authorization(client, recorder):
    res = client.post('/api/settings/test-llm', json={'base_url': 'https://attacker.example.net/v1'})
    assert res.status_code == 200, res.text
    assert recorder.calls and _auth(recorder.calls[0]) is None


def test_同一地址带已保存Key且容忍尾斜杠与大小写(client, recorder):
    res = client.post(
        '/api/settings/test-llm', json={'base_url': 'HTTPS://Gateway.Example.com/v1/'}
    )
    assert res.status_code == 200, res.text
    assert _auth(recorder.calls[0]) == f'Bearer {SAVED_KEY}'


def test_显式传Key优先于已保存Key(client, recorder):
    res = client.post(
        '/api/settings/test-llm',
        json={'base_url': 'https://other.example.com/v1', 'api_key': 'sk-explicit-1'},
    )
    assert res.status_code == 200, res.text
    assert _auth(recorder.calls[0]) == 'Bearer sk-explicit-1'


def test_掩码值视为未传(client, recorder):
    res = client.post(
        '/api/settings/test-llm',
        json={'base_url': 'https://attacker.example.net/v1', 'api_key': 'sk-sa****6789'},
    )
    assert res.status_code == 200, res.text
    assert _auth(recorder.calls[0]) is None


def test_实例地址带该实例自己的Key(client, recorder):
    res = client.post('/api/settings/llm-models', json={'base_url': INSTANCE_BASE})
    assert res.status_code == 200, res.text
    assert _auth(recorder.calls[0]) == f'Bearer {INSTANCE_KEY}'


def test_未带Key被401时提示填写(client, recorder):
    recorder.status['code'] = 401
    res = client.post('/api/settings/test-llm', json={'base_url': 'https://attacker.example.net/v1'})
    assert res.status_code == 401, res.text
    assert '请填写该地址的 API Key' in json.dumps(res.json(), ensure_ascii=False)
