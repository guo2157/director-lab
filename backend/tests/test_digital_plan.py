"""Phase 3：文案 → 语义分镜计划（LLM 对齐 + 回退模板 + API 契约）。"""
from __future__ import annotations

import itertools

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.mv import digital_plan, storyboard


class FakeLLM:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def chat_json(self, system: str, user: str):
        self.calls.append((system, user))
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class BrokenLLM:
    def chat_json(self, system: str, user: str):
        raise RuntimeError("llm_unreachable")


SCRIPT = "今天我们来认识原子的基本结构。原子由原子核和核外电子组成。原子核很小却几乎集中了全部质量。"
DURATION = 18_000


def test_plan_messages_include_numbered_sentences():
    sentences = storyboard.split_script_sentences(SCRIPT)
    system, user = digital_plan.build_plan_messages(sentences, global_style="明亮科普")
    assert "不要输出任何时间" in system
    assert "1. " in user and "3. " in user and "明亮科普" in user


def test_plan_with_llm_aligns_sentences_to_ms():
    payload = {
        "global_visual_style": "明亮科普",
        "shots": [
            {"shot_type": "presenter", "script_text": "今天我们来认识原子的基本结构。", "visual_brief": "主播"},
            {
                "shot_type": "broll_image",
                "script_text": "原子由原子核和核外电子组成。",
                "visual_brief": "原子结构示意图",
                "asset_requests": [
                    {"asset_type": "illustration", "name": "原子结构", "description": "无文字"}
                ],
            },
            {"shot_type": "presenter", "script_text": "原子核很小却几乎集中了全部质量。", "visual_brief": "主播收尾"},
        ],
    }
    plan = digital_plan.plan_storyboard(SCRIPT, DURATION, llm=FakeLLM(payload))
    assert plan["source"] == "llm"
    assert plan["timeline_source"] == "estimated"
    shots = plan["shots"]
    assert [s["shot_type"] for s in shots] == ["presenter", "broll_image", "presenter"]
    assert shots[0]["start_ms"] == 0 and shots[-1]["end_ms"] == DURATION
    assert shots[1]["asset_requests"][0]["name"] == "原子结构"
    # 时间连续覆盖整段音频，不重叠
    for prev, nxt in itertools.pairwise(shots):
        assert prev["end_ms"] <= nxt["start_ms"]
    assert storyboard.validate_shots(shots, DURATION) == shots


def test_plan_falls_back_when_llm_fails_or_mismatches():
    for llm in (BrokenLLM(), FakeLLM({"shots": [{"shot_type": "presenter", "script_text": "完全不是原文"}]}), FakeLLM({})):
        plan = digital_plan.plan_storyboard(SCRIPT, DURATION, llm=llm)
        assert plan["source"] == "fallback"
        shots = plan["shots"]
        assert shots and all(s["shot_type"] == "presenter" for s in shots)
        assert shots[0]["start_ms"] == 0 and shots[-1]["end_ms"] == DURATION
        assert digital_plan._norm("".join(s["script_text"] for s in shots)) == digital_plan._norm(SCRIPT)


def test_plan_without_llm_groups_long_script_into_presenter_shots():
    long_script = "。".join([f"第{i}句讲解内容比较长一些需要占时间" for i in range(1, 13)]) + "。"
    plan = digital_plan.plan_storyboard(long_script, 60_000, llm=None)
    assert plan["source"] == "fallback"
    shots = plan["shots"]
    assert len(shots) >= 2
    assert all(s["shot_type"] == "presenter" for s in shots)
    # 相邻连续、首尾对齐
    assert shots[0]["start_ms"] == 0 and shots[-1]["end_ms"] == 60_000
    for prev, nxt in itertools.pairwise(shots):
        assert prev["end_ms"] == nxt["start_ms"]


def test_plan_empty_input_returns_empty():
    plan = digital_plan.plan_storyboard("   ", 10_000, llm=None)
    assert plan["source"] == "empty" and plan["shots"] == []
    plan2 = digital_plan.plan_storyboard(SCRIPT, 0, llm=None)
    assert plan2["shots"] == []


def test_plan_merges_adjacent_same_type_shots():
    shots = [
        {"shot_type": "presenter", "start_ms": 0, "end_ms": 400, "script_text": "短", "caption_text": "短", "visual_brief": ""},
        {"shot_type": "presenter", "start_ms": 400, "end_ms": 4000, "script_text": "继续", "caption_text": "继续", "visual_brief": "主播"},
    ]
    merged = digital_plan._merge_shots(shots)
    assert len(merged) == 1
    assert merged[0]["end_ms"] == 4000
    assert merged[0]["script_text"] == "短继续"
    assert merged[0]["visual_brief"] == "主播"


def test_plan_endpoint_contract():
    from app.mv import api as mv_api

    app = FastAPI()
    app.include_router(mv_api.router)
    client = TestClient(app)

    resp = client.post(
        "/api/mv/digital/plan",
        json={"script_text": SCRIPT, "duration_ms": DURATION, "use_llm": False},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["source"] == "fallback"
    assert body["storyboard_version"] == 1
    assert body["shots"] and body["captions"]
    assert body["captions"][0]["source"] == "estimated"
    assert body["captions"][-1]["end_ms"] == DURATION

    too_long = client.post(
        "/api/mv/digital/plan",
        json={"script_text": "字" * 5001, "duration_ms": 5000, "use_llm": False},
    )
    assert too_long.status_code == 422
    empty = client.post("/api/mv/digital/plan", json={"script_text": "", "duration_ms": 5000})
    assert empty.status_code == 422
