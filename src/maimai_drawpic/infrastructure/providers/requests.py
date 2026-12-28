"""区分生成提交与已受理任务查询，网络异常不能跨阶段推断可重绘。"""

from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from functools import wraps
from time import monotonic
from typing import Any, AsyncGenerator, Awaitable, Callable, Dict, Generator, Optional, ParamSpec, TypeVar
import aiohttp
import asyncio
import json

from ...domain.errors import (
    ProviderConnectionError,
    ProviderError,
    ProviderOutcomeUnknown,
    ProviderSubmittedError,
)
from ...domain.task_errors import TaskRequestError
from ..http import sanitize_provider_text

_P = ParamSpec("_P")
_T = TypeVar("_T")
_submission_check: ContextVar[Optional[Callable[[], None]]] = ContextVar("drawpic_submission_check", default=None)


async def encode_json_body(payload: Dict[str, Any]) -> bytes:
    """多图请求可能包含数十 MiB 的 Base64，在工作线程中编码完整请求。"""
    return await asyncio.to_thread(
        lambda: json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8"),
    )


@contextmanager
def submission_scope(check_references: Optional[Callable[[], None]], timeout_seconds: float) -> Generator[None, None, None]:
    """把本次调用的开关与取消检查传递给实际提交代码，包括 asyncio.to_thread 工作线程。"""
    task = asyncio.current_task()
    deadline = monotonic() + timeout_seconds

    def check() -> None:
        if task is not None and (task.cancelling() or task.cancelled()):
            raise asyncio.CancelledError
        if monotonic() >= deadline:
            raise TaskRequestError("SUBMISSION_TIMEOUT", "准备图片参数已超时，尚未提交绘图")
        if check_references is not None:
            check_references()

    token = _submission_check.set(check)
    try:
        yield
    finally:
        _submission_check.reset(token)


def validate_submission() -> None:
    """编码或上传可能耗时较长，在发起真实生成请求之前再次确认。"""
    check = _submission_check.get()
    if check is not None:
        check()
    try:
        current = asyncio.current_task()
    except RuntimeError:
        return  # 同步 SDK 的工作线程没有事件循环。
    if current is not None and current.cancelling():
        raise asyncio.CancelledError


def generation_submission(operation: Callable[_P, Awaitable[_T]]) -> Callable[_P, Awaitable[_T]]:
    """只装饰实际提交 POST；禁用重定向时连接未建立才证明本次提交未发出。"""

    @wraps(operation)
    async def submit(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        try:
            return await operation(*args, **kwargs)
        except ProviderError:
            raise
        except aiohttp.ClientConnectorError:
            raise ProviderConnectionError("图片服务连接未建立，生成请求尚未发出") from None
        except (TimeoutError, aiohttp.ClientConnectionError):
            raise ProviderOutcomeUnknown("图片请求超时或中断，远端受理状态不确定，未自动重绘") from None

    return submit


@asynccontextmanager
async def submitted_task(provider: str, remote_task_id: str) -> AsyncGenerator[None, None]:
    """取得 ID 后收紧整个结果阶段的错误语义，同时保留审核拒绝和取消。"""

    try:
        yield
    except ProviderSubmittedError:
        raise
    except Exception as exc:
        if isinstance(exc, ProviderError) and exc.rejected:
            raise
        unknown = isinstance(exc, (TimeoutError, aiohttp.ClientError, ProviderOutcomeUnknown, ProviderConnectionError))
        reason = "查询连接失败或超时，结果未确认" if unknown else sanitize_provider_text(str(exc))
        raise ProviderSubmittedError(provider, remote_task_id, reason, outcome_unknown=unknown) from exc


async def query_submitted_task(query: Callable[[], Awaitable[_T]], *, poll_interval: float) -> _T:
    """短暂断线仅重试同一个只读查询，最多三次；不受生成重试/备选设置影响。"""

    for attempt in range(3):
        try:
            return await query()
        except (TimeoutError, aiohttp.ClientConnectionError):
            if attempt == 2:
                raise
            await asyncio.sleep(poll_interval)
    raise AssertionError("unreachable query retry state")
