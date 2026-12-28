"""提交被取消时仍等待原子持久化结束，避免留下未受跟踪的线程写入。"""

from functools import wraps
from typing import Any, Callable, Coroutine
import asyncio

from ...domain.task_errors import task_error
from ...infrastructure.concurrency import run_owned_thread, wait_owned
from ...infrastructure.storage.tasks import DrawTaskRecord, DrawTaskStore


MAX_ACTIVE_REQUESTS = 4


def tracked_submission(method):
    @wraps(method)
    async def run(self, *args: Any, **kwargs: Any):
        with self.submission_scope():
            return await method(self, *args, **kwargs)
    return run


class InactiveTask(RuntimeError):
    """任务已结束或失效，迟到的执行链不得再提交请求或投递图片。"""


def require_active_task(record: DrawTaskRecord | None) -> None:
    if record is None or record.status not in {"pending", "running"}:
        raise InactiveTask("绘图任务已结束或不存在")


async def update_task_owned(store: DrawTaskStore, task_id: str, **changes: Any) -> None:
    """等待进度实际落盘，再检查当前任务是否还能继续。"""
    record = await run_owned_thread(store.update_task, task_id, **changes)
    require_active_task(record)


async def persist_submission(
    store: DrawTaskStore, *, settle: Callable[..., Coroutine[Any, Any, None]], **kwargs: Any,
) -> DrawTaskRecord:
    pending = asyncio.create_task(asyncio.to_thread(store.create_task, active_limit=MAX_ACTIVE_REQUESTS, **kwargs))
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        record = await wait_owned(pending)
        cleanup = asyncio.create_task(settle(
            record.task_id,
            status="failed",
            message="提交等待已取消，尚未启动绘图",
            error=task_error("SUBMISSION_INTERRUPTED", "任务已落盘但执行尚未启动", retry_submit=True),
        ))
        await wait_owned(cleanup)
        raise
