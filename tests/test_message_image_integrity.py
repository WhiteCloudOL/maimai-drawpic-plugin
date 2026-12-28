"""模拟 QQ 附件、当前回复和宿主媒体读取，不使用真实会话或媒体。"""

from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock
import asyncio
import base64

import pytest

from test_drawing_client import module
from test_workspace import image_bytes


images = module("interfaces.chat.message_images")


@pytest.fixture(autouse=True)
def clean_cache():
    images.clear_source_image_cache()
    try:
        yield
    finally:
        images.clear_source_image_cache()


def attachment(color, *, inline=True, url=""):
    data = image_bytes(color)
    segment = {"type": "image", "hash": sha256(data).hexdigest()}
    if inline:
        segment["binary_data_base64"] = base64.b64encode(data).decode("ascii")
    if url:
        segment["data"] = {"url": url}
    return segment


def message(mid, *segments, reply=""):
    raw = list(segments)
    if reply:
        raw.append({"type": "reply", "data": {"target_message_id": reply}})
    return {"message_id": mid, "session_id": "room", "raw_message": raw}


def host(*rows, colors=()):
    messages = {row["message_id"]: row for row in rows}
    files = {attachment(c)["hash"]: attachment(c)["binary_data_base64"] for c in colors}

    async def read(capability, **kwargs):
        if capability == "message.get_by_id":
            assert kwargs["chat_id"] == "room" and kwargs["include_binary_data"] is False
            return {"success": True, "message": messages.get(kwargs["message_id"])}
        assert capability == "image.get_by_hash"
        digest = kwargs["hash"]
        stored = {"hash": digest, "base64": files[digest]} if digest in files else None
        return {"success": True, "image": stored}

    return SimpleNamespace(call_capability=AsyncMock(side_effect=read))


def lookups(ctx):
    return [call.kwargs.get("message_id") or call.kwargs["hash"] for call in ctx.call_capability.await_args_list]


def test_explicit_message_stops_at_the_first_attachment_but_current_message_combines_its_reply():
    async def run():
        current = message("A", attachment("green"), reply="B")
        target = message("B", attachment("red"), reply="C")
        ctx = host(current, target, message("C", attachment("blue")), message("text", reply="B"))
        found, mid = await images.find_source_image_inputs(ctx, "room", source_message_id="B", current_message=current)
        assert mid == "B" and await images.decode_source_images(found) == [image_bytes("red")]
        found, mid = await images.find_source_image_inputs(ctx, "room", source_message_id="text")
        assert mid == "B" and await images.decode_source_images(found) == [image_bytes("red")]
        found, mid = await images.find_source_image_inputs(ctx, "room", source_message_id="A", current_message=current)
        assert mid == "A" and await images.decode_source_images(found) == [image_bytes("green")]
        found, mid = await images.find_source_image_inputs(ctx, "room", current_message=current)
        assert await images.decode_source_images(found) == [image_bytes("green"), image_bytes("red")]
        assert "C" not in lookups(ctx)
        assert images.find_all_cached_source_images("room", "B") == ([attachment("red")["binary_data_base64"]], "B")
        assert images.find_all_cached_source_images("room", "A") is None

    asyncio.run(run())


def test_mixed_attachments_restore_only_the_scoped_missing_image_preserving_order_and_urls():
    async def run():
        url = "https://cdn.example/red.png"
        red = attachment("red", inline=False, url=url)
        current = message("A", red, attachment("green"), reply="B")
        stored = message("A", attachment("red", inline=False), attachment("green", inline=False))
        ctx = host(stored, message("B", attachment("blue"), reply="C"), colors=["red"])
        assert await images.cache_source_image_from_message("room", current) is None
        found = await images.collect_command_source_image_inputs(ctx, "room", current)
        assert await images.decode_source_images(found) == [image_bytes(c) for c in ("red", "green", "blue")]
        assert [item.url for item in found] == [url, "", ""]
        assert lookups(ctx) == ["A", red["hash"], "B"]
        assert "binary_data_base64" not in red and "binary_data_base64" not in stored["raw_message"][0]

    asyncio.run(run())


@pytest.mark.parametrize("current", [True, False])
@pytest.mark.parametrize("expired", [attachment("red", inline=False), {"type": "image", "data": "旧图片描述"}])
def test_unavailable_attachment_cannot_be_dropped_or_replaced_by_ancestor(current, expired):
    async def run():
        original = message("A", attachment("green"), expired, reply="B")
        ctx = host(original, message("B", attachment("blue")))
        with pytest.raises(ValueError, match="重新附图"):
            if current:
                await images.collect_command_source_image_inputs(ctx, "room", original)
            else:
                await images.find_source_image_inputs(ctx, "room", source_message_id="A")
        assert "B" not in lookups(ctx)
        assert images.find_all_cached_source_image_inputs("room", "A") is None

    asyncio.run(run())


def test_media_hash_requires_confirmation_in_the_requested_session_and_message():
    async def run():
        current = message("A", attachment("red", inline=False))
        for stored in ({**current, "session_id": "other"}, message("A", attachment("green")), None):
            ctx = host(*([stored] if stored else []), colors=["red"])
            with pytest.raises(ValueError, match="重新附图"):
                await images.collect_command_source_image_inputs(ctx, "room", current)
            assert lookups(ctx) == ["A"]
        ctx = host(current)
        with pytest.raises(ValueError, match="当前会话"):
            await images.collect_command_source_image_inputs(ctx, "room", {**current, "session_id": "other"})
        with pytest.raises(ValueError, match="重新附图"):
            await images.collect_command_source_image_inputs(ctx, "room", {**current, "message_id": ""})
        ctx.call_capability.assert_not_awaited()

    asyncio.run(run())


def test_cached_hashes_bind_only_to_matching_bytes_and_include_original_urls():
    async def run():
        url = "https://cdn.example/green.png"
        original = message("A", attachment("green", url=url), attachment("red"))
        assert await images.cache_source_image_from_message("room", original) == ("A", 2)
        selected = message("A", attachment("red", inline=False), attachment("green", inline=False))
        ctx = host()
        found = await images.collect_command_source_image_inputs(ctx, "room", selected)
        assert await images.decode_source_images(found) == [image_bytes("red"), image_bytes("green")]
        assert [i.url for i in found] == ["", url]
        ctx.call_capability.assert_not_awaited()
        changed = message("A", attachment("green", inline=False), attachment("blue", inline=False))
        with pytest.raises(ValueError, match="重新附图"):
            await images.collect_command_source_image_inputs(ctx, "room", changed)
        assert lookups(ctx) == ["A"]

    asyncio.run(run())


def test_duplicate_raw_and_segment_lists_count_once_and_keep_url():
    async def run():
        colors = [f"#{n:06x}" for n in range(8)]
        url = "https://cdn.example/image.png"
        original = message("A", *(attachment(c, inline=False) for c in colors))
        original["message_segments"] = [attachment(c, url=url if i == 0 else "") for i, c in enumerate(colors)]
        ctx = host(original)
        found, _ = await images.find_source_image_inputs(ctx, "room", source_message_id="A")
        assert await images.decode_source_images(found) == [image_bytes(c) for c in colors]
        assert found[0].url == url and lookups(ctx) == ["A"]
        with pytest.raises(ValueError, match="最多 8 张"):
            await images.collect_command_source_image_inputs(ctx, "room", message("now", attachment("red"), reply="A"))

    asyncio.run(run())


def test_size_limit_applies_across_hydrated_attachments_and_mixed_replies(monkeypatch):
    async def run():
        monkeypatch.setattr(images, "MAX_SOURCE_BYTES", len(image_bytes("red")) + len(image_bytes("green")) - 1)
        original = message("A", attachment("green"), attachment("red", inline=False))
        ctx = host(original, message("B", attachment("red")), colors=["red"])
        with pytest.raises(ValueError, match="总大小"):
            await images.find_source_image_inputs(ctx, "room", source_message_id="A")
        with pytest.raises(ValueError, match="总大小"):
            await images.collect_command_source_image_inputs(ctx, "room", message("now", attachment("green"), reply="B"))
        assert images.find_all_cached_source_image_inputs("room", "A") is None

    asyncio.run(run())


def test_reply_budget_distinguishes_cycles_from_unread_sources():
    async def run():
        ctx = host(*(message(str(i), reply=str(i + 1)) for i in range(8)), message("8", attachment("blue")))
        with pytest.raises(ValueError, match="最多查找 8 条消息"):
            await images.find_all_image_inputs_from_message_by_id(ctx, "room", "0")
        assert lookups(ctx) == [str(i) for i in range(8)]
        ctx = host(message("loop", reply="loop"))
        assert await images.find_all_image_inputs_from_message_by_id(ctx, "room", "loop") is None
        assert lookups(ctx) == ["loop"]

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["missing", "digest", "no-hash", "truncated"])
def test_chat_followup_stops_on_missing_target_instead_of_editing_an_older_image(kind):
    async def run():
        chat = module("application.references.chat")
        segment = attachment("green", inline=kind not in {"missing", "no-hash"})
        if kind == "digest":
            segment["hash"] = attachment("red")["hash"]
        elif kind == "no-hash":
            segment.pop("hash")
        elif kind == "truncated":
            segment["binary_data_base64"] = "invalid"
        old = message("older", attachment("blue", inline=False))
        newest = message("newest", segment)
        ctx = host(old, newest, colors=["blue"])
        read = ctx.call_capability

        async def call(name, **kwargs):
            if name == "message.get_recent":
                return [old, newest]
            return await read(name, **kwargs)

        ctx.call_capability = call
        with pytest.raises(chat.TaskRequestError, match="无法读取"):
            await chat.read_chat_materials(ctx, "room", message_limit=10, previous_for="继续修改上一张")
        assert not any(call.kwargs.get("hash") == attachment("blue")["hash"] for call in read.await_args_list)

    asyncio.run(run())



def test_historical_reply_cannot_repopulate_invalidated_cache(monkeypatch):
    async def run():
        original = message("A", attachment("red"))
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(*args, **kwargs):
            entered.set()
            await release.wait()
            return original

        monkeypatch.setattr(images, "get_message_by_id_for_image_lookup", delayed)
        pending = asyncio.create_task(images.find_all_image_inputs_from_message_by_id(host(), "room", "A"))
        await asyncio.wait_for(entered.wait(), 2)
        images.clear_source_image_cache()
        release.set()
        with pytest.raises(ValueError, match="权限已变更"):
            await pending
        assert images.find_all_cached_source_image_inputs("room", "A") is None

    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("caption, expected", [
    ("图像识别中", "一面蓝旗"),
    ("宿主识别的蓝旗", "宿主识别的蓝旗"),
    ("https://images.invalid/a?sig=fixture-private", "一面蓝旗"),
    ("data:image/png;base64,AAAAAA", "一面蓝旗"),
    ("token: fixture-private", "一面蓝旗"),
])
async def test_history_verifies_media_once_and_uses_only_a_description(monkeypatch, caption, expected):
    chat = module("application.references.chat")
    segment = attachment("blue", inline=False)
    segment.update(data=caption, url="https://images.invalid/a.png")
    encoded = attachment("blue")["binary_data_base64"]
    checked = []
    original = images.validate_image_bytes

    def validate(raw, **kwargs):
        checked.append(sha256(raw).hexdigest())
        return original(raw, **kwargs)

    monkeypatch.setattr(images, "validate_image_bytes", validate)
    ctx = SimpleNamespace(call_capability=AsyncMock(side_effect=[
        [message("fixture", segment)],
        {"success": True, "image": {"hash": segment["hash"], "description": "一面蓝旗", "base64": encoded}},
    ]))
    result = await chat.read_chat_materials(ctx, "room", message_limit=10, previous_for="继续改上一张")
    assert len(result) == 1 and result[0].description == expected
    assert result[0].url == segment["url"] and result[0].raw == image_bytes("blue")
    assert checked == [segment["hash"]] and ctx.call_capability.await_count == 2


@pytest.mark.asyncio
async def test_failed_cached_group_does_not_expand_six_picture_read_budget(monkeypatch):
    chat = module("application.references.chat")
    source = images.SourceImageInput(attachment("red")["binary_data_base64"])
    rows = [message(str(i), {"type": "image"}) for i in range(6)]
    monkeypatch.setattr(chat, "find_all_cached_source_image_inputs", lambda *args: ([source] * 4, "test"))
    missing = AsyncMock(return_value=None)
    monkeypatch.setattr(chat, "resolve_stored_image", missing)
    ctx = SimpleNamespace(call_capability=AsyncMock(return_value=rows))
    with pytest.raises(chat.TaskRequestError, match="候选图片无法读取"):
        await chat.read_chat_materials(ctx, "room", message_limit=6)
    assert missing.await_count == 6
