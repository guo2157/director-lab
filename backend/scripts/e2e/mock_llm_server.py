"""E2E 专用 Mock LLM 服务（OpenAI 兼容 /chat/completions）。

用途：浏览器 E2E 不连真实模型，按系统提示词返回固定但结构合法的 JSON。
仅用于本地验收，不进入生产链路。
"""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8899


def _extract_payload(user_prompt: str) -> dict:
    start = user_prompt.find("{")
    if start < 0:
        return {}
    try:
        return json.loads(user_prompt[start:])
    except (ValueError, TypeError):
        return {}


def _incubation_reply(user_prompt: str) -> dict:
    payload = _extract_payload(user_prompt)
    logline = ((payload.get("bible_draft") or {}).get("logline") or {}).get("value")
    if not logline:
        return {
            "reply": "先给你三个方向，挑一个我就往下细化。",
            "mode": "directions",
            "directions": [
                {
                    "id": "dir_1",
                    "logline": "落魄调香师靠气味追查姐姐失踪真相",
                    "core_conflict": "记忆的可靠性与亲情的真相互相拉扯",
                    "protagonist": {"name": "林夏", "identity": "落魄调香师"},
                    "tone_tags": ["悬疑", "冷峻"],
                    "style_hints": ["雨夜霓虹"],
                },
                {
                    "id": "dir_2",
                    "logline": "失忆调香师在旧香方里拼回自己的过去",
                    "core_conflict": "找回记忆会毁掉现在的生活",
                    "protagonist": {"name": "林夏", "identity": "调香师"},
                    "tone_tags": ["悬疑", "治愈"],
                    "style_hints": ["暖色回忆"],
                },
                {
                    "id": "dir_3",
                    "logline": "调香师替死者留下最后一瓶气味",
                    "core_conflict": "职业伦理与私人情感的冲突",
                    "protagonist": {"name": "林夏", "identity": "气味修复师"},
                    "tone_tags": ["温情", "悬疑"],
                    "style_hints": ["旧城区"],
                },
            ],
            "bible_patch": {},
            "ask": {"field": "core_conflict", "question": "你更想要真相线还是情感线？"},
        }
    return {
        "reply": "我把你说的整理到设定卡了，看看有没有要改的。",
        "mode": "organize",
        "directions": [],
        "bible_patch": {
            "synopsis": "林夏在雾港追查姐姐失踪的线索。",
            "world": "常年落雨的雾港，气味是唯一的证据。",
            "tone": "冷峻悬疑，克制温情",
        },
        "ask": None,
    }


SCRIPT_RESPONSE = {
    "outline": "林夏在旧仓库找到姐姐留下的香水瓶，决定继续追查。",
    "synopsis": "林夏发现姐姐留下的香水瓶，线索指向码头。",
    "script": "场景一：旧仓库夜。林夏在货架深处找到一只香水瓶，瓶身刻着姐姐的名字。\n"
    "林夏：这不是她的常用瓶。\n"
    "场景二：码头。林夏跟着气味走到废弃仓门，门内传来脚步声。",
    "scenes": ["旧仓库", "码头"],
    "characters": ["林夏"],
    "props": ["香水瓶"],
    "events": [
        {
            "event_key": "ev_e2e_1",
            "event_type": "prop_acquired",
            "title": "找到香水瓶",
            "description": "林夏在旧仓库找到姐姐留下的香水瓶",
            "importance": 4,
            "involved_asset_names": ["香水瓶"],
        },
        {
            "event_key": "ev_e2e_2",
            "event_type": "plot_development",
            "title": "线索指向码头",
            "description": "气味把林夏带到码头废弃仓",
            "importance": 3,
            "involved_asset_names": [],
        },
    ],
    "plot_thread_updates": [
        {"title": "姐姐失踪", "action": "advance", "note": "出现新的气味线索"}
    ],
    "state_patch": {"props": {"香水瓶": {"holder": "林夏"}}},
    "self_check": {"identity_kept": True, "prop_state_kept": True, "notes": "mock"},
}

FACTS_RESPONSE = {
    "events": SCRIPT_RESPONSE["events"],
    "state_patch": SCRIPT_RESPONSE["state_patch"],
    "plot_thread_updates": SCRIPT_RESPONSE["plot_thread_updates"],
    "unknown_characters": [],
}

SUMMARY_RESPONSE = {
    "summary": "林夏确认了姐姐留下的香水瓶，并把线索推进到码头。",
    "character_changes": ["林夏从逃避转向主动追查"],
    "open_threads": ["姐姐失踪的真相", "码头废弃仓里的脚步声"],
    "directions": [
        {
            "id": "dir_next_1",
            "title": "码头的脚步声",
            "pitch": "林夏夜探废弃仓，撞见一个知道姐姐下落的人。",
            "links_to_threads": ["姐姐失踪的真相"],
            "risk": None,
        },
        {
            "id": "dir_next_2",
            "title": "被抹掉的气味",
            "pitch": "有人提前一步销毁了仓库里的气味证据。",
            "links_to_threads": ["码头废弃仓里的脚步声"],
            "risk": "需要新增一个对手角色",
        },
    ],
}


def _reply_for(system: str, user: str) -> dict:
    if "孵化" in system:
        return _incubation_reply(user)
    if "抽取" in system:
        return FACTS_RESPONSE
    if "导演" in system:
        return SUMMARY_RESPONSE
    return SCRIPT_RESPONSE


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b"{}"
        try:
            request = json.loads(body.decode("utf-8") or "{}")
        except ValueError:
            request = {}
        messages = request.get("messages") or []
        system = next((m.get("content") or "" for m in messages if m.get("role") == "system"), "")
        user = next((m.get("content") or "" for m in messages if m.get("role") == "user"), "")
        content = json.dumps(_reply_for(system, user), ensure_ascii=False)
        response = {
            "id": "mock-llm-1",
            "object": "chat.completion",
            "created": 0,
            "model": request.get("model") or "mock",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 100, "total_tokens": 200},
        }
        data = json.dumps(response, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args) -> None:  # 静默
        return


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"mock llm listening on http://127.0.0.1:{PORT}/v1", flush=True)
    server.serve_forever()
