# SPDX-FileCopyrightText: 2026 WhiteCloudOL
# SPDX-License-Identifier: MIT

"""每次 SDK 调用独立限时；不设置宿主能力超时或创建后台任务。"""

from typing import Any, Dict, Protocol
import asyncio

from .models import DrawingTransportError


class APIProxy(Protocol):
    async def call(self, api_name: str, **kwargs: Any) -> Any: ...


class DrawingRPC:
    def __init__(self, api: APIProxy, timeout: float) -> None:
        self.api, self.timeout = api, timeout

    async def call(self, name: str, /, **kwargs: Any) -> Dict[str, Any]:
        handles = {"task_id": kwargs.get("task_id"), "request_id": kwargs.get("request_id", "")}
        current = asyncio.current_task()
        deadline = asyncio.get_running_loop().time() + self.timeout
        try:
            async with asyncio.timeout_at(deadline) as timer:
                response = await self.api.call(
                    f"maimai-drawpic-plugin.drawpic_{name}", **kwargs
                )
            # SDK 在处理取消时也可能交回迟到结果，不能拿它继续查询或下载。
            if current is not None and current.cancelling():
                raise asyncio.CancelledError
            if timer.expired() or asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError
        except TimeoutError as exc:
            if current is not None and current.cancelling():
                raise asyncio.CancelledError from exc
            raise DrawingTransportError("RPC 等待结束，远端响应未确认", **handles) from exc
        except Exception as exc:
            if current is not None and current.cancelling():
                raise asyncio.CancelledError from exc
            raise DrawingTransportError("SDK 调用失败，远端响应未确认", **handles) from exc
        if not isinstance(response, dict):
            raise DrawingTransportError("API 返回值必须是对象", **handles)
        return response
