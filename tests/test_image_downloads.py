"""结果下载的真实本机代理回归，不调用图片生成服务。"""

from aiohttp import ClientSession, ClientTimeout, encode_basic_auth, web
from aiohttp.abc import AbstractResolver
from socket import AF_INET
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import AsyncMock
from yarl import URL
import asyncio
import pytest

from test_review_regressions import module, serve
from test_workspace import image_bytes


def _use_test_proxy(monkeypatch: pytest.MonkeyPatch, url: str, *, auth: bool = True) -> None:
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy", "REQUEST_METHOD"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    proxy = URL(url)
    if auth:
        proxy = proxy.with_user("fixture-user").with_password("fixture-password")
    monkeypatch.setenv("http_proxy", str(proxy))
    monkeypatch.setenv("no_proxy", "127.0.0.1")


@pytest.mark.asyncio
async def test_proxy_keeps_provider_authorization_across_requests() -> None:
    http = module("infrastructure.http")
    hits = []

    async def handler(request):
        hits.append((request.raw_path, request.host, request.headers.getall("Authorization", []),
                     request.headers.getall("Proxy-Authorization", [])))
        return web.Response(body=b"ok")

    runner, proxy_url = await serve(handler)
    try:
        proxy = http.HttpProxySettings(
            enabled=True, use_system_proxy=False, host="127.0.0.1", port=URL(proxy_url).port,
            username="fixture-user", password="fixture-password",
        )
        expected = encode_basic_auth("fixture-user", "fixture-password")
        provider = "Bearer fixture-provider"
        url = "http://provider.invalid/fixture"
        async with ClientSession(timeout=ClientTimeout(total=3), **proxy.aiohttp_session_kwargs()) as session:
            for _ in range(2):
                async with session.get(url, headers={"Authorization": provider}, **proxy.aiohttp_request_kwargs()) as response:
                    assert await response.read() == b"ok"
        assert hits == [(url, "provider.invalid", [provider], [expected])] * 2
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_auth_removed_when_proxy_redirects_to_no_proxy_origin(monkeypatch) -> None:
    downloads = module("infrastructure.media.downloads")
    proxy_type = module("infrastructure.http").HttpProxySettings
    raw = image_bytes()
    hits = []

    async def handler(request):
        hits.append((request.raw_path, request.headers.get("Proxy-Authorization"), request.headers.get("Authorization")))
        if len(hits) == 1:
            raise web.HTTPFound(base + "/final.png")
        return web.Response(body=raw, content_type="image/png")

    runner, base = await serve(handler)
    try:
        _use_test_proxy(monkeypatch, base)
        target = "http://cdn.invalid/start"
        result = await downloads.download_image(
            target, base_url=base, proxy_settings=proxy_type(enabled=True, use_system_proxy=True), timeout_seconds=3,
        )
        assert result == raw
        assert hits == [(target, encode_basic_auth("fixture-user", "fixture-password"), None), ("/final.png", None, None)]
    finally:
        await runner.cleanup()


@pytest.mark.parametrize("host", ["::1", "[::1]"])
def test_manual_proxy_formats_ipv6_and_encodes_credentials_separately(host: str) -> None:
    proxy = module("infrastructure.http").HttpProxySettings(
        enabled=True, use_system_proxy=False, host=host, port=7890, username="user+1", password="密/@:#fixture",
    )
    assert proxy.proxy_url == "http://[::1]:7890"
    assert "fixture" not in repr(proxy)
    assert URL(proxy.google_client_args()["proxy"]).password == proxy.password
    assert proxy.aiohttp_request_kwargs()["proxy_headers"] == {
        "Authorization": encode_basic_auth(proxy.username, proxy.password, encoding="utf-8")
    }


@pytest.mark.parametrize("host", ["http://localhost", "a:b@localhost", "[invalid]", "test%40host", "test#host", "host:8080", "foo\nhost"])
def test_manual_proxy_rejects_invalid_authority(host: str) -> None:
    proxy = module("infrastructure.http").HttpProxySettings(
        enabled=True, use_system_proxy=False, host=host, port=3128,
    )
    with pytest.raises(ValueError, match="手动代理地址"):
        proxy.aiohttp_request_kwargs()


@pytest.mark.parametrize("system_proxy", [False, True])
def test_proxy_resolves_original_hosts_and_rechecks_redirects(monkeypatch, system_proxy: bool) -> None:
    async def run() -> None:
        downloads = module("infrastructure.media.downloads")
        proxy_type = module("infrastructure.http").HttpProxySettings
        hits: List[Dict[str, Any]] = []
        resolutions: List[str] = []
        raw = image_bytes()

        async def handler(request):
            hits.append({
                "target": request.raw_path,
                "host": request.host,
                "authorization": request.headers.get("Authorization"),
                "proxy_authorization": request.headers.get("Proxy-Authorization"),
            })
            if len(hits) == 1:
                raise web.HTTPFound("http://other-cdn.invalid/final.png?ticket=fixture")
            return web.Response(body=raw, content_type="image/png")

        runner, proxy_url = await serve(handler)
        resolver = AsyncMock(return_value=["198.18.0.2"])
        monkeypatch.setattr(downloads, "_addresses", resolver)

        _use_test_proxy(monkeypatch, proxy_url)
        resolve_proxy = downloads.get_env_proxy_for_url

        def environment_proxy(url):
            resolutions.append(url.raw_host)
            return resolve_proxy(url)

        monkeypatch.setattr(downloads, "get_env_proxy_for_url", environment_proxy)
        proxy = proxy_type(
            enabled=True, use_system_proxy=system_proxy,
            host="127.0.0.1", port=int(URL(proxy_url).port),
            username="fixture-user", password="fixture-password",
        )
        try:
            result = await downloads.download_image(
                "http://cdn.invalid/start.png", base_url="https://api.invalid/v1",
                proxy_settings=proxy, timeout_seconds=3,
            )
            assert result == raw
            assert [hit["target"] for hit in hits] == [
                "http://cdn.invalid/start.png", "http://other-cdn.invalid/final.png?ticket=fixture",
            ]
            assert [hit["host"] for hit in hits] == ["cdn.invalid", "other-cdn.invalid"]
            assert all(hit["authorization"] is None for hit in hits)
            expected_auth = encode_basic_auth("fixture-user", "fixture-password")
            assert all(hit["proxy_authorization"] == expected_auth for hit in hits)
            assert resolutions == (["cdn.invalid", "other-cdn.invalid"] if system_proxy else [])
            resolver.assert_not_awaited()
        finally:
            await runner.cleanup()

    asyncio.run(run())


def test_https_proxy_connect_keeps_original_authority(monkeypatch) -> None:
    async def run() -> None:
        downloads = module("infrastructure.media.downloads")
        proxy_type = module("infrastructure.http").HttpProxySettings
        requests: List[bytes] = []

        async def handle_connect(reader, writer):
            try:
                requests.append(await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3))
                # 不建立外网隧道；CONNECT 的原始域名就是本回归要验证的传输契约。
                writer.write(b"HTTP/1.1 502 Fixture\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(handle_connect, "127.0.0.1", 0)
        resolver = AsyncMock(side_effect=AssertionError("代理目标不应在本地解析"))
        monkeypatch.setattr(downloads, "_addresses", resolver)
        try:
            port = server.sockets[0].getsockname()[1]
            proxy = proxy_type(
                enabled=True, use_system_proxy=False, host="127.0.0.1", port=port,
                username="fixture-user", password="fixture-password",
            )
            with pytest.raises(module("domain.errors").ProviderResultError):
                await downloads.download_image(
                    "https://cdn.invalid:8443/result.png", base_url="https://api.invalid/v1",
                    proxy_settings=proxy, timeout_seconds=3,
                )
            assert len(requests) == 1
            assert requests[0].split(b"\r\n", 1)[0] == b"CONNECT cdn.invalid:8443 HTTP/1.1"
            expected = encode_basic_auth("fixture-user", "fixture-password").encode()
            assert b"\r\nProxy-Authorization: " + expected + b"\r\n" in requests[0]
            assert b"\r\nAuthorization:" not in requests[0]
            resolver.assert_not_awaited()
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(run())


def test_system_proxy_no_proxy_redirect_keeps_direct_ip_checks(monkeypatch) -> None:
    async def run() -> None:
        downloads = module("infrastructure.media.downloads")
        proxy_type = module("infrastructure.http").HttpProxySettings
        hits: List[str] = []

        async def handler(request):
            hits.append(request.raw_path)
            raise web.HTTPFound("http://127.0.0.1:9/private")

        runner, proxy_url = await serve(handler)
        # 使用 aiohttp 实际的环境代理选择，避免只验证一个模拟的 NO_PROXY 分支。
        _use_test_proxy(monkeypatch, proxy_url, auth=False)
        try:
            with pytest.raises(module("domain.errors").ProviderResultError, match="非公网"):
                await downloads.download_image(
                    "http://cdn.invalid/start", base_url="https://api.invalid/v1",
                    proxy_settings=proxy_type(enabled=True, use_system_proxy=True), timeout_seconds=3,
                )
            assert hits == ["http://cdn.invalid/start"]
        finally:
            await runner.cleanup()

    asyncio.run(run())


@pytest.mark.parametrize("host", [
    "127.0.0.1", "169.254.169.254", "[::1]", "localhost", "a.localhost",
    "127.0.0.1.", "2130706433", "0x7f000001", "127.1", "0177.0.0.1",
])
def test_proxy_still_blocks_explicit_private_targets(host: str) -> None:
    async def run() -> None:
        downloads = module("infrastructure.media.downloads")
        proxy_type = module("infrastructure.http").HttpProxySettings
        with pytest.raises(module("domain.errors").ProviderResultError, match="非公网"):
            await downloads.download_image(
                f"http://{host}/private", base_url="https://api.invalid/v1",
                proxy_settings=proxy_type(enabled=True, use_system_proxy=False, host="127.0.0.1", port=9),
                timeout_seconds=3,
            )

    asyncio.run(run())


def test_skip_ip_check_allows_cross_origin_local_images(monkeypatch) -> None:
    async def run() -> None:
        downloads = module("infrastructure.media.downloads")
        proxy = module("infrastructure.http").HttpProxySettings.disabled()
        raw = image_bytes()
        hits: List[str] = []

        async def handler(request):
            hits.append(request.path)
            if request.path == "/start":
                raise web.HTTPFound("/image.png")
            return web.Response(body=raw, content_type="image/png")

        runner, base = await serve(handler)
        try:
            with pytest.raises(module("domain.errors").ProviderResultError, match="非公网"):
                await downloads.download_image(
                    base + "/start", base_url="https://api.invalid/v1", proxy_settings=proxy, timeout_seconds=3,
                )
            assert hits == []
            resolver = AsyncMock(side_effect=AssertionError("已明确关闭 IP 校验"))
            monkeypatch.setattr(downloads, "_addresses", resolver)
            assert await downloads.download_image(
                base + "/start", base_url="https://api.invalid/v1", proxy_settings=proxy,
                timeout_seconds=3, skip_ip_check=True,
            ) == raw
            assert hits == ["/start", "/image.png"]
            resolver.assert_not_awaited()
        finally:
            await runner.cleanup()

    asyncio.run(run())


def test_tun_only_fake_ip_keeps_hostname_when_ip_checks_are_disabled(monkeypatch) -> None:
    async def run() -> None:
        downloads = module("infrastructure.media.downloads")
        proxy = module("infrastructure.http").HttpProxySettings.disabled()
        hits: List[str] = []
        resolutions: List[str] = []
        raw = image_bytes()

        class TunResolver(AbstractResolver):
            async def resolve(self, host, port=0, family=AF_INET):
                # 模拟 TUN 将保留域名的连接接管到实际图床，不暴露公网地址或依赖本机 DNS。
                resolutions.append(host)
                return [{
                    "hostname": host, "host": "127.0.0.1", "port": port,
                    "family": AF_INET, "proto": 0, "flags": 0,
                }]

            async def close(self):
                pass

        async def handler(request):
            hits.append(request.host)
            return web.Response(body=raw, content_type="image/png")

        runner, base = await serve(handler)
        original_session = downloads.aiohttp.ClientSession

        def tun_session(**kwargs):
            connector = downloads.aiohttp.TCPConnector(resolver=TunResolver())
            return original_session(connector=connector, **kwargs)

        monkeypatch.setattr(downloads.aiohttp, "ClientSession", tun_session)
        monkeypatch.setattr(downloads, "_addresses", AsyncMock(return_value=["198.18.0.2"]))
        target = URL(base).with_host("fake-image.invalid").with_path("/image.png")
        try:
            with pytest.raises(module("domain.errors").ProviderResultError, match="非公网"):
                await downloads.download_image(
                    str(target), base_url="https://api.invalid/v1", proxy_settings=proxy, timeout_seconds=3,
                )
            assert hits == resolutions == []
            assert await downloads.download_image(
                str(target), base_url="https://api.invalid/v1", proxy_settings=proxy,
                timeout_seconds=3, skip_ip_check=True,
            ) == raw
            assert resolutions == ["fake-image.invalid"]
            assert hits == [target.raw_authority]
        finally:
            await runner.cleanup()

    asyncio.run(run())


@pytest.mark.parametrize("location", ["file:///etc/passwd", "http://user:password@example.invalid/image"])
def test_skip_ip_check_keeps_redirect_url_validation(location: str) -> None:
    async def run() -> None:
        downloads = module("infrastructure.media.downloads")
        proxy = module("infrastructure.http").HttpProxySettings.disabled()
        hits: List[str] = []

        async def handler(request):
            hits.append(request.path)
            return web.Response(status=302, headers={"Location": location})

        runner, base = await serve(handler)
        try:
            with pytest.raises(module("domain.errors").ProviderResultError, match="HTTP"):
                await downloads.download_image(
                    base + "/start", base_url=base, proxy_settings=proxy,
                    timeout_seconds=3, skip_ip_check=True,
                )
            assert hits == ["/start"]
        finally:
            await runner.cleanup()

    asyncio.run(run())


@pytest.mark.parametrize("redirect", [False, True])
def test_signed_result_url_preserves_escapes_and_retries_only_read(redirect):
    async def run():
        downloads = module("infrastructure.media.downloads")
        proxy = module("infrastructure.http").HttpProxySettings.disabled()
        path = "/fixture%2fasset.png?signature=abc%2Fdef%3D%3D&seq=2&seq=1&cmd=%7e%3f%3A"
        hits = []

        async def handler(request):
            hits.append((request.method, request.raw_path))
            if request.path == "/select":
                return web.Response(status=302, headers={"Location": path})
            if request.raw_path != path:
                return web.Response(status=403)
            if hits.count(("GET", path)) == 1:
                return web.Response(status=503)
            return web.Response(body=image_bytes(), content_type="image/png")

        runner, base = await serve(handler)
        try:
            raw = await downloads.download_image(
                base + ("/select" if redirect else path), base_url=base, proxy_settings=proxy, timeout_seconds=5,
            )
            assert raw == image_bytes()
            assert hits == (([("GET", "/select")] if redirect else []) + [("GET", path)]) * 2
        finally:
            await runner.cleanup()

    asyncio.run(run())


def test_web_material_uses_landing_origin_and_first_valid_document_base():
    import logging

    async def run():
        materials = module("infrastructure.references.materials")
        config = module("domain.configuration.models").DrawpicConfig()
        hits = []
        page = "http://source.invalid/go"
        landing = "http://article.invalid/gallery/item/index.html"
        asset = "http://article.invalid/gallery/assets/cover%2fabc.png?sig=a%2Fb%3D"
        html = (
            '<base href="../assets/"><base href="http://ignored.invalid/">'
            '<img src="cover%2fabc.png?sig=a%2Fb%3D">'
        )

        async def handler(request):
            hits.append((request.raw_path, request.headers.get("Referer")))
            if request.raw_path == page:
                return web.Response(status=302, headers={"Location": landing})
            if request.raw_path == landing:
                return web.Response(body=html.encode() + b" " * (600 * 1024), content_type="text/html")
            if request.raw_path == asset:
                return web.Response(body=image_bytes(), content_type="image/png")
            return web.Response(status=404)

        runner, base = await serve(handler)
        try:
            config.proxy.enabled = True
            config.proxy.use_system_proxy = False
            config.proxy.host = "127.0.0.1"
            config.proxy.port = URL(base).port
            web_api = SimpleNamespace(
                search=AsyncMock(return_value={"results": [{"url": page}]}),
                fetch=AsyncMock(return_value={"content": "仅有正文"}),
            )
            source = materials.MaterialSource(SimpleNamespace(web=web_api, logger=logging.getLogger("fixture")), config)
            try:
                result = await source.web("fixture")
                assert len(result) == 1 and result[0].raw == image_bytes() and result[0].url == asset
                assert hits == [(page, None), (landing, None), (asset, "http://article.invalid/")]
            finally:
                await source.close_query()
        finally:
            await runner.cleanup()

    asyncio.run(run())
