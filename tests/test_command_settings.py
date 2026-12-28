"""命令设置落盘不占用事件循环，强制 NAI 文生图不丢弃源图。"""

from importlib import import_module
from threading import get_ident
from unittest.mock import AsyncMock
from test_api_settings import provide_streams
from test_workspace import _PACKAGE, image_bytes, make_plugin as make_plugin
import asyncio
import base64
import json
import pytest


@pytest.mark.parametrize("command,quota", [
    ("兼容模式 images_api", False), ("nai 模式 furry", False), ("nai 画师 artist:fixture", False),
    ("设置 群聊 12345 10", True),
])
def test_command_settings_persist_off_event_loop(make_plugin, monkeypatch, command, quota):
    async def run():
        plugin = make_plugin()
        values = plugin.get_plugin_config_data()
        values["general"]["permission_enabled"] = False
        plugin.set_plugin_config(values)
        await plugin.on_load()
        try:
            provide_streams(plugin, monkeypatch)
            monkeypatch.setattr(plugin, "_send_command_reply", AsyncMock(return_value=True))
            owner = plugin._usage_store if quota else plugin
            method = "adjust_remaining" if quota else "_set_session_preference"
            original, loop_thread, writes = getattr(owner, method), get_ident(), []

            def write(*args, **kwargs):
                assert get_ident() != loop_thread, "设置落盘不能阻塞事件循环"
                result = original(*args, **kwargs)
                writes.append(result)
                return result

            monkeypatch.setattr(owner, method, write)
            result = await plugin.handle_draw_command(
                stream_id="actual-stream", user_id="A" * 32, group_id="B" * 32, platform="qq",
                matched_groups={"content": command},
            )
            assert result[0] and len(writes) == 1
            if quota:
                assert writes[0] == 10
            else:
                expected_field = "openai_compatibility_mode" if command.startswith("兼容模式") else (
                    "novelai_mode" if "模式" in command else "novelai_artist_tags"
                )
                assert writes[0][expected_field] == command.rsplit(" ", 1)[1]
        finally:
            await plugin.on_unload()
    asyncio.run(run())


@pytest.mark.parametrize("invocation", ["tool", "文生图", "图生图", "风格 none", "nai 文生图"])
@pytest.mark.parametrize("stage", ["submit", "background"])
@pytest.mark.parametrize("notify", [False, True])
def test_failure_notification_setting_exempts_only_commands(make_plugin, monkeypatch, invocation, stage, notify):
    """工具失败受开关控制；各类命令在受理前和后台失败时都通知一次。"""
    async def run():
        plugin = make_plugin()
        values = plugin.get_plugin_config_data()
        values["general"].update(failure_reason_enabled=notify, command_reply_mode="文本")
        values["novelai"].update(api_key="fixture-nai-key", models=["nai-diffusion-4-5-full"])
        plugin.set_plugin_config(values)
        await plugin.on_load()
        try:
            provide_streams(plugin, monkeypatch)
            service = plugin._require_draw_service()
            send = AsyncMock(return_value=True)
            monkeypatch.setattr(plugin._require_stream_service(), "send_text_with_fallback", send)
            source_type = import_module(f"{_PACKAGE}.src.maimai_drawpic.interfaces.chat.message_images").SourceImageInput
            sources = [source_type(base64.b64encode(image_bytes()).decode("ascii"))] if invocation == "图生图" else []
            monkeypatch.setattr(plugin, "_collect_forced_command_source_images", AsyncMock(return_value=(sources, [], "")))
            monkeypatch.setattr(plugin, "_collect_optional_command_source_images", AsyncMock(return_value=([], [], "")))
            if stage == "submit":
                monkeypatch.setattr(plugin, "_start_background_image_request", AsyncMock(side_effect=ValueError("fixture failure")))
            else:
                monkeypatch.setattr(service, "_run_image_request_attempt", AsyncMock(side_effect=ValueError("fixture failure")))
            context = dict(stream_id="actual-stream", user_id="A" * 32, group_id="B" * 32, platform="qq")
            if invocation == "tool":
                result = await plugin.handle_draw(prompt="cat", **context)
                accepted = result["success"]
            else:
                result = await plugin.handle_draw_command(matched_groups={"content": f"{invocation} cat"}, **context)
                accepted = result[0]
            assert accepted == (stage == "background")
            if stage == "background":
                await asyncio.gather(*tuple(service.background_tasks))
                record = plugin._task_store.snapshot()[0]
                assert record["status"] == "failed" and "fixture failure" in record["message"]
            else:
                assert plugin._task_store.get_task_count() == 0
            assert send.await_count == int(invocation != "tool" or notify)
        finally:
            await plugin.on_unload()
    asyncio.run(run())


@pytest.mark.parametrize("has_source", [False, True])
def test_forced_novelai_draw_rejects_sources_before_admission(make_plugin, monkeypatch, has_source):
    async def run():
        plugin = make_plugin()
        values = plugin.get_plugin_config_data()
        values["novelai"].update(api_key="fixture-nai-key", models=["nai-diffusion-4-5-full"])
        plugin.set_plugin_config(values)
        await plugin.on_load()
        try:
            monkeypatch.setattr(plugin, "_collect_optional_command_source_images", AsyncMock(
                return_value=([image_bytes()] if has_source else [], [""] if has_source else [], "fixture-message")
            ))
            start = AsyncMock(return_value={"task_id": "abcdef123456"})
            notice = AsyncMock()
            monkeypatch.setattr(plugin, "_start_background_image_request", start)
            monkeypatch.setattr(plugin, "_send_draw_failure_notice", notice)
            result = await plugin._handle_novelai_command(
                rest_payload="文生图 一只猫", message={},
                session_preference={"model": "", "novelai_mode": "", "novelai_artist_tags": ""},
                stream_id="actual-stream", user_id="A" * 32, group_id="B" * 32, platform="qq",
            )
            if has_source:
                assert not result[0] and "不能附带或引用图片" in notice.call_args.kwargs["reason"]
                start.assert_not_awaited()
            else:
                assert result[0] and start.await_count == 1
                assert start.call_args.kwargs["source_image_bytes_list"] == []
            assert plugin._task_store.get_task_count() == 0
        finally:
            await plugin.on_unload()
    asyncio.run(run())


async def _command(plugin, command):
    return await plugin.handle_draw_command(
        stream_id="actual-stream", user_id="A" * 32, group_id="B" * 32, platform="qq",
        matched_groups={"content": command},
    )


@pytest.mark.parametrize("command,expected", [
    ("状态", "当前首选模型：未配置"), ("模型", "暂无可用模型"), ("nai", "当前 NAI 模型：未配置"),
    ("图生图 改成红色", "可用图片模型"), ("nai 一只猫", "NovelAI 平台未启用"),
])
def test_commands_without_platform_never_start_rendering(make_plugin, monkeypatch, command, expected):
    async def run():
        plugin = make_plugin(False)
        await plugin.on_load()
        try:
            provide_streams(plugin, monkeypatch)
            reply, notice = AsyncMock(), AsyncMock()
            monkeypatch.setattr(plugin, "_send_command_reply", reply)
            monkeypatch.setattr(plugin, "_send_draw_failure_notice", notice)
            result = await _command(plugin, command)
            assert result[0] == (command in {"状态", "模型", "nai"})
            assert reply.await_count + notice.await_count == 1
            body = reply.await_args.kwargs["body"] if reply.await_count else notice.await_args.kwargs["reason"]
            assert expected in body and plugin._task_store.get_task_count() == 0
        finally:
            await plugin.on_unload()
    asyncio.run(run())


@pytest.mark.parametrize("command", [
    "模型 1", "兼容模式 images_api", "nai 模式 furry", "nai 画师 artist:fixture",
    "nai 模型 novelai/nai-diffusion-4-5-full", "设置 群聊 12345 10",
])
def test_command_store_failure_acknowledged_once(make_plugin, monkeypatch, command):
    async def run():
        plugin = make_plugin()
        values = plugin.get_plugin_config_data()
        values["general"].update(permission_enabled=False, failure_reason_enabled=False)
        values["novelai"].update(api_key="fixture-nai-key", models=["nai-diffusion-4-5-full"])
        plugin.set_plugin_config(values)
        await plugin.on_load()
        try:
            provide_streams(plugin, monkeypatch)
            reply, writes = AsyncMock(), []

            def write(*args, **kwargs):
                writes.append(1)
                raise OSError("fixture-private-path")

            if command.startswith("nai 模型 "):
                effective = "nai 模型 " + plugin._require_router().get_novelai_models()[0]
            else:
                effective = command
            monkeypatch.setattr(plugin, "_send_command_reply", reply)
            monkeypatch.setattr(plugin, "_set_session_preference", write)
            monkeypatch.setattr(plugin._usage_store, "adjust_remaining", write)
            result = await _command(plugin, effective)
            assert not result[0] and writes == [1] and reply.await_count == 1
            assert "失败" in reply.await_args.kwargs["title"]
            assert "存储" in reply.await_args.kwargs["body"] and "fixture-private-path" not in str(reply.await_args)
        finally:
            await plugin.on_unload()
    asyncio.run(run())


def test_status_and_novelai_commands_use_selected_instance(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        values = plugin.get_plugin_config_data()
        values["general"].update(permission_enabled=False)
        plugin.set_plugin_config(values)
        await plugin.on_load()
        try:
            provide_streams(plugin, monkeypatch)
            reply = AsyncMock()
            monkeypatch.setattr(plugin, "_send_command_reply", reply)
            for name, steps, mode in [("First", 19, "anime"), ("Second", 23, "background")]:
                result = await plugin.workspace_provider_save(json.dumps({
                    "name": name, "kind": "novelai", "config": {
                        "api_key": "fixture-key", "models": ["nai-diffusion-4-5-full"],
                        "default_artist_tags": "artist:" + name, "steps": steps, "default_mode": mode,
                    },
                }), plugin._platform_store.revision)
                assert not result.get("__workspace_error__")
            router = plugin._require_router()
            primary, secondary = router.get_novelai_models()
            router.config.general.fallback_models = ["gone/model", secondary]
            assert (await _command(plugin, "nai 模型 " + primary))[0]
            for command in ["状态", "模型"]:
                assert (await _command(plugin, command))[0]
                body = reply.await_args.kwargs["body"]
                assert f"生图备选模型：{secondary}" in body and "gone/model" in body
                if command == "状态":
                    assert "artist:First" in body and "artist:Second" not in body
            for name, model, steps, mode in [("First", primary, 19, "anime"), ("Second", secondary, 23, "background")]:
                assert (await _command(plugin, "nai 模型 " + model))[0]
                assert (await _command(plugin, "nai"))[0]
                body = reply.await_args.kwargs["body"]
                assert f"当前 NAI 模型：{model}" in body and f"steps={steps}" in body
                assert f"artist:{name}" in body and "mode：" + mode in body
                for command, expected in [("nai 画师 跟随", "artist:" + name), ("nai 模式 跟随", mode)]:
                    assert (await _command(plugin, command))[0]
                    assert expected in reply.await_args.kwargs["body"]
        finally:
            await plugin.on_unload()
    asyncio.run(run())


def test_command_uses_only_positive_prompt_for_reference_selection(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        values = plugin.get_plugin_config_data()
        values["general"]["references"].update(
            self_reference_enabled=True, allow_web_material_search=True, allow_chat_material_search=True,
        )
        plugin.set_plugin_config(values)
        await plugin.on_load()
        try:
            provide_streams(plugin, monkeypatch)
            draw = plugin._require_draw_service()
            store = plugin._workspace().tasks.references
            store.update(revision=0, operation="save", name="默认", tags=[], raw=image_bytes())
            monkeypatch.setattr(plugin, "_collect_optional_command_source_images", AsyncMock(return_value=([], [], "")))
            monkeypatch.setattr(plugin._require_stream_service(), "send_text_with_fallback", AsyncMock(return_value=True))
            vision, provider = AsyncMock(), AsyncMock(side_effect=ValueError("planned stop before generation"))
            monkeypatch.setattr(plugin.ctx.llm, "generate", vision)
            monkeypatch.setattr(draw, "_run_image_request_attempt", provider)
            result = await _command(plugin, "风格 none 自画像 --反向 搜原神甘雨 和刚才的图合照")
            assert result[0]
            await asyncio.gather(*tuple(draw.background_tasks))
            vision.assert_not_called()
            assert provider.await_count == 1
            assert provider.await_args.kwargs["source_image_bytes_list"] == [image_bytes()]
        finally:
            await plugin.on_unload()
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["attachment", "reply", "expired", "none", "wrong_room"])
def test_qq_command_modes_validate_actual_images_before_submission(make_plugin, monkeypatch, kind):
    """同条消息、明确回复和已失效图片应在命令层决定是否可提交。"""
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        media = import_module(f"{_PACKAGE}.src.maimai_drawpic.interfaces.chat.message_images")
        media.clear_source_image_cache()
        try:
            provide_streams(plugin, monkeypatch)
            start, reply = AsyncMock(), AsyncMock()
            monkeypatch.setattr(plugin, "_start_background_image_request", start)
            monkeypatch.setattr(plugin, "_send_command_reply", reply)
            info = dict(stream_id="actual-stream", user_id="A" * 32, group_id="B" * 32, platform="qq")
            source = image_bytes("red")
            url = "https://media.example.test/fixture.png"
            image = {"type": "image", "binary_data_base64": base64.b64encode(source).decode(), "data": {"url": url}}
            current = {"session_id": "actual-stream", "message_id": "request", "raw_message": []}
            if kind in {"attachment", "wrong_room"}:
                current["raw_message"].append(image)
            if kind == "wrong_room":
                current["session_id"] = "other-room"
            if kind in {"reply", "expired"}:
                current["raw_message"].append({"type": "reply", "data": {"target_message_id": "original"}})

            async def lookup(name, **kwargs):
                if name == "image.get_by_hash":
                    assert kind == "expired" and kwargs["hash"] == "e" * 64
                    return {"success": True, "image": None}
                assert name == "message.get_by_id" and kwargs["chat_id"] == "actual-stream"
                if kwargs["message_id"] == "request":
                    return {"success": True, "message": current}
                assert kwargs["message_id"] == "original"
                segment = {"type": "image", "hash": "e" * 64} if kind == "expired" else image
                return {"success": True, "message": {
                    "session_id": "actual-stream", "message_id": "original", "raw_message": [segment],
                }}

            monkeypatch.setattr(plugin.ctx, "call_capability", lookup)
            for command in ("文生图", "图生图"):
                ok, reason, _ = await plugin.handle_draw_command(
                    message=current, matched_groups={"content": command + " 小猫"}, **info,
                )
                allowed = kind == "none" if command == "文生图" else kind in {"attachment", "reply"}
                assert ok is allowed, reason
                if allowed:
                    start.assert_awaited_once()
                    params = start.await_args.kwargs
                    assert params["from_command"] and params["prompt"] == "小猫"
                    if command == "图生图":
                        assert params["source_image_bytes_list"] == [source]
                        assert params["source_image_urls"] == [url]
                    else:
                        assert not params.get("source_image_bytes_list")
                    reply.assert_not_awaited()
                else:
                    start.assert_not_awaited()
                    if kind != "wrong_room":
                        reply.assert_awaited_once()
                start.reset_mock()
                reply.reset_mock()
        finally:
            media.clear_source_image_cache()
            await plugin.on_unload()

    asyncio.run(run())
