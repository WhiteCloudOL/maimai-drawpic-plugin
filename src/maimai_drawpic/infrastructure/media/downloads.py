"""逐跳检查结果地址；直连固定 IP，代理保留域名并交由代理解析。"""

from aiohttp.helpers import get_env_proxy_for_url
from ipaddress import ip_address
from typing import List, Optional, Tuple
from urllib.parse import quote, urljoin, urlsplit
from yarl import URL
import aiohttp
import asyncio
import socket

from ...domain.errors import ProviderDownloadError, ProviderResultError
from ..http import HttpProxySettings, read_response_bytes, sanitize_provider_url
from .images import validate_image_bytes
from .collection import bounded_results, current_budget


def _public_address(value: str) -> bool:
    address = ip_address(value)
    mapped = address.ipv4_mapped if address.version == 6 else None
    if mapped is not None:
        return _public_address(str(mapped))
    return address.is_global and not any(
        (
            address.is_private,
            address.is_loopback,
            address.is_link_local,
            address.is_multicast,
            address.is_reserved,
            address.is_unspecified,
        )
    )


def public_host_literal(host: str) -> bool:
    """只判断本机名称和字面地址。域名由实际出站连接解析并校验。"""
    host = host.rstrip(".").casefold()
    if not host or "%" in host or host == "localhost" or host.endswith(".localhost"):
        return False
    try:
        return _public_address(host)
    except ValueError:
        try:
            # inet_aton 只解析字面量，识别十六进制、整数等旧式 IPv4 写法。
            return _public_address(str(ip_address(socket.inet_aton(host))))
        except (OSError, UnicodeError):
            return True


def _url(value: str) -> URL:
    try:
        if not isinstance(value, str) or "\\" in value or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError
        url = URL(value)
        if url.scheme not in {"http", "https"} or not url.raw_host or url.user is not None or url.password is not None:
            raise ValueError
        if "%" in url.raw_host:
            raise ValueError
        _ = url.port  # 校验端口，拒绝非法 authority。
        if "%" not in value:
            return url.with_fragment(None)
        # 签名链接的 path/query 可能逐字节参与鉴权。保留原转义和参数顺序，
        # 仅对空格、非 ASCII 等未编码字符进行转义，域名与端口仍以已校验值为准。
        parts = urlsplit(value)
        safe = "!$&'()*+,-./:;=@_~%"
        return URL.build(
            scheme=url.scheme, authority=url.raw_authority,
            path=quote(parts.path, safe=safe), query_string=quote(parts.query, safe=safe + "?"), encoded=True,
        )
    except (ValueError, TypeError):
        raise ProviderResultError("图片结果地址必须为不含凭据的 HTTP(S) URL") from None


async def _addresses(host: str, port: int) -> List[str]:
    try:
        return [str(ip_address(host))]
    except ValueError:
        records = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        # 优先 IPv4；直连把已验证的 IP 交给连接器，避免第二次 DNS 解析改变目标。
        records.sort(key=lambda record: record[0] != socket.AF_INET)
        return list(dict.fromkeys(str(record[4][0]) for record in records))


async def _download_target(current: URL, trusted: Optional[URL], *, via_proxy: bool, skip_ip_check: bool) -> URL:
    """按实际出站方式检查地址，避免把本地 Fake-IP 当作代理的目标 IP。"""
    if skip_ip_check:
        return current

    host, port = current.raw_host, current.port
    if not host or not port:
        raise ProviderResultError("图片地址没有有效的主机名或端口")
    local_origin = trusted is not None and current.origin() == trusted.origin()
    if via_proxy:
        # 代理在远端解析域名；本地 DNS 可能返回 Fake-IP，甚至无法解析。
        # 不把域名替换成 IP，否则代理的 DNS、分流和 HTTPS CONNECT 都会失去原始目标。
        if not local_origin and not public_host_literal(host):
            raise ProviderResultError("图片结果地址指向非公网网络，且不属于已配置服务的同源地址")
        return current

    addresses = await _addresses(host, port)
    if not addresses or (not local_origin and not all(_public_address(value) for value in addresses)):
        raise ProviderResultError("图片结果地址指向非公网网络，且不属于已配置服务的同源地址")
    return current.with_host(addresses[0])


@bounded_results
async def download_image(
    url: str,
    *,
    base_url: str,
    proxy_settings: HttpProxySettings,
    timeout_seconds: int,
    skip_ip_check: bool = False,
    page_origin: str = "",
) -> bytes:
    """在有限预算内只恢复同一结果地址；每次重新选择代理并校验地址与跳转。"""
    current_budget().available()
    try:
        async with asyncio.timeout(timeout_seconds):
            for attempt in range(3):
                try:
                    _, raw = await fetch_media(
                        url,
                        base_url=base_url,
                        proxy_settings=proxy_settings,
                        timeout_seconds=timeout_seconds,
                        skip_ip_check=skip_ip_check,
                        page_origin=page_origin,
                    )
                    return current_budget().accept(raw)
                except ProviderDownloadError:
                    if attempt == 2:
                        raise
                    await asyncio.sleep(0.5 * (attempt + 1))
    except TimeoutError:
        raise ProviderDownloadError("图片已生成，结果下载等待超时，未重新提交生成请求") from None
    raise AssertionError("unreachable download retry state")


async def fetch_media(
    url: str,
    *,
    base_url: str,
    proxy_settings: HttpProxySettings,
    timeout_seconds: int,
    skip_ip_check: bool,
    image_content: bool = True,
    page_origin: str = "",
) -> Tuple[str, bytes]:
    """逐跳校验，返回最终地址和内容。仅平台结果允许信任配置的同源地址。"""
    current = _url(url)
    trusted = _url(base_url) if image_content and not page_origin else None
    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    try:
        async with asyncio.timeout(timeout_seconds):
            # 只读取代理环境，不启用 trust_env 的目标站点 .netrc 自动鉴权。
            async with aiohttp.ClientSession(timeout=timeout) as session:
                for hop in range(6):
                    kwargs = proxy_settings.aiohttp_request_kwargs()
                    if proxy_settings.enabled and proxy_settings.use_system_proxy:
                        try:
                            proxy, proxy_auth = await asyncio.to_thread(get_env_proxy_for_url, current)
                        except LookupError:
                            pass  # NO_PROXY 命中或未配置代理时直连。
                        else:
                            kwargs["proxy"] = proxy
                            if proxy_auth is not None:
                                kwargs["proxy_headers"] = {"Authorization": proxy_auth.encode()}
                    # NO_PROXY 或平台绕过代理时仍走直连校验，不能仅按 enabled 跳过 DNS。
                    target = await _download_target(
                        current, trusted, via_proxy=bool(kwargs.get("proxy")), skip_ip_check=skip_ip_check
                    )
                    if current.scheme == "https":
                        kwargs["server_hostname"] = current.raw_host
                    # 不附加生成服务的鉴权头，关闭自动跳转，每一跳重新选择出站并校验地址。
                    headers = {"Host": current.raw_authority}
                    if page_origin or not image_content:
                        headers["User-Agent"] = "Mozilla/5.0 (compatible; MaiMaiDrawpic/1.0)"
                        headers["Accept"] = "image/webp,image/png,image/jpeg,image/*;q=0.8" if image_content else "text/html,text/plain;q=0.9,*/*;q=0.5"
                    if page_origin and hop == 0:
                        origin = _url(page_origin).origin()
                        if origin.scheme == "http" or current.scheme == "https":
                            headers["Referer"] = str(origin) + "/"
                    async with session.get(target, headers=headers, allow_redirects=False, **kwargs) as response:
                        if response.status in {301, 302, 303, 307, 308}:
                            location = response.headers.get("Location")
                            if not location or hop == 5:
                                raise ProviderResultError("图片下载重定向无效或超过 5 次")
                            current = _url(urljoin(str(current), location))
                            continue
                        if response.status != 200:
                            if image_content and response.status in {408, 502, 503, 504} and not response.headers.get("Retry-After"):
                                kind = "候选图片" if page_origin else "图片结果"
                                raise ProviderDownloadError(f"{kind}下载失败: HTTP {response.status}")
                            if page_origin or not image_content:
                                # 搜索服务可能把临时凭证编码在路径里。
                                raise ProviderResultError(f"网络素材下载失败: HTTP {response.status} host={current.raw_host}")
                            raise ProviderResultError(
                                f"图片结果下载失败: HTTP {response.status} url={sanitize_provider_url(str(current))}"
                            )
                        if not image_content:
                            # 大页面只解析开头，封面和正文标记往往早于脚本及页脚。
                            prefix = bytearray()
                            async for chunk in response.content.iter_chunked(16384):
                                prefix.extend(chunk)
                                if len(prefix) >= 512 * 1024:
                                    break
                            return str(current), bytes(prefix[:512 * 1024])
                        raw = await read_response_bytes(response, max_bytes=current_budget().available())
                        await asyncio.to_thread(validate_image_bytes, raw)
                        return str(current), raw
    except ProviderResultError:
        raise
    except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, TimeoutError) as exc:
        raise ProviderDownloadError(f"图片结果传输中断（{type(exc).__name__}），未重新提交生成请求") from None
    except (aiohttp.ClientError, OSError, ValueError, RuntimeError) as exc:
        raise ProviderResultError(f"图片结果下载或校验失败（{type(exc).__name__}），未重新提交生成请求") from None
    raise ProviderResultError("图片结果下载未完成")
