"""独立搜索协议、候选边界和工作台密钥所有权；全部使用模拟服务。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock
import asyncio
import json
import logging

import pytest

from test_references import module
from test_workspace import image_bytes, make_plugin


@pytest.mark.parametrize("operation,payload,status,expected", [
    ("search", {"type": "text_to_image", "query": "甘雨", "count": 6, "need_content": True}, 200, "ok"),
    ("fetch", {"url": "https://example.com/page"}, 200, "ok"),
    ("search", {}, 401, "error"),
    ("search", {}, 402, "error"),
    ("fetch", {}, 404, "page"),
    ("fetch", {}, 403, "page"),
    ("fetch", {}, 408, "page"),
    ("fetch", {}, 500, "page"),
    ("fetch", {}, 504, "page"),
    ("fetch", {}, 401, "error"),
    ("search", {}, 503, "error"),
    ("fetch", {}, 429, "error"),
])
def test_deepseek_http_protocol_and_errors(monkeypatch, operation, payload, status, expected):
    async def run():
        backend = module("infrastructure.references.deepseek")
        requests = []
        key = "fake-deepseek-secret"
        class Response:
            headers = {}
            charset = "utf-8"
            def __init__(self):
                self.status = status
                self.content = self
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def iter_chunked(self, size):
                yield json.dumps({"results": [], "content": "正文"} if status == 200 else {"error": {"message": key, "code": "denied"}}).encode()
        class Session:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            def post(self, url, **kwargs):
                requests.append((url, kwargs))
                return Response()
        monkeypatch.setattr(backend.aiohttp, "ClientSession", Session)
        client = backend.DeepSeekSearch(key, module("infrastructure.http").HttpProxySettings.disabled())
        if expected == "ok":
            if operation == "search": await client.search("甘雨")
            else: await client.fetch("https://example.com/page")
        else:
            error_type = backend.DeepSeekPageUnavailable if expected == "page" else module("domain.task_errors").TaskRequestError
            with pytest.raises(error_type) as error:
                await client._post(operation, payload)
            assert key not in str(error.value) and f"HTTP {status}" in str(error.value)
        assert len(requests) == 1
        assert requests[0][0] == f"https://api.deepseek.com/v1/tools/{operation}"
        assert requests[0][1]["allow_redirects"] is False
        assert requests[0][1]["headers"] == {"Authorization": f"Bearer {key}"}
        assert requests[0][1]["json"] == payload
    asyncio.run(run())


def test_deepseek_missing_key_makes_no_http_call(monkeypatch):
    async def run():
        backend = module("infrastructure.references.deepseek")
        def unexpected(*args, **kwargs): raise AssertionError("HTTP called without a key")
        monkeypatch.setattr(backend.aiohttp, "ClientSession", unexpected)
        with pytest.raises(ValueError, match="API Key"):
            await backend.DeepSeekSearch("", module("infrastructure.http").HttpProxySettings.disabled()).search("甘雨")
    asyncio.run(run())


@pytest.mark.parametrize("provider", ["maibot", "deepseek"])
def test_search_provider_is_explicit_and_uses_available_content_before_fetch(monkeypatch, provider):
    async def run():
        materials = module("infrastructure.references.materials")
        config = module("domain.configuration.models").DrawpicConfig()
        config.general.references.web_search_provider = provider
        calls = []
        async def search(query, *, max_results):
            calls.append((provider, query, max_results))
            return {"results": [{"title": "甘雨", "url": "https://example.com/page", "content": '![甘雨](https://example.com/ganyu.webp)'}]}
        async def no_fetch(*args, **kwargs): raise AssertionError("Available image link was ignored")
        async def download(url, **kwargs):
            assert url == "https://example.com/ganyu.webp"
            return image_bytes()
        actual = SimpleNamespace(search=search, fetch=no_fetch)
        wrong = SimpleNamespace(search=no_fetch, fetch=no_fetch)
        monkeypatch.setattr(materials, "DeepSeekSearch", lambda *args: actual if provider == "deepseek" else wrong)
        monkeypatch.setattr(materials, "download_image", download)
        context = SimpleNamespace(web=actual if provider == "maibot" else wrong, logger=logging.getLogger("search-test"))
        images = await materials.MaterialSource(context, config).web("甘雨", subject="甘雨")
        assert len(images) == 1 and images[0].source == "web" and calls == [(provider, "甘雨", 6)]
    asyncio.run(run())


@pytest.mark.parametrize("across_queries", [True, False])
def test_expired_shared_link_keeps_each_unique_original(monkeypatch, across_queries):
    async def run():
        materials = module("infrastructure.references.materials")
        config = module("domain.configuration.models").DrawpicConfig()
        shared = "https://cdn.example.org/signed"
        a, b = "https://example.org/a.png", "https://example.org/b.png"
        results = [{"url": url, "image": {"url": shared, "originurl": url}} for url in (a, b)]
        search = AsyncMock(side_effect=([{"results": results[:1]}, {"results": results[1:]}]
                                        if across_queries else [{"results": results}]))
        context = SimpleNamespace(web=SimpleNamespace(search=search, fetch=AsyncMock()), logger=logging.getLogger("search-test"))
        urls = []

        async def download(url, **kwargs):
            urls.append(url)
            if url != b:
                raise materials.ProviderResultError("HTTP 403")
            return image_bytes()

        monkeypatch.setattr(materials, "download_image", download)
        source = materials.MaterialSource(context, config)
        if across_queries:
            with pytest.raises(materials.NoUsableImages):
                await source.web("角色 参考图", subject="角色")
        images = await source.web("角色", subject="角色")
        assert [item.url for item in images] == [b]
        assert sorted(urls) == sorted([shared, a, b])
        context.web.fetch.assert_not_awaited()
        await source.close_query()
    asyncio.run(run())


def test_expired_image_result_fetches_article_with_remaining_page_budget(monkeypatch):
    async def run():
        materials = module("infrastructure.references.materials")
        config = module("domain.configuration.models").DrawpicConfig()
        results = [{"url": f"https://site{index}.org/page", "image": {"url": f"https://cdn.example.org/{index}"}}
                   for index in range(6)]
        search = AsyncMock(return_value={"results": results})
        fetch = AsyncMock(return_value={"content": '<meta property="og:image" content="https://site.org/real.png">'})
        context = SimpleNamespace(web=SimpleNamespace(search=search, fetch=fetch), logger=logging.getLogger("search-test"))

        async def download(url, **kwargs):
            if not url.endswith("real.png"):
                raise materials.ProviderResultError("HTTP 410")
            return image_bytes()

        monkeypatch.setattr(materials, "download_image", download)
        source = materials.MaterialSource(context, config)
        images = await source.web("角色")
        assert [item.url for item in images] == ["https://site.org/real.png"]
        assert fetch.await_count == materials.MAX_PAGES
        await source.close_query()
    asyncio.run(run())


def test_individual_unavailable_page_and_image_do_not_hide_other_candidates(monkeypatch):
    async def run():
        materials = module("infrastructure.references.materials")
        deepseek = module("infrastructure.references.deepseek")
        config = module("domain.configuration.models").DrawpicConfig()
        config.general.references.web_search_provider = "deepseek"
        visits = []
        async def search(*args, **kwargs):
            return {"results": [
                {"title": "其他", "url": "https://example.com/other"},
                {"title": "甘雨", "url": "https://example.com/ganyu"},
            ]}
        async def fetch(url):
            visits.append(url)
            if url.endswith("ganyu"):
                raise deepseek.DeepSeekPageUnavailable("WEB_MATERIAL_UNAVAILABLE", "HTTP 404")
            return {"content": '<img src="/bad.webp"><img src="/valid.webp">'}
        async def download(url, **kwargs):
            if url.endswith("bad.webp"):
                raise module("domain.errors").ProviderResultError("HTTP 404")
            return image_bytes()
        monkeypatch.setattr(materials, "DeepSeekSearch", lambda *args: SimpleNamespace(search=search, fetch=fetch))
        monkeypatch.setattr(materials, "download_image", download)
        context = SimpleNamespace(logger=logging.getLogger("search-test"))
        images = await materials.MaterialSource(context, config).web("甘雨", subject="甘雨")
        assert visits[0].endswith("ganyu") and len(images) == 1 and images[0].url.endswith("valid.webp")
    asyncio.run(run())


def test_maibot_page_failure_keeps_other_candidates(monkeypatch):
    async def run():
        materials = module("infrastructure.references.materials")
        config = module("domain.configuration.models").DrawpicConfig()
        async def search(*args, **kwargs):
            return {"results": [{"url": "https://example.com/missing"},
                                {"url": "https://example.com/page", "content": '<img src="/valid.webp">'}]}
        async def fetch(url):
            raise RuntimeError("SDK candidate fetch unavailable")
        async def download(*args, **kwargs): return image_bytes()
        monkeypatch.setattr(materials, "fetch_media", AsyncMock(return_value=("https://example.com/missing", b"")))
        monkeypatch.setattr(materials, "download_image", download)
        context = SimpleNamespace(web=SimpleNamespace(search=search, fetch=fetch), logger=logging.getLogger("search-test"))
        images = await materials.MaterialSource(context, config).web("甘雨")
        assert len(images) == 1 and images[0].url.endswith("valid.webp")
    asyncio.run(run())


def test_candidate_collection_skips_page_artifacts_and_recovers_download_slots(monkeypatch):
    async def run():
        materials = module("infrastructure.references.materials")
        errors = module("domain.errors")
        config = module("domain.configuration.models").DrawpicConfig()
        main = "https://example.com/first"
        second = "https://example.com/second"
        ads = '<img src="https://tracker.example/pixel"><img src="/icon.svg"><img width="1" height="1" src="/spacer.png">'
        broken = "".join(f'<img src="/unavailable-{number}.png">' for number in range(6))
        search = AsyncMock(return_value={"results": [
            {"url": main, "content": ads + broken + '<img src="/article.png">'},
            {"url": main, "content": ads},
            {"url": second, "content": ads},
        ]})
        fetch = AsyncMock(return_value={"content": '<img src="/irrelevant.svg"><meta name="twitter:image" content="/cover.webp">'})
        urls = []

        async def download(url, **kwargs):
            urls.append(url)
            assert "tracker" not in url and not url.endswith((".svg", "spacer.png"))
            if "/unavailable-" in url:
                raise errors.ProviderResultError("HTTP 403")
            return image_bytes() + url.encode()

        monkeypatch.setattr(materials, "download_image", download)
        context = SimpleNamespace(web=SimpleNamespace(search=search, fetch=fetch), logger=logging.getLogger("search-test"))
        source = materials.MaterialSource(context, config)
        images = await source.web("DeepSeek 吉祥物 鲸鱼 参考图")
        while more := await source.next_batch():
            images.extend(more)
        fetch.assert_awaited_once_with(second)
        assert [image.url for image in images] == ["https://example.com/cover.webp", "https://example.com/article.png"]
        assert len(urls) == 8

    asyncio.run(run())


def test_deepseek_key_is_masked_preserved_rotated_and_explicitly_cleared(make_plugin):
    async def run():
        plugin = make_plugin(False)
        await plugin.on_load()
        try:
            async def save(key, *, clear=False):
                snapshot = await plugin.workspace_bootstrap()
                settings = snapshot["settings"]
                settings["general"]["references"].update(web_search_provider="deepseek", deepseek_api_key=key)
                if clear: settings["clear_deepseek_api_key"] = True
                await plugin.workspace_settings_save(json.dumps(settings), snapshot["revision"])
            await save("first-fake-secret")
            snapshot = await plugin.workspace_bootstrap()
            assert snapshot["deepseek_search_key_configured"]
            assert snapshot["settings"]["general"]["references"]["deepseek_api_key"] == ""
            assert "first-fake-secret" not in json.dumps(snapshot)
            invalid = snapshot["settings"]
            invalid_key = "never-expose-this-" + "x" * 600
            invalid["general"]["references"]["deepseek_api_key"] = invalid_key
            error = await plugin.workspace_settings_save(json.dumps(invalid), snapshot["revision"])
            assert error.get("__workspace_error__") and invalid_key not in json.dumps(error)
            await save("")
            assert plugin.config.general.references.deepseek_api_key == "first-fake-secret"
            saved = await plugin.drawpic_presets("save", preset={"name": "搜索验证", "positive_prompt_template": "{prompt}"})
            assert saved["error"] is None and saved["presets"]
            assert plugin.config.general.references.deepseek_api_key == "first-fake-secret"
            deleted = await plugin.drawpic_presets("delete", "搜索验证")
            assert deleted["error"] is None and not deleted["presets"]
            assert plugin.config.general.references.deepseek_api_key == "first-fake-secret"
            await save("second-fake-secret")
            assert "first-fake-secret" not in plugin._redactor.redact("first-fake-secret second-fake-secret")
            assert "second-fake-secret" not in plugin._redactor.redact("first-fake-secret second-fake-secret")
            public = await plugin.drawpic_references()
            assert public["web_search_provider"] == "deepseek" and "deepseek_api_key" not in public
            assert "references" not in plugin.get_default_config().get("general", {})
            await save("", clear=True)
            assert plugin.config.general.references.deepseek_api_key == ""
            assert not (await plugin.workspace_bootstrap())["deepseek_search_key_configured"]
        finally:
            await plugin.on_unload()
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("envelope", [{"error": {"message": "private-body"}}, {"success": False}, {"status": "failed"}])
@pytest.mark.parametrize("where", ["search", "page", "item"])
async def test_failed_web_payload_never_supplies_a_picture(monkeypatch, envelope, where):
    materials = module("infrastructure.references.materials")
    link = "https://candidate.invalid/failed.png"
    page = {"url": "https://example.org/page"}
    if where == "item":
        page.update(envelope, image_url=link)
    response = {"results": [page]}
    if where == "search":
        response.update(envelope, results=[{"url": link}])
    fetch = AsyncMock(return_value={**envelope, "content": f"![sample]({link})"})
    web = SimpleNamespace(search=AsyncMock(return_value=response), fetch=fetch)
    config = module("domain.configuration.models").DrawpicConfig()
    source = materials.MaterialSource(SimpleNamespace(web=web, logger=logging.getLogger("search-test")), config)
    download = AsyncMock(return_value=image_bytes())
    raw = AsyncMock(return_value=(page["url"], b"<img src='/forbidden.png'>"))
    monkeypatch.setattr(materials, "download_image", download)
    monkeypatch.setattr(materials, "fetch_media", raw)
    try:
        with pytest.raises(materials.TaskRequestError) as exc:
            await source.web("fixture", subject="fixture")
        assert exc.value.code == "WEB_MATERIAL_UNAVAILABLE"
        assert "private-body" not in str(exc.value)
        download.assert_not_awaited()
        raw.assert_not_awaited()
        assert fetch.await_count == int(where == "page")
    finally:
        await source.close_query()


@pytest.mark.asyncio
async def test_one_expired_search_item_does_not_cost_the_usable_result(monkeypatch):
    materials = module("infrastructure.references.materials")
    config = module("domain.configuration.models").DrawpicConfig()
    page = "https://candidate.invalid/item/"
    valid = "https://candidate.invalid/valid.png"
    response = {"results": [
        {"status": "expired", "url": page, "image_url": page + "old.png"},
        {"url": page, "image_url": valid},
    ]}
    web = SimpleNamespace(search=AsyncMock(return_value=response), fetch=AsyncMock())
    source = materials.MaterialSource(SimpleNamespace(web=web, logger=logging.getLogger("search-test")), config)
    download = AsyncMock(return_value=image_bytes())
    monkeypatch.setattr(materials, "download_image", download)
    try:
        inputs = await source.web("fixture", subject="fixture")
        assert len(inputs) == 1 and inputs[0].url == valid
        assert [call.args[0] for call in download.await_args_list] == [valid]
        web.fetch.assert_not_awaited()
    finally:
        await source.close_query()
