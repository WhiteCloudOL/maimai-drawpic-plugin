"""宿主任务组与具体模型的 SDK 路由。"""

from asyncio import timeout
from typing import Any, Dict
import asyncio

from ..domain.configuration.types import validate_llm_selection


def resolve_llm_route(selection: str, *, default_task: str) -> Dict[str, str]:
    selection = validate_llm_selection(selection)
    if selection == "vlm":
        return {"task_name": "vlm"}
    if selection.startswith("task:"):
        return {"task_name": selection.removeprefix("task:")}
    return {"task_name": default_task, "model_name": selection.removeprefix("model:")}


def llm_output_issue(response: Any, *, max_tokens: int) -> str:
    """检查文本生成的终止状态。正文格式、明确的审核拒绝由各场景自行处理。"""
    if not isinstance(response, dict):
        return "invalid"
    if response.get("refusal"):
        return "refused"
    reasons = {
        str(response[key]).strip().lower().replace("-", "_")
        for key in ("finish_reason", "stop_reason", "finishReason")
        if response.get(key) is not None
    }
    reasons.discard("")
    if reasons & {"content_filter", "safety", "refusal", "blocked", "prohibited_content", "recitation"}:
        return "refused"
    if response.get("success") is not True or response.get("error") or response.get("tool_calls"):
        return "invalid"
    status = str(response.get("status") or "").strip().lower()
    if status == "incomplete" or reasons & {"length", "max_tokens", "max_output_tokens", "max_tokens_exceeded"}:
        return "truncated"
    if status not in {"", "completed", "success", "200"} or reasons.difference({
        "stop", "end_turn", "stop_sequence", "end_of_text", "eos", "eos_token", "completed", "success",
    }):
        return "invalid"
    # MaiBot 目前只透传用量，不透传 finish_reason。触顶且无正常结束信号时不能确认输出完整。
    used = response.get("completion_tokens")
    if not reasons and isinstance(used, int) and 0 < max_tokens <= used:
        return "truncated"
    return ""


async def generate_with_deadline(ctx: Any, prompt: Any, *, timeout_seconds: int, **kwargs: Any) -> Dict[str, Any]:
    """同步设置 Runner 与本地等待上限，丢弃取消或超时后的模型结果。"""
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError
    budget = timeout(timeout_seconds)
    try:
        async with budget:
            result = await ctx.llm.generate(prompt, rpc_timeout_ms=timeout_seconds * 1000, **kwargs)
    finally:
        # 下游可能吞掉取消。Windows 的定时器也可能在时钟到达截止点前就触发。
        if task is not None and task.cancelling():
            raise asyncio.CancelledError
        deadline = budget.when()
        if budget.expired() or (deadline is not None and asyncio.get_running_loop().time() >= deadline):
            raise TimeoutError
    return result
