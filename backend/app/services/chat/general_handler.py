"""通用领域的对话处理器（媒体对话 MC1b：把 chat() 的联网搜索分支搬进注册表）。

WebSearchHandler 对应改造前的 1.3.5 联网搜索分支，逻辑原样保留：
- 只有明确联网词才触发（chat.domain_router.is_web_search_request，P2）；
- 搜索失败/空结果如实反馈，不编造；
- 搜索成功/partial 交给 LLM 基于真实结果总结，总结失败降级返回来源列表。

处理器只产出 HandlerResult，助手消息的写入与提交由 chat() 统一负责。
"""
from __future__ import annotations

from app.services.chat.context import ChatContext, HandlerResult
from app.services.chat.domain_router import DOMAIN_GENERAL, is_web_search_request
from app.services.chat.handlers import registry


class WebSearchHandler:
    """原 1.3.5：明确联网词触发的真实联网搜索（SearchRun 状态机 + LLM 总结）。"""

    name = "general.web_search"
    domain = DOMAIN_GENERAL
    priority = 10

    def match(self, ctx: ChatContext) -> bool:
        return is_web_search_request(ctx.content)

    def handle(self, ctx: ChatContext) -> HandlerResult | None:
        from app.services.search_service import run_web_search

        search_record = run_web_search(
            ctx.db,
            ctx.content,
            session_id=ctx.session_id,
            project_id=ctx.project_id,
        )
        if search_record["status"] in ("failed", "empty"):
            # 搜索失败/空结果：如实反馈，不编造结果
            fail_reply = (
                f"联网搜索失败（{search_record.get('error') or '无有效结果'}）。"
                "您可以调整关键词后重试，或直接描述您想了解的内容。"
                if search_record["status"] == "failed"
                else f"搜索『{search_record['query']}』没有找到有效结果。"
                "建议调整关键词后重试，或直接描述您想了解的内容。"
            )
            return HandlerResult(
                fail_reply,
                {"route_action": "web_search", "search": search_record},
            )
        # 搜索成功/partial：组装真实搜索结果上下文，LLM 基于此总结
        from app.services.search_service import get_search_run_detail

        search_detail = get_search_run_detail(ctx.db, search_record["search_run_id"])
        result_lines = []
        for i, item in enumerate((search_detail or {}).get("results") or [], 1):
            content_part = (
                f" 正文摘要：{item.get('content')[:1500]}" if item.get("content") else ""
            )
            result_lines.append(
                f"{i}. {item['title']}（{item['domain']}，读取状态 {item['fetch_status']}）"
                f"\n   链接：{item['url']}"
                f"\n   摘要：{item['snippet'][:300]}{content_part}"
            )
        search_context = (
            f"以下是系统刚执行的真实联网搜索结果（关键词：{search_record['query']}，"
            f"引擎：{search_record['provider']}，{search_record['valid_result_count']} 条有效结果，"
            f"耗时 {search_record['duration_ms']}ms）。请只基于这些结果回答用户问题，"
            "重要事实保留来源链接，读取失败的来源不要引用其正文：\n\n" + "\n\n".join(result_lines)
        )
        from app.integrations.llm import LLMClient as _SearchLLMClient
        from app.services.prompt_store import get_prompt

        try:
            search_reply = _SearchLLMClient().chat_messages(
                [
                    {"role": "system", "content": get_prompt("director_system")},
                    {
                        "role": "user",
                        "content": f"{ctx.content}\n\n{search_context}",
                    },
                ],
                json_mode=False,
            ).strip()
        except Exception as e:
            # LLM 总结失败：直接返回搜索结果列表（真实结果仍然可用，不因总结失败丢弃）
            search_reply = (
                f"已为您完成联网搜索（关键词：{search_record['query']}，"
                f"{search_record['valid_result_count']} 条有效结果）。结果摘要总结失败（{e}），"
                "以下是来源列表：\n\n" + "\n".join(
                    f"- {item['title']}：{item['url']}"
                    for item in (search_detail or {}).get("results") or []
                )
            )
        return HandlerResult(
            search_reply,
            {"route_action": "web_search", "search": search_record},
        )


registry.register(WebSearchHandler())


__all__ = ["WebSearchHandler"]
