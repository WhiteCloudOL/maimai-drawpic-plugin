"""供 SDK 装饰器检查签名并记录名称的异步端点。"""

from typing import Any, Awaitable, Protocol, TypeVar


Response = TypeVar("Response", covariant=True)


class Endpoint(Protocol[Response]):
    __name__: str

    def __call__(self, *args: Any, **kwargs: Any) -> Awaitable[Response]: ...
