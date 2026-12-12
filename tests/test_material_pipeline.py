"""网络候选、聊天原图和宿主识别的端到端边界。"""

from io import BytesIO
from PIL import Image
from types import SimpleNamespace
from unittest.mock import AsyncMock
import asyncio
import base64
import json
import logging

import pytest

from test_references import module
from test_workspace import image_bytes


def test_page_links_rank_relative_markdown_and_extract_lazy_images():
    links = module("infrastructure.references.page_links").image_links(
        """
        <img src="https://cdn.test/images/avatar.png">
        <meta name="twitter:image:src" content="//cdn.test/poster.jpg">
        <img width="12" src="https://cdn.test/other.png">
        <img data-original="photo?id=10&amp;x=2" src="data:image/png;base64,abcd">
        ![目标](previews/123.webp "说明")
        <picture><source srcset="/small.jpg 300w, /big.jpg 800w"></picture>
        <img src="https://user:password@cdn.test/secret.jpg">
        <img src="https://[malformed">
        """, "https://example.org/dir/post.md", "目标",
    )
    assert links == [
        "https://example.org/dir/previews/123.webp",
        "https://example.org/dir/photo?id=10&x=2",
        "https://example.org/big.jpg",
        "https://cdn.test/poster.jpg",
    ]


def test_pipeline_separates_invalid_images_deduplicates_and_uses_second_query(monkeypatch):
    async def run():
        service = module("application.references.service")
        config = module("domain.configuration.models").DrawpicConfig()
        config.general.references.allow_web_material_search = True
        config.general.skip_image_url_ip_check = True
        first = image_bytes()
        selected = first + b"selected"
        markup = '<img src="/a.jpg"><img src="/b.jpg"><img src="/bad.jpg">'
        search = AsyncMock(side_effect=[
            {"results": [None, {"url": "https://example.org/page", "content": markup}]},
            {"results": [{"url": "https://example.org/page", "content": markup + '<img src="/final.jpg">'}]},
        ])
        urls = []

        async def get(url, **kwargs):
            assert kwargs["skip_ip_check"] is False
            urls.append(url)
            if url.endswith("bad.jpg"):
                return b"not an image"
            return selected if url.endswith("final.jpg") else first

        monkeypatch.setattr(module("infrastructure.references.materials"), "download_image", get)
        generate = AsyncMock(side_effect=[
            {"success": True, "response": '{"matches":true,"matches":false}'},
            {"success": True, "response": '<think>internal</think>\n```json{"matches":true}```'},
        ])
        ctx = SimpleNamespace(llm=SimpleNamespace(generate=generate), web=SimpleNamespace(search=search),
                              logger=logging.getLogger("pipeline"))
        request = await service.freeze_reference_request(
            ctx=ctx, config=config, get_config=lambda: config, store=None, streams=None,
            prompt="悉尼歌剧院", style="none", negative="", stream_id="", images=[], urls=[],
            options=service.ChatReferenceOptions(web_reference_subject="悉尼歌剧院", user_request="画悉尼歌剧院",
                                                 material_sources=["web"]),
        )
        result = await request.prepare("test")
        assert result.images == [selected] and result.task_type == "edit_image"
        assert [call.args[0] for call in search.await_args_list] == ["悉尼歌剧院 参考图", "悉尼歌剧院"]
        assert len(urls) == 4 and generate.await_count == 2
        config.general.references.allow_web_material_search = False
        with pytest.raises(service.TaskRequestError, match="素材来源已关闭"):
            request.validate_reference_usage()

    asyncio.run(run())


def test_web_disabled_while_searching_stops_before_fetch_and_download(monkeypatch):
    async def run():
        service = module("application.references.service")
        config = module("domain.configuration.models").DrawpicConfig()
        config.general.references.allow_web_material_search = True

        async def search(query, **kwargs):
            config.general.references.allow_web_material_search = False
            return {"results": [{"url": "https://example.org/article"}, {"url": "https://example.org/photo.png"}]}

        download = AsyncMock()
        monkeypatch.setattr(module("infrastructure.references.materials"), "download_image", download)
        ctx = SimpleNamespace(web=SimpleNamespace(search=search, fetch=AsyncMock()), logger=logging.getLogger("access"))
        request = await service.freeze_reference_request(
            ctx=ctx, config=config, get_config=lambda: config, store=None, streams=None,
            prompt="悉尼歌剧院", style="none", negative="", stream_id="", images=[], urls=[],
            options=service.ChatReferenceOptions(web_reference_subject="悉尼歌剧院", user_request="画悉尼歌剧院",
                                                 material_sources=["web"]),
        )
        with pytest.raises(service.TaskRequestError, match="素材来源已关闭"):
            await request.prepare("test")
        ctx.web.fetch.assert_not_awaited()
        download.assert_not_awaited()

    asyncio.run(run())


def test_material_recognition_uses_configured_timeout_and_verified_mention(monkeypatch):
    rec = module("application.references.recognition")
    reply = {"chat_followup": False, "needs": [{"query": "错误别名", "mention": "DeepSeek 娘", "subject": "猜测",
                                               "web_search": True, "role": "identity"}]}
    generate = AsyncMock(side_effect=[TimeoutError(), {"success": True, "response": json.dumps(reply)}])
    ctx = SimpleNamespace(llm=SimpleNamespace(generate=generate), logger=logging.getLogger("classification"))
    monkeypatch.setattr(rec.asyncio, "sleep", AsyncMock())
    plan = asyncio.run(rec.ReferenceRecognizer(ctx, vision_timeout_seconds=45).needs("画DeepSeek娘"))
    assert plan.needs[0].query == plan.needs[0].subject == "DeepSeek 娘"
    assert generate.await_count == 2 and all(c.kwargs["rpc_timeout_ms"] == 45000 for c in generate.await_args_list)


def test_visual_preview_does_not_replace_original_and_retries_host_busy(monkeypatch):
    rec = module("application.references.recognition")
    raw = BytesIO()
    Image.new("RGB", (2400, 1200), "green").save(raw, "PNG")
    candidate = rec.ReferenceImage(raw.getvalue(), "web")
    generate = AsyncMock(side_effect=[
        {"success": False, "error": "HTTP 503"},
        {"success": True, "response": '{"matches": true}'},
    ])
    monkeypatch.setattr(rec.asyncio, "sleep", AsyncMock())
    ctx = SimpleNamespace(llm=SimpleNamespace(generate=generate), logger=logging.getLogger("preview"))
    need = rec.MaterialNeed(mention="树", subject="树", role="object", query="树", web_search=True)
    assert asyncio.run(rec.ReferenceRecognizer(ctx).matches(candidate, need))
    assert generate.await_count == 2
    part = generate.await_args.args[0][0]["content"][1]
    with Image.open(BytesIO(base64.b64decode(part["image_base64"]))) as preview:
        assert preview.size == (1024, 512)
    assert candidate.raw == raw.getvalue()


def test_chat_candidates_skip_wrong_session_duplicates_and_corrupt_segments():
    chat = module("application.references.chat")
    encoded = base64.b64encode(image_bytes()).decode()
    image = {"type": "image", "binary_data_base64": encoded, "data": "参考图"}
    messages = [
        {"session_id": "other", "raw_message": [dict(image, binary_data_base64=base64.b64encode(image_bytes() + b"x").decode())]},
        {"session_id": "test", "raw_message": [image]},
        {"session_id": "test", "message_segments": None, "raw_message": [dict(image, data="最新描述")]},
        {"session_id": "test", "raw_message": [dict(image, binary_data_base64="corrupted")]},
    ]
    ctx = SimpleNamespace(call_capability=AsyncMock(return_value=messages))
    result = asyncio.run(chat.read_chat_materials(ctx, "test", message_limit=10))
    assert len(result) == 1 and result[0].raw == image_bytes() and result[0].description == "最新描述"
