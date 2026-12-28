"""同步存储对象在事件循环及工作线程之间共享状态时使用的互斥边界。"""

from functools import wraps
from typing import Any, Callable, TypeVar
import asyncio

T = TypeVar("T")


async def wait_owned(pending: "asyncio.Task[T]") -> T:
    """即使反复取消，也等已归属的操作结束，避免回滚与残留写线程并行。"""
    while not pending.done():
        try:
            await asyncio.shield(pending)
        except asyncio.CancelledError:
            continue
    return pending.result()


async def defer_cancellation(pending: "asyncio.Task[T]") -> T:
    """传递调用方的取消，但必须先等归属本插件的操作彻底结束。"""
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError as cancelled:
        try:
            await wait_owned(pending)
        except Exception as exc:
            # 清理失败仍保留原始取消及其完整异常链。
            raise cancelled from exc
        raise


async def run_owned_thread(function: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """保留取消语义，但先等同步操作完成，再允许生命周期清理或回滚。"""
    return await defer_cancellation(asyncio.create_task(asyncio.to_thread(function, *args, **kwargs)))


def deadline_passed(deadline: asyncio.Timeout) -> bool:
    """任务刚好在计时回调运行前返回时，也按实际截止时间判断。"""
    until = deadline.when()
    return deadline.expired() or (until is not None and asyncio.get_running_loop().time() >= until)


def synchronized(method: Callable) -> Callable:
    @wraps(method)
    def locked(self: Any, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            return method(self, *args, **kwargs)

    return locked
