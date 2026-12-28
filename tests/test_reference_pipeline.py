"""取材与预设的端到端边界。使用真实 SDK 对象，但不连接搜索、聊天或绘图服务。"""

from hashlib import sha256
from io import BytesIO
from maibot_sdk import PluginContext
from PIL import Image
from types import SimpleNamespace
from unittest.mock import AsyncMock
import asyncio
import base64
import json
import logging

import pytest

from test_api_settings import provide_streams
from test_references import module
from test_workspace import image_bytes, make_plugin as make_plugin


recognition = module("application.references.recognition")
matcher = module("application.references.material_match")
chat = module("application.references.chat")
materials = module("infrastructure.references.materials")
service = module("application.references.service")
stored = module("interfaces.chat.message_images")
ReferenceImage = service.ReferenceImage
cfg = module("domain.configuration.models")
need = recognition.MaterialNeed(subject="甘雨", mention="甘雨", role="identity", query="原神 甘雨", web_search=True)


def image(color):
    output = BytesIO()
    Image.new("RGB", (128, 160), color).save(output, "PNG")
    return output.getvalue()


def success(data):
    return {"success": True, "response": json.dumps(data, ensure_ascii=False)}


@pytest.mark.parametrize("source", ["web", "self"])
def test_policy_change_blocks_another_recognition_attempt(monkeypatch, tmp_path, source):
    async def run():
        config = cfg.DrawpicConfig()
        refs = config.general.references
        refs.allow_web_material_search = refs.self_reference_enabled = True

        async def expire(*args, **kwargs):
            if source == "web":
                refs.allow_web_material_search = False
            else:
                refs.self_reference_enabled = False
            raise TimeoutError

        ctx = SimpleNamespace(logger=logging.getLogger("test"), llm=SimpleNamespace(generate=AsyncMock(side_effect=expire)))
        store = service.ReferenceAssetStore(tmp_path)
        store.update(revision=0, operation="save", name="默认", tags=[], raw=image_bytes())
        if source == "web":
            options = service.ChatReferenceOptions(user_request="画甘雨", material_sources=["web"], web_reference_subject="甘雨")
            monkeypatch.setattr(materials.MaterialSource, "web", AsyncMock(return_value=[ReferenceImage(image("red"), "web")]))
        else:
            options = service.ChatReferenceOptions(user_request="画那位机器人", self_reference="auto")
        request = await service.freeze_reference_request(
            ctx=ctx, config=config, store=store, streams=None, prompt="画", style="", negative="", stream_id="",
            images=[], urls=[], options=options, get_config=lambda: config,
        )
        with pytest.raises(service.TaskRequestError) as error:
            await request.prepare("no-retry")
        assert error.value.code == ("MATERIAL_SOURCE_DISABLED" if source == "web" else "SELF_REFERENCE_DISABLED")
        ctx.llm.generate.assert_awaited_once()

    asyncio.run(run())


def test_workspace_preview_shows_saved_match_without_reading_images_or_contacting_models(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        values = plugin.get_plugin_config_data()
        values["general"]["references"].update(self_reference_enabled=True)
        values["style"].update(image_edit_presets_enabled=True, presets=[cfg.StylePresetConfig(
            name="水彩插画", tags=["水彩"], preset_type="image_to_image", positive_prompt_template="水彩画，{prompt}",
        ).model_dump()])
        plugin.set_plugin_config(values)
        await plugin.on_load()
        try:
            store = plugin._workspace().tasks.references
            store.update(revision=0, operation="save", name="夏装", tags=[], raw=image("green"))
            store.update(revision=1, operation="save", name="冬日", tags=["冬装"], raw=image("blue"))
            def forbidden(*args, **kwargs):
                pytest.fail("预览不应读取原图或调用其他服务")

            monkeypatch.setattr(store, "read", forbidden)
            monkeypatch.setattr(store, "_read_content", forbidden)
            monkeypatch.setattr(plugin.ctx.llm, "generate", forbidden)
            monkeypatch.setattr(plugin.ctx.web, "search", forbidden)
            request = dict(prompt="给自己画张水彩肖像", task_type="edit_image", self_reference="auto", tags=["冬装"])
            preview = await plugin.workspace_reference_preview(json.dumps(request))
            assert preview["preset"] == "水彩插画" and preview["matched_tags"] == ["水彩"]
            assert preview["self_images"] == ["冬日"]
            plugin.config.general.references.self_reference_enabled = False
            assert not (await plugin.workspace_reference_preview(json.dumps(request)))["self_images"]
            request.update(style="none")
            assert not (await plugin.workspace_reference_preview(json.dumps(request)))["preset"]
            assert not plugin._task_store.get_task_count()
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_workspace_history_is_read_only_and_bound_to_submission(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        values = plugin.get_plugin_config_data()
        values["general"]["references"].update(allow_chat_material_search=True)
        plugin.set_plugin_config(values)
        await plugin.on_load()
        try:
            provide_streams(plugin, monkeypatch)
            provider = AsyncMock(return_value=[image_bytes()])
            send = AsyncMock(side_effect=AssertionError("只在工作台查看不能发到会话"))
            previous = ReferenceImage(image("blue"), "chat", from_bot=True)
            history = AsyncMock(wraps=chat.read_chat_materials)
            recent = AsyncMock(return_value=[
                {"is_self": True, "raw_message": [{"type": "image", "base64": base64.b64encode(previous.raw).decode()}]},
                {"is_self": False, "raw_message": [{"type": "image", "base64": base64.b64encode(image("red")).decode()}]},
            ])
            monkeypatch.setattr(plugin.ctx, "call_capability", recent)
            monkeypatch.setattr(service, "read_chat_materials", history)
            monkeypatch.setattr(plugin.ctx.llm, "generate", AsyncMock(return_value=success({"chat_followup":True, "needs":[]})))
            monkeypatch.setattr(plugin._require_stream_service(), "send_generated_images_with_fallback", send)
            draw = plugin._require_draw_service()
            monkeypatch.setattr(draw, "_run_image_request_attempt", provider)
            text = "把你刚才画的那张图改成水彩"
            request = dict(prompt=text, task_type="edit_image", reference_stream_id="actual-stream",
                           request_id="test-standalone",
                           reference_options_json=json.dumps(dict(material_sources=["chat"], user_request=text)))
            result = await plugin.workspace_submit(json.dumps(request))
            assert "task_id" in result, result
            await asyncio.gather(*tuple(draw.background_tasks))
            history.assert_awaited_once()
            assert recent.await_args.args[0] == "message.get_recent"
            assert history.await_args.args[1] == "actual-stream"
            assert provider.await_args.kwargs["source_image_bytes_list"] == [previous.raw]
            assert (await plugin.workspace_task(result["task_id"]))["prepared_references"]["sources"] == ["chat"]
            assert (await plugin.workspace_submit(json.dumps(request)))["reused"]
            # 同一请求用新版页面省略的原话恢复，仍指向已有任务。
            compact = {**request, "reference_options_json": json.dumps({"material_sources": ["chat"]})}
            assert (await plugin.workspace_submit(json.dumps(compact))) == {"task_id": result["task_id"], "reused": True}
            for change in (dict(reference_stream_id="other"), dict(stream_id="actual-stream"),
                           dict(reference_options_json="{}")):
                assert "__workspace_error__" in await plugin.workspace_submit(json.dumps({**request, **change}))
            with pytest.raises(ValueError, match="独立的取材会话"):
                await plugin._workspace().tasks.submit(origin="plugin", **request)
            provider.assert_awaited_once()
            send.assert_not_awaited()
            assert plugin._task_store.get_task_count() == 1
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_sdk_224_scoped_hash_hydration_excludes_cross_session_and_broken_files():
    async def run():
        raw = image_bytes()
        digest = sha256(raw).hexdigest()
        binary = base64.b64encode(raw).decode("ascii")
        segment = {"type": "image", "hash": digest, "data": "猫"}
        calls = []
        message = {"session_id": "room", "message_id": "42", "account_id": "bot",
                   "message_info": {"user_info": {"user_id": "bot"}}, "raw_message": [segment]}

        async def rpc(method, plugin_id, payload):
            name, args = payload["capability"], payload["args"]
            calls.append((name, args))
            if name == "message.get_recent":
                assert not args["include_binary_data"] and args["chat_id"] == "room"
                return {"success": True, "messages": [
                    message,
                    {**message, "session_id": "other", "raw_message": [{"type": "image", "hash": "f" * 64}]},
                    {**message, "message_id": "43", "raw_message": [{"type": "image", "hash": "a" * 64}]},
                    {**message, "message_id": "44", "raw_message": [{"type": "image", "hash": "b" * 64}]},
                ]}
            if name == "message.get_by_id":
                assert not args["include_binary_data"] and args["chat_id"] == "room"
                return {"success": True, "message": {**message, "message_segments": [segment]}}
            assert name == "image.get_by_hash"
            if args["hash"] == "b" * 64:
                return {"success": True, "image": None}
            return {"success": True, "image": {"hash": args["hash"], "base64": binary}}

        ctx = PluginContext("fixture", rpc_call=rpc)
        found = await chat.read_chat_materials(ctx, "room", message_limit=10)
        assert [(i.raw, i.from_bot, i.description) for i in found] == [(raw, True, "猫")]
        assert [args["hash"] for name, args in calls if name == "image.get_by_hash"] == ["b" * 64, "a" * 64, digest]
        assert await stored.get_message_by_id_for_image_lookup(ctx, "room", "wrong") is None
        reply = await stored.get_message_by_id_for_image_lookup(ctx, "room", "42")
        assert stored.extract_all_image_base64_from_message(reply) == [binary]
        assert sum(name == "image.get_by_hash" for name, _ in calls) == 4

    asyncio.run(run())


def test_history_picks_requested_author_before_fetching_only_the_missing_image():
    async def run():
        originals = [image("blue")] + [image("red") + bytes([i]) for i in range(8)]
        hashes = [sha256(raw).hexdigest() for raw in originals]
        messages = [{"is_self": index == 0, "session_id": "room", "message_id": str(index),
                     "raw_message": [{"type": "image", "hash": digest}]} for index, digest in enumerate(hashes)]
        requested = []

        async def call(name, **args):
            if name == "message.get_recent":
                return messages[-args["limit"]:]
            assert name == "image.get_by_hash"
            digest = args["hash"]
            requested.append(digest)
            raw = originals[hashes.index(digest)]
            return {"success": True, "image": {"hash": digest, "base64": base64.b64encode(raw).decode()}}

        ctx = SimpleNamespace(call_capability=call)
        for text, limit, index in [("把你上次画的那张换成水彩", 10, 0), ("再来一张", 10, 0),
                                   ("继续改上一张", 10, 7), ("你刚才画的那张", 6, None)]:
            requested.clear()
            result = await chat.read_chat_materials(ctx, "room", message_limit=limit, previous_for=text,
                                                    supplied=[ReferenceImage(originals[-1], "input")])
            if index is None:
                assert not requested and not result
            else:
                assert requested == [hashes[index]] and [item.raw for item in result] == [originals[index]]
    asyncio.run(run())


def test_history_stops_before_reading_next_image_after_permission_change():
    async def run():
        reads = []

        def access():
            if reads:
                raise service.TaskRequestError("MATERIAL_SOURCE_DISABLED", "取材已关闭")

        async def call(name, **kwargs):
            if name == "message.get_recent":
                return [{"raw_message": [{"type": "image", "hash": key * 64}]} for key in "abcdef12345"]
            reads.append(kwargs["hash"])
            return {"success": True, "image": None}

        ctx = SimpleNamespace(call_capability=call)
        with pytest.raises(service.TaskRequestError, match="取材已关闭"):
            await chat.read_chat_materials(ctx, "room", message_limit=50, check_access=access)
        assert len(reads) == 1
        reads.clear()
        with pytest.raises(service.TaskRequestError, match="无法读取"):
            await chat.read_chat_materials(ctx, "room", message_limit=50)
        assert len(reads) == 6

    asyncio.run(run())


def test_network_batch_returns_selected_original_only(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        values = plugin.get_plugin_config_data()
        values["general"]["references"].update(allow_web_material_search=True)
        values["style"]["image_edit_presets_enabled"] = True
        values["style"]["presets"] = [cfg.StylePresetConfig(
            name="水彩", tags=["水彩"], preset_type="image_to_image", positive_prompt_template="水彩画，{prompt}",
        ).model_dump()]
        plugin.set_plugin_config(values)
        await plugin.on_load()
        try:
            provide_streams(plugin, monkeypatch)
            inputs = {f"https://example.org/{i}.png": image(color) for i, color in enumerate(("red", "green", "blue"))}
            search = AsyncMock(return_value={"results": [
                {"url": key, "image_url": key, "title": "甘雨"} for key in inputs
            ]})
            model = AsyncMock(return_value=success({"index": 2}))
            send = AsyncMock(return_value=1)
            provider = AsyncMock(return_value=[image_bytes()])
            monkeypatch.setattr(plugin.ctx.web, "search", search)
            monkeypatch.setattr(plugin.ctx.llm, "generate", model)
            monkeypatch.setattr(materials, "download_image", AsyncMock(side_effect=lambda url, **kwargs: inputs[url]))
            monkeypatch.setattr(plugin._require_stream_service(), "send_generated_images_with_fallback", send)
            draw = plugin._require_draw_service()
            monkeypatch.setattr(draw, "_run_image_request_attempt", provider)
            result = await plugin.handle_draw(
                "夜晚的甘雨", reference_options={"web_reference_subject": "甘雨"},
                stream_id="actual-stream", user_id="A" * 32, group_id="B" * 32, platform="qq",
                message={"raw_message": [{"type": "text", "data": "用水彩画甘雨"}]},
            )
            assert result["success"], result
            await asyncio.gather(*tuple(draw.background_tasks))
            task_id = result["task_id"]
            assert plugin._task_store.get_task(task_id).status == "completed"
            search.assert_awaited_once()
            send.assert_awaited_once()
            model.assert_awaited_once()
            preview = model.await_args.args[0][0]["content"][1]
            assert preview["image_format"] == "jpeg"
            assert base64.b64decode(preview["image_base64"]) not in inputs.values()
            assert provider.await_args.kwargs["source_image_bytes_list"] == [inputs["https://example.org/1.png"]]
            summary = (await plugin.workspace_task(task_id))["prepared_references"]
            assert summary == {"preset": "水彩", "count": 1, "sources": ["web"]}
            assert "prepared_references" not in await plugin._workspace().tasks.detail(task_id)
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_rotated_phone_photo_is_confined_to_its_numbered_column():
    buf = BytesIO()
    photo = Image.new("RGB", (150, 820), "red")
    exif = photo.getexif()
    exif[274] = 6
    photo.save(buf, "JPEG", exif=exif)
    candidate = ReferenceImage(buf.getvalue(), "web")
    first = ReferenceImage(image("blue"), "web")
    preview = recognition._comparison_preview([first, candidate, first])
    with Image.open(BytesIO(preview.raw)) as result:
        r, g, b = result.getpixel((305, 230))
        assert r < 245 and abs(r - g) < 12  # 旋转后不能覆盖相邻候选的背景
        assert result.getpixel((512, 230))[0] > 235
    part = recognition._visual_input(candidate.raw)
    with Image.open(BytesIO(base64.b64decode(part["image_base64"]))) as result:
        assert result.width > result.height and result.getexif().get(274, 1) == 1
    assert candidate.raw == buf.getvalue()


@pytest.mark.parametrize("output", [{"index": True}, {"index": -1}, {"index": 3}, {"index": 2, "matches": False}])
def test_comparison_must_specify_one_valid_index(output):
    ctx = SimpleNamespace(llm=SimpleNamespace(generate=AsyncMock(return_value=success(output))))
    refs = [ReferenceImage(image("red"), "web"), ReferenceImage(image("blue"), "web")]
    with pytest.raises(recognition.CandidateRecognitionError, match="编号"):
        asyncio.run(recognition.ReferenceRecognizer(ctx).choose(refs, need))


def test_retry_search_after_person_mismatch_keeps_distinct_urls_and_no_credentials(monkeypatch, caplog):
    async def run():
        config = cfg.DrawpicConfig()
        config.general.references.allow_web_material_search = True
        search = AsyncMock(side_effect=[
            {"results": [{"url": "https://site.org/p", "image": {"url": "https://site.org/bad", "originurl": "https://site.org/a.png"}}]},
            {"results": [{"url": "https://site.org/a.png"}, {"url": "https://site.org/duplicate.png"},
                         {"url": "https://site.org/b.png"}]},
        ])
        urls = []
        raw_a, raw_b = image("red"), image("blue")

        async def download(url, **kwargs):
            urls.append(url)
            if url.endswith("bad"):
                raise materials.ProviderResultError("HTTP 403 url=https://site.org/secret?sig=private")
            return raw_b if url.endswith("b.png") else raw_a

        monkeypatch.setattr(materials, "download_image", download)
        responses = [success({"matches": False}), success({"matches": True})]
        ctx = SimpleNamespace(logger=logging.getLogger("matcher"), web=SimpleNamespace(search=search),
                              llm=SimpleNamespace(generate=AsyncMock(side_effect=responses)))
        pending = await service.freeze_reference_request(
            ctx=ctx, config=config, store=None, streams=None, prompt="画甘雨", style="none", negative="",
            stream_id="", images=[], urls=[], options=service.ChatReferenceOptions(
                user_request="画甘雨", material_sources=["web"], web_reference_subject="甘雨",
            ),
        )
        result = await pending.prepare("retry-search")
        assert result.images == [raw_b]
        assert [call.args[0] for call in search.await_args_list] == ["甘雨 参考图", "甘雨"]
        assert urls.count("https://site.org/a.png") == 1
        assert "HTTP 403" in caplog.text and "secret" not in caplog.text and "private" not in caplog.text
        assert pending.sources._pending is None

    with caplog.at_level(logging.DEBUG, logger="matcher"):
        asyncio.run(run())


def test_versioned_subject_must_retain_real_mention_and_only_deduplicate_same_intent():
    ctx = SimpleNamespace(llm=SimpleNamespace(generate=AsyncMock(return_value=success({
        "chat_followup": False, "needs": [
            {"subject": "大肥鱼", "role": "identity", "web_search": True, "query": "蓝鲸"},
            {"subject": "大肥鱼", "role": "identity", "web_search": True},
            {"mention": "冬装", "role": "clothing", "web_search": True},
        ],
    }))))
    plan = asyncio.run(recognition.ReferenceRecognizer(ctx).needs("画冬装的大肥鱼"))
    assert [(i.subject, i.query, i.mention) for i in plan.needs] == [("大肥鱼",) * 3, ("冬装",) * 3]


def test_late_page_still_gets_a_download_slot_and_tasks_are_reclaimed(monkeypatch):
    async def run():
        release = asyncio.Event()
        cancelled = asyncio.Event()
        search = AsyncMock(return_value={"results": [
            {"url": "https://news.example/post", "content": "".join(f'<img src="/{i}.png">' for i in range(10))},
            {"url": "https://second.example/post"}, {"url": "https://slow.example/post"},
        ]})

        async def fetch(url):
            if url.startswith("https://second."):
                await release.wait()
                return {"content": '<img src="/matched.png">'}
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        async def download(url, **kwargs):
            return image_bytes() + url.encode()

        monkeypatch.setattr(materials, "download_image", download)
        ctx = SimpleNamespace(logger=logging.getLogger("test"), web=SimpleNamespace(search=search, fetch=fetch))
        source = materials.MaterialSource(ctx, cfg.DrawpicConfig())
        first = await source.web("角色图")
        assert 1 <= len(first) <= 3
        release.set()
        async with asyncio.timeout(2):
            second = await source.next_batch()
        assert second[0].url == "https://second.example/matched.png"
        await source.close_query()
        assert cancelled.is_set()

    asyncio.run(run())


@pytest.mark.parametrize(("text", "mode"), [
    ("画一座高山", "off"), ("@麦麦 画甘雨", "off"), ("Make the sky blue", "off"),
    ("画你自己", "required"), ("画麦麦在海边", "required"), ("自画像", "required"),
    ("画这位机器人", "auto"), ("给自己画张水彩肖像", "auto"), ("自拍", "auto"),
])
def test_studio_self_preview_matches_frozen_inputs(make_plugin, monkeypatch, text, mode):
    async def run():
        plugin = make_plugin()
        values = plugin.get_plugin_config_data()
        values["general"]["references"].update(self_reference_enabled=True, self_names=["麦麦"])
        plugin.set_plugin_config(values)
        await plugin.on_load()
        try:
            store = plugin._workspace().tasks.references
            own, uploaded = image("blue"), image("green")
            store.update(revision=0, operation="save", name="冬装", tags=["冬装"], raw=own)
            vision = AsyncMock(return_value=success({"subject": "other"}))
            provider = AsyncMock(return_value=[image_bytes()])
            monkeypatch.setattr(plugin.ctx.llm, "generate", vision)
            draw = plugin._require_draw_service()
            monkeypatch.setattr(draw, "_run_image_request_attempt", provider)
            preview = await plugin.workspace_reference_preview(json.dumps({
                "task_type": "edit_image", "prompt": text, "self_reference": "auto", "tags": ["冬装"],
            }))
            assert preview["self_mode"] == mode
            assert preview["self_images"] == ([] if mode == "off" else ["冬装"])
            vision.assert_not_called()
            if mode == "off":
                def unrelated(*args, **kwargs):
                    pytest.fail("普通编辑不能读取自我图库原图")
                monkeypatch.setattr(store, "read", unrelated)
                monkeypatch.setattr(store, "_read_content", unrelated)
            result = await plugin._workspace().tasks.submit(
                task_type="edit_image", prompt=text, origin="webui",
                source_images=[] if mode == "required" else [base64.b64encode(uploaded).decode()],
                reference_options_json=json.dumps({
                    "self_reference": "auto", "user_request": text, "self_reference_tags": ["冬装"],
                }),
            )
            await asyncio.gather(*tuple(draw.background_tasks))
            assert (await plugin.workspace_task(result["task_id"]))["status"] == "completed"
            assert provider.await_args.kwargs["source_image_bytes_list"] == [own if mode == "required" else uploaded]
            assert vision.await_count == int(mode == "auto")
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def user_picture(uid, color):
    return {
        "session_id": "actual-stream", "message_id": uid + "-image", "account_id": "robot",
        "message_info": {"user_info": {"user_id": uid}},
        "raw_message": [{"type": "image", "base64": base64.b64encode(image(color)).decode()}],
    }


@pytest.mark.parametrize("text", [
    "请把我刚才发的那张图改成水彩", "把我发的上一张图重绘一下", "用我上传的照片画个头像",
    "Repaint the image I just uploaded", "私が送った写真を水彩にして", "내가 보낸 사진을 수정해 줘",
])
def test_history_filters_sender_before_reading_group_images(text):
    author = user_picture("12345", "green")
    other = user_picture("67890", "red")
    bot = user_picture("robot", "blue")
    ctx = SimpleNamespace(call_capability=AsyncMock(return_value=[author, other, bot]))
    result = asyncio.run(chat.read_chat_materials(ctx, "actual-stream", message_limit=20,
                                                 previous_for=text, requester_id="12345"))
    assert [item.raw for item in result] == [image("green")]
    ctx.call_capability.return_value = [other, bot]
    assert asyncio.run(chat.read_chat_materials(ctx, "actual-stream", message_limit=20,
                                               previous_for=text, requester_id="12345")) == []
    ctx.call_capability.reset_mock()
    with pytest.raises(service.TaskRequestError, match="发件人"):
        asyncio.run(chat.read_chat_materials(ctx, "actual-stream", message_limit=20, previous_for=text))
    ctx.call_capability.assert_not_awaited()


@pytest.mark.parametrize("trusted", [True, False])
def test_sender_bound_history_and_no_persisted_request_text(make_plugin, monkeypatch, trusted):
    async def run():
        plugin = make_plugin()
        values = plugin.get_plugin_config_data()
        values["general"]["references"].update(allow_chat_material_search=True, allow_web_material_search=True)
        values["general"]["failure_reason_enabled"] = False
        plugin.set_plugin_config(values)
        await plugin.on_load()
        try:
            provide_streams(plugin, monkeypatch)
            sid, alice, bob = "actual-stream", "A" * 32, "C" * 32
            recent = AsyncMock(return_value=[user_picture(alice, "green"), user_picture(bob, "red")])
            provider = AsyncMock(return_value=[image_bytes()])
            send = AsyncMock(return_value=1)
            monkeypatch.setattr(plugin.ctx, "call_capability", recent)
            monkeypatch.setattr(plugin.ctx.llm, "generate", AsyncMock(side_effect=AssertionError("无需识别")))
            monkeypatch.setattr(plugin.ctx.web, "search", AsyncMock(side_effect=AssertionError("无需联网")))
            monkeypatch.setattr(plugin._require_stream_service(), "send_generated_images_with_fallback", send)
            draw = plugin._require_draw_service()
            monkeypatch.setattr(draw, "_run_image_request_attempt", provider)
            text = "把我刚发的图改成水彩，原话不落盘"
            message = {"session_id": sid, "raw_message": [{"type": "text", "data": text}]}
            if trusted:
                message["message_info"] = {"user_info": {"user_id": alice}}
            result = await plugin.handle_draw(
                "水彩", stream_id=sid, user_id=bob, group_id="B" * 32, platform="qq", message=message,
            )
            assert result["success"], result
            await asyncio.gather(*tuple(draw.background_tasks))
            state = await plugin.drawpic_task(result["task_id"])
            if trusted:
                assert state["status"] == "completed", state
                assert provider.await_args.kwargs["source_image_bytes_list"] == [image("green")]
                send.assert_awaited_once()
                assert recent.await_count == 1 and recent.await_args.args[0] == "message.get_recent"
            else:
                assert state["error"]["code"] == "MATERIAL_MISSING"
                recent.assert_not_awaited()
                provider.assert_not_awaited()
                send.assert_not_awaited()
            plugin.ctx.llm.generate.assert_not_awaited()
            plugin.ctx.web.search.assert_not_awaited()
            assert "原话不落盘" not in plugin._task_store.path.read_text("utf-8")
            assert "user_request" not in plugin._task_store.get_task(result["task_id"]).submission["reference_options"]
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_chat_delivery_discards_raw_api_request_but_keeps_signature(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:
            provide_streams(plugin, monkeypatch)
            monkeypatch.setattr(plugin._require_stream_service(), "send_generated_images_with_fallback", AsyncMock(return_value=1))
            draw = plugin._require_draw_service()
            provider = AsyncMock(return_value=[image_bytes()])
            monkeypatch.setattr(draw, "_run_image_request_attempt", provider)
            params = dict(prompt="山", stream_id="actual-stream", request_id="local-redaction")
            first = await plugin.drawpic_submit(**params, reference_options={"user_request": "private-message-one"})
            assert first["accepted"]
            await asyncio.gather(*tuple(draw.background_tasks))
            second = await plugin.drawpic_submit(**params, reference_options={"user_request": "private-message-two"})
            assert not second["accepted"] and second["error"]["code"] == "REQUEST_ID_CONFLICT"
            assert "private-message" not in plugin._task_store.path.read_text("utf-8")
            provider.assert_awaited_once()
        finally:
            await plugin.on_unload()

    asyncio.run(run())
