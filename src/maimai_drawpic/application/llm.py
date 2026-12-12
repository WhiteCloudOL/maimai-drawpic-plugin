"""宿主任务组与具体模型的 SDK 路由。"""

from asyncio import timeout
from typing import Any, Dict
import asyncio

from ..domain.configuration.types import LLM_TASK_NAMES


def resolve_llm_route(selection: str, *, default_task: str) -> Dict[str, str]:
    if selection == "vlm":
        return {"task_name": "vlm"}
    task = selection.removeprefix("task:")
    if selection != task and task in LLM_TASK_NAMES:
        return {"task_name": task}
    return {"task_name": default_task, "model_name": selection.removeprefix("model:")}


async def generate_with_deadline(ctx: Any, prompt: Any, *, timeout_seconds: int, **kwargs: Any) -> Dict[str, Any]:
    """同步设置 Runner 与本地等待上限，丢弃取消或超时后的模型结果。"""
    budget = timeout(timeout_seconds)
    try:
        async with budget:
            result = await ctx.llm.generate(prompt, rpc_timeout_ms=timeout_seconds * 1000, **kwargs)
    finally:
        # 下游可能吞掉取消。Windows 的定时器也可能在时钟到达截止点前就触发。
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise asyncio.CancelledError
        deadline = budget.when()
        if budget.expired() or (deadline is not None and asyncio.get_running_loop().time() >= deadline):
            raise TimeoutError
    return result
