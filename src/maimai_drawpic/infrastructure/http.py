from __future__ import annotations

from dataclasses import dataclass, field
from ipaddress import IPv6Address
from typing import Any, List, Tuple
from urllib.parse import quote, urlsplit, urlunsplit
import aiohttp
import asyncio
import json
import re

from ..domain.errors import ProviderDownloadError, ProviderRequestError, ProviderResultError

MAX_PROVIDER_RESPONSE_BYTES = 64 * 1024 * 1024


def sanitize_provider_url(url: str) -> str:
    """诊断保留接口主机与路径，移除 URL 凭证和签名查询串。"""

    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        if parsed.port is not None:
            host += f":{parsed.port}"
        return urlunsplit((parsed.scheme, host, parsed.path, "", ""))
    except ValueError:
        return "[INVALID_URL]"


def normalize_provider_diagnostic(value: Any) -> str:
    """Decode JSON diagnostic spelling before secret and URL redaction.

    Only JSON unicode and slash escapes are normalized in free text, not
    arbitrary Python escapes. Bounded JSON unwrapping handles nested payloads.
    """
    for _ in range(4):
        if not isinstance(value, str):
            break
        try:
            decoded = json.loads(value)
        except (ValueError, TypeError, RecursionError):
            break
        if decoded == value:
            break
        value = decoded
    text = str(value)
    text = re.sub(
        r"\\+u([0-9a-fA-F]{4})",
        lambda match: chr(int(match[1], 16)) if not 0xD800 <= int(match[1], 16) <= 0xDFFF else match[0],
        text,
    )
    return re.sub(r"\\+/", "/", text)


def sanitize_provider_text(value: Any, api_key: str = "", *, max_chars: int = 500) -> str:
    """所有平台的错误与日志均移除凭证、图片数据和签名参数。"""

    text = normalize_provider_diagnostic(value)
    if api_key:
        text = text.replace(api_key, "[REDACTED]")
    # 复合额度键、查找会话列表和消息编号也能标识用户，保留业务任务 ID 和平台请求 ID。
    text = re.sub(
        r"""(?i)((?:(?:quota|session)_key|(?:user|sender|receiver|account|target|group|chat|stream|session|message)_ids?)["']?\s*[:=]\s*)"""
        r"""(?:\[[^\]\n]*\]|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^\s,;}\]]+)""",
        r"\1[REDACTED]", text,
    )
    text = re.sub(r"(?i)\bsk-[a-z0-9_-]{12,}", "[REDACTED]", text)
    text = re.sub(r"\b(Bearer|Basic)\s+(?:\[REDACTED\]|[^\s,;\"'<>\]}]+)", r"\1 [REDACTED]", text, flags=re.IGNORECASE)
    text = re.sub(
        r"(?i)((?:api[_-]?key|authorization|password|(?:access[_-]?|refresh[_-]?|id[_-]?)?token|client[_-]?secret|cookie)\s*[\"']?\s*[:=]\s*[\"']?)([^\s\"',;}]+)",
        lambda match: (
            match.group(0) if match.group(2).casefold() in {"bearer", "basic"} else match.group(1) + "[REDACTED]"
        ),
        text,
    )
    # 上游参数错误可能连同用户描述和整段多模态消息一起返回。
    text = re.sub(
        r"""(?i)(\b(?:negative_prompt|prompt|user_request|source_image_base64|messages|raw_message|processed_plain_text|cookie)\b["']?\s*[:=]\s*).+""",
        r"\1[REDACTED]", text,
    )
    text = re.sub(r"data:image/[^;\s]+;base64,[A-Za-z0-9+/=_-]+", "[BASE64_REDACTED]", text, flags=re.IGNORECASE)
    text = re.sub(r"[A-Za-z0-9+/=_-]{80,}", "[LONG_DATA_REDACTED]", text)
    text = re.sub(r"https?://[^\s\"'<>]+", lambda match: sanitize_provider_url(match[0]), text, flags=re.IGNORECASE)
    text = re.sub(r"""(?i)(?<![\w:/])(?:[a-z]:[\\/]|/(?:home|root|tmp|var|opt|users|app|maimbot)/)[^\s"'<>]*""",
                  "[LOCAL_PATH]", text)
    text = re.sub(r", input_value=.*", "", text)
    return text[:max_chars]


def sanitized_log_args(args: Tuple[Any, ...], api_key: str = "") -> Tuple[Any, ...]:
    """列表、字典、异常也要在交给任何宿主日志 handler 前脱敏。"""
    return tuple(value if isinstance(value, (int, float)) else sanitize_provider_text(value, api_key) for value in args)


def has_generation_receipt(payload: Any) -> bool:
    """错误响应中仍有受理或计量迹象时，不能按普通参数错误重新提交。"""
    if not isinstance(payload, dict):
        return False
    # request_id / trace_id 只标识 HTTP 请求，限流和鉴权失败也会返回它们。
    candidates = [payload]
    for name in ("output", "result", "data", "error", "task"):
        value = payload.get(name)
        if isinstance(value, dict):
            candidates.append(value)
        elif isinstance(value, list):
            candidates.extend(item for item in value[:16] if isinstance(item, dict))
    for item in candidates:
        if any(item.get(key) for key in ("task_id", "taskId", "job_id", "jobId", "prompt_id", "prediction_id")):
            return True
        if any(item.get(key) for key in ("image", "images", "image_url", "b64_json", "image_base64", "artifacts")):
            return True
        if item.get("url") and item is not payload.get("error"):
            return True
        status = str(item.get("status") or item.get("task_status") or "").casefold()
        if status in {"pending", "accepted", "queued", "running", "processing", "submitted", "in_progress", "generating", "succeeded", "completed"}:
            return True
        usage = item.get("usage") or item.get("usageMetadata")
        if isinstance(usage, dict) and any(count not in (None, "", 0, "0", {}, []) for count in usage.values()):
            return True
    return False


def provider_response_error(status: int, value: Any, api_key: str, label: str) -> ProviderRequestError:
    """仅在实际 HTTP 拒绝响应边界提取业务码，保留可重试语义。"""
    data = value
    if isinstance(value, str):
        try:
            data = json.loads(value)
        except (ValueError, RecursionError):
            data = {}
    code = ""
    if isinstance(data, dict):
        code = data.get("code") or data.get("error_code") or ""
        if isinstance(data.get("error"), dict):
            code = data["error"].get("code") or data["error"].get("type") or code
    error = ProviderRequestError(
        status,
        sanitize_provider_text(code, api_key),
        f"{label}: HTTP {status} {sanitize_provider_text(value, api_key)}",
    )
    if not error.rejected and has_generation_receipt(data):
        error.retryable = error.allow_fallback = False
        error.outcome_unknown = True
    return error


async def read_response_bytes(
    response: aiohttp.ClientResponse,
    max_bytes: int = MAX_PROVIDER_RESPONSE_BYTES,
) -> bytes:
    """读取受大小限制的 HTTP 响应。"""

    content_length = response.headers.get("Content-Length", "").strip()
    if content_length:
        try:
            parsed_content_length = int(content_length)
            if parsed_content_length < 0:
                raise ValueError
            if parsed_content_length > max_bytes:
                raise ProviderResultError(f"图片服务响应超过大小限制：{max_bytes} 字节")
        except ValueError as exc:
            raise ProviderResultError("图片服务返回了无效的 Content-Length") from exc

    chunks: List[bytes] = []
    total_bytes = 0
    try:
        async for chunk in response.content.iter_chunked(64 * 1024):
            total_bytes += len(chunk)
            if total_bytes > max_bytes:
                raise ProviderResultError(f"图片服务响应超过大小限制：{max_bytes} 字节")
            chunks.append(chunk)
    except aiohttp.ClientPayloadError:
        raise ProviderDownloadError("图片服务响应传输不完整，未重新提交生成请求") from None
    if total_bytes > 1024 * 1024:
        return await asyncio.to_thread(b"".join, chunks)
    return b"".join(chunks)


async def read_response_text(
    response: aiohttp.ClientResponse,
    max_bytes: int = MAX_PROVIDER_RESPONSE_BYTES,
) -> str:
    """读取受大小限制的 HTTP 文本响应。"""

    response_bytes = await read_response_bytes(response, max_bytes=max_bytes)
    encoding = response.charset or "utf-8"
    try:
        return response_bytes.decode(encoding, errors="replace")
    except LookupError:
        raise ProviderResultError("图片服务返回了不支持的字符编码") from None


async def read_response_json(
    response: aiohttp.ClientResponse,
    max_bytes: int = MAX_PROVIDER_RESPONSE_BYTES,
) -> Any:
    """读取并解析受大小限制的 HTTP JSON 响应。"""

    response_bytes = await read_response_bytes(response, max_bytes=max_bytes)
    try:
        # 图片 JSON 可能包含数十 MiB 的 Base64，不在事件循环内进行解析。
        return await asyncio.to_thread(json.loads, response_bytes)
    except (ValueError, RecursionError):
        raise ProviderResultError("图片服务返回了无效的 JSON 响应") from None


@dataclass(frozen=True, slots=True)
class HttpProxySettings:
    """图片提供商使用的统一 HTTP 代理设置。"""

    enabled: bool = False
    use_system_proxy: bool = True
    scheme: str = "http"
    host: str = ""
    port: int = 0
    username: str = ""
    password: str = field(default="", repr=False)

    @classmethod
    def disabled(cls) -> HttpProxySettings:
        """构造不使用代理的设置。"""

        return cls()

    @property
    def proxy_url(self) -> str:
        """返回手动代理的 URL，并在配置非法时直接报错。"""

        if not self.enabled or self.use_system_proxy:
            return ""
        host = self.host.strip()
        if not host:
            raise ValueError("已启用手动代理，但未填写代理 Host")
        if self.scheme not in {"http", "https"} or any(c.isspace() or c in "/@?#\\%" for c in host):
            raise ValueError("手动代理地址无效，请只填写主机名或 IP 地址")
        if ":" in host or "[" in host or "]" in host:
            try:
                address = host[1:-1] if host.startswith("[") and host.endswith("]") else host
                host = f"[{IPv6Address(address)}]"
            except ValueError:
                raise ValueError("手动代理地址无效，请单独填写主机和端口") from None
        if not 1 <= self.port <= 65535:
            raise ValueError(f"已启用手动代理，但端口无效: {self.port}")
        return f"{self.scheme}://{host}:{self.port}"

    def aiohttp_session_kwargs(self) -> dict[str, Any]:
        """生成 aiohttp ClientSession 构造参数。"""

        if self.enabled and self.use_system_proxy:
            return {"trust_env": True}
        return {}

    def aiohttp_request_kwargs(self) -> dict[str, Any]:
        """生成 aiohttp 单次请求的代理参数。"""

        proxy_url = self.proxy_url
        if not proxy_url:
            return {}
        request_kwargs: dict[str, Any] = {"proxy": proxy_url}
        if self.username:
            # aiohttp 3.x 将代理请求头中的 Authorization 转为 Proxy-Authorization，
            # 普通 HTTP 与 HTTPS CONNECT 均由连接器处理，绝不写入目标服务的 headers。
            encoding = "latin1" if all(ord(c) <= 255 for c in self.username + self.password) else "utf-8"
            request_kwargs["proxy_headers"] = {
                "Authorization": aiohttp.encode_basic_auth(self.username, self.password, encoding=encoding)
            }
        return request_kwargs

    def google_client_args(self) -> dict[str, Any]:
        """生成 google-genai 底层 httpx 客户端参数。"""

        proxy_url = self.proxy_url
        if not proxy_url:
            return {"trust_env": self.enabled and self.use_system_proxy}
        if self.username:
            scheme, address = proxy_url.split("://", 1)
            proxy_url = f"{scheme}://{quote(self.username, safe='')}:{quote(self.password, safe='')}@{address}"
        return {"proxy": proxy_url}
