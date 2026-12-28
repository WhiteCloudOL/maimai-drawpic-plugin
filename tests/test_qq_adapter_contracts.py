"""官方 QQ / SnowLuma-NapCat 统一适配器的标准消息与 SDK 发送契约。

对照上游 QQ 12a3194 与 SnowLuma a93a0ad；不运行网关或连接真实 QQ。
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from test_drawing_client import DrawingClient, LocalAPI, module
from test_workspace import image_bytes, make_plugin as make_plugin
import asyncio
import base64
import pytest


images = module("interfaces.chat.message_images")
ChatStreamService = module("application.chat.service").ChatStreamService
Unconfirmed = module("application.chat.types").ImageDeliveryUnconfirmedError


@pytest.mark.parametrize("adapter,user_id,group_id", [
    ("qq_official", "41B8E83007B26E6011F3243A5D8ECB3A", "FAE50782C3464EBBCC519DF38F294422"),
    ("qq_official_private", "41B8E83007B26E6011F3243A5D8ECB3A", ""),
    ("qq_official_mapped", "12345", "67890"),
    ("snowluma", "12345", "67890"),
    ("napcat", "12345", "67890"),
])
def test_standard_inbound_identity_images_and_command_prefix(make_plugin, adapter, user_id, group_id):
    message = {
        "message_id": f"{adapter}-fixture", "session_id": "host-owned-session", "platform": "qq",
        "message_info": {"user_info": {"user_id": user_id},
                         "additional_config": {"self_id": "account", "platform_io_account_id": "shared-account"}},
        "raw_message": [
            {"type": "at", "data": {"target_user_id": "bot"}},
            {"type": "text", "data": "/绘图 图生图 一只猫"},
            {"type": "image", "data": "", "binary_data_base64": base64.b64encode(image_bytes()).decode("ascii")},
        ],
    }
    if group_id:
        message["message_info"]["group_info"] = {"group_id": group_id}
    plugin = make_plugin()
    context = plugin._extract_runtime_context(kwargs={"message": message})
    assert context == {"stream_id": "host-owned-session", "platform": "qq", "user_id": user_id, "group_id": group_id}
    assert plugin._extract_text_command_from_raw_message(message) == "/绘图 图生图 一只猫"
    source = images.extract_source_images_from_message(message)
    assert len(source) == 1 and images.decode_image_base64(source[0].base64_data) == image_bytes()
    assert source[0].url == ""  # 两个适配器当前均未在标准图片段中保留原始 URL。


def test_snowluma_quote_lookup_is_scoped_and_does_not_use_preview_as_image():
    async def run():
        images.clear_source_image_cache()
        calls = []
        quoted = {"message_id": "-123456", "raw_message": [{
            "type": "image", "data": "", "binary_data_base64": base64.b64encode(image_bytes()).decode("ascii"),
        }]}
        command = {"raw_message": [{"type": "reply", "data": {
            "target_message_id": "-123456", "target_message_content": "[图片描述：一只猫]",
        }}]}

        async def lookup(capability, **kwargs):
            calls.append((capability, kwargs))
            return {"success": True, "message": quoted}

        ctx = SimpleNamespace(call_capability=lookup)
        try:
            result = await images.collect_command_source_image_inputs(ctx, "actual-session", command)
            assert len(result) == 1 and images.decode_image_base64(result[0].base64_data) == image_bytes()
            assert calls == [("message.get_by_id", {"message_id": "-123456", "chat_id": "actual-session", "include_binary_data": False})]
            assert images.extract_source_images_from_message(command) == []
            # 官方适配器尚未输出引用段，插件不能从图片描述或用户文本伪造引用图。
            assert images.extract_reply_target_message_ids({"raw_message": [{"type": "text", "data": "[图片]"}]}) == []
        finally:
            images.clear_source_image_cache()
    asyncio.run(run())


@pytest.mark.parametrize("outcome", [False, {"sent": False, "message_id": None}, TimeoutError("fixture timeout")])
def test_unconfirmed_multi_image_never_switches_route_or_resends(outcome):
    async def run():
        send = AsyncMock(side_effect=[True, outcome] if isinstance(outcome, Exception) else None)
        if not isinstance(outcome, Exception):
            send.side_effect = [True, outcome]
        service = ChatStreamService(SimpleNamespace(send=SimpleNamespace(image=send), logger=Mock()))
        service.resolve_live_stream_id = AsyncMock(side_effect=["original-session", "different-account-session"])
        with pytest.raises(Unconfirmed) as raised:
            await service.send_generated_images_with_fallback("original-session", [image_bytes()] * 3)
        assert raised.value.sent_count == 1
        assert send.await_count == 2 and service.resolve_live_stream_id.await_count == 1
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["image", "text"])
def test_single_reply_unconfirmed_is_not_retried(kind):
    async def run():
        sender = SimpleNamespace(image=AsyncMock(return_value=False), text=AsyncMock(return_value=False))
        service = ChatStreamService(SimpleNamespace(send=sender, logger=Mock()))
        service.resolve_live_stream_id = AsyncMock(side_effect=["actual-session", "other-session"])
        if kind == "image":
            assert not await service.send_image_bytes_with_fallback(image_bytes(), "actual-session")
        else:
            assert not await service.send_text_with_fallback("fixture", "actual-session")
        assert getattr(sender, kind).await_count == 1
        assert service.resolve_live_stream_id.await_count == 1
    asyncio.run(run())


def test_public_api_uses_existing_session_across_qq_accounts(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:
            async def streams(platform="qq"):
                return {"success": True, "streams": [
                    {"session_id": "wrong-account", "platform": "qq", "user_id": "12345", "group_id": "67890"},
                    {"session_id": "correct-account", "platform": "qq", "user_id": "12345", "group_id": "67890"},
                ]}

            monkeypatch.setattr(plugin.ctx.chat, "get_all_streams", streams)
            sent = AsyncMock(return_value=True)
            monkeypatch.setattr(plugin.ctx.send, "image", sent)

            async def generate(**kwargs):
                return [image_bytes()]

            monkeypatch.setattr(plugin._require_draw_service(), "_run_image_request_attempt", generate)
            result = await DrawingClient(LocalAPI(plugin), poll_interval=0.001).generate(
                "cat", request_id="qq-account-request", stream_id="correct-account", wait_seconds=3,
            )
            assert result.status == "completed" and result.delivery["status"] == "sent"
            assert sent.await_count == 1 and sent.call_args.args[1] == "correct-account"
        finally:
            await plugin.on_unload()
    asyncio.run(run())


def test_sdk_context_requires_original_stream_or_unique_existing_target(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        service = ChatStreamService(plugin.ctx)
        session_like_openid = "a" * 32
        rows = [
            {"session_id": "A", "platform": "qq", "account_id": "first", "group_id": "600", "user_id": "101"},
            {"session_id": "B", "platform": "qq", "account_id": "second", "group_id": "600", "user_id": "102"},
            {"session_id": "C", "platform": "qq", "account_id": "first", "user_id": "103"},
            {"session_id": "D", "platform": "qq", "user_id": session_like_openid},
            {"session_id": "E", "platform": "other", "user_id": "103"},
        ]
        calls = []

        async def rpc(method, **kwargs):
            calls.append((method, kwargs))
            assert method in {"chat.get_all_streams", "chat.get_group_streams", "chat.get_private_streams"}
            return {"success": True, "streams": rows}

        monkeypatch.setattr(plugin.ctx, "call_capability", rpc)
        assert await service.resolve_live_stream_context("B", "109", "600") == {
            "stream_id": "B", "platform": "qq", "group_id": "600", "user_id": "109",
        }
        assert not await service.resolve_live_stream_id("", "109", "600")
        assert not await service.resolve_live_stream_id("A", "109", "601")
        assert not await service.resolve_live_stream_id("C", "104")
        assert not await service.resolve_live_stream_id("D", group_id="600")
        assert not await service.resolve_live_stream_id("gone-session", "103")
        assert not await service.resolve_live_stream_id(session_like_openid)
        assert not await service.existing_stream_context("")
        assert await service.resolve_live_stream_id("", "103") == "C"
        assert await service.resolve_live_stream_id("", session_like_openid) == "D"
        assert not await service.resolve_live_stream_id("E", "103")
        assert await service.resolve_live_stream_id("E", "103", platform="other") == "E"
        assert (await service.existing_stream_context("B"))["user_id"] == ""
        rows.pop(0)
        assert await service.resolve_live_stream_id("", "109", "600") == "B"
        assert not await service.resolve_live_stream_id("A", "109", "600")
        assert {name for name, _ in calls} == {"chat.get_group_streams", "chat.get_private_streams", "chat.get_all_streams"}

    asyncio.run(run())


@pytest.mark.parametrize("response", [
    {"success": False, "streams": [{"session_id": "A", "platform": "qq", "user_id": "111"}]},
    {"success": True, "result": {"success": False, "streams": [{"session_id": "A", "platform": "qq"}]}},
    {"success": True, "streams": [{"session_id": "A", "platform": "qq", "group_id": "321", "chat_type": "private"}]},
    {"success": True, "streams": [{"session_id": "A", "platform": "qq", "stream_id": "B"}]},
])
def test_rejected_or_conflicting_stream_does_not_send_or_log_reply(make_plugin, monkeypatch, response):
    async def run():
        plugin = make_plugin()
        rpc = AsyncMock(return_value=response)
        monkeypatch.setattr(plugin.ctx, "call_capability", rpc)
        service = ChatStreamService(SimpleNamespace(chat=plugin.ctx.chat, logger=Mock(), send=Mock()))
        assert not await service.send_text_with_fallback("消息不应出现在日志中", "A")
        assert "消息不应出现在日志中" not in str(service.ctx.logger.mock_calls)
        service.ctx.send.text.assert_not_called()
        rpc.assert_awaited_once_with("chat.get_all_streams", platform="qq")
    asyncio.run(run())


def test_task_status_isolated_by_stream_even_for_same_user_and_group(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:
            rows = [{"session_id": sid, "platform": "qq", "group_id": "600", "user_id": "102"} for sid in ("A", "B")]
            monkeypatch.setattr(plugin.ctx.chat, "get_all_streams", AsyncMock(return_value={"success": True, "streams": rows}))
            service = plugin._require_draw_service()
            store = plugin._task_store
            ids = []
            for session in ("A", "B"):
                key = service.build_session_key(session, "109", "600", "qq")
                task = store.create_task(session_key=key, stream_id=session, task_type="draw", prompt="fixture",
                                         model="demo", provider="openai", message="受理")
                ids.append(task.task_id)
            info = {"stream_id": "A", "chat_id": "A", "group_id": "600", "user_id": "109", "platform": "qq"}
            assert (await plugin.handle_draw_status(**info))["task_id"] == ids[0]
            assert not (await plugin.handle_draw_status(**info, task_id=ids[1]))["success"]
            assert not (await plugin.handle_draw_status(**{**info, "user_id": "102"}))["success"]
            for code, status in (("UPSTREAM_UNCONFIRMED", "unconfirmed"), ("CANCELLED", "cancelled")):
                store.update_task(ids[0], status="failed", message="请先核实", error={"code": code, "message": "请先核实"})
                response = await plugin.handle_draw_status(**info)
                assert response["status"] == status and "绘图任务失败" not in response["message"]
                assert response["is_finished"] and not response["should_wait"]
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_explicit_message_overrides_unrelated_attachment_and_rejects_stale_rpc_reply():
    async def run():
        images.clear_source_image_cache()
        raw = lambda color: {"type": "image", "base64": base64.b64encode(image_bytes(color)).decode("ascii")}
        current = {"session_id": "room", "message_id": "10", "raw_message": [raw("blue")]}
        expected = {"session_id": "room", "message_id": "7", "raw_message": [raw("navy")]}
        rpc = AsyncMock(return_value={"success": True, "message": expected})
        ctx = SimpleNamespace(call_capability=rpc)
        try:
            inputs, mid = await images.find_source_image_inputs(ctx, "room", source_message_id="7", current_message=current)
            assert mid == "7" and await images.decode_source_images(inputs) == [image_bytes("navy")]
            rpc.return_value = {"success": False, "message": {**expected, "message_id": "8"}}
            with pytest.raises(ValueError, match="指定消息"):
                await images.find_source_image_inputs(ctx, "room", source_message_id="8", current_message=current)
            with pytest.raises(ValueError, match="最多"):
                await images.collect_command_source_image_inputs(ctx, "room", {"raw_message": [
                    raw(f"#{n:06x}") for n in range(9)
                ]})
            with pytest.raises(ValueError, match="真实图片"):
                await images.collect_command_source_image_inputs(ctx, "room", {"raw_message": [
                    raw("navy"), {"type": "image", "base64": "YWJj"}
                ]})
        finally:
            images.clear_source_image_cache()
    asyncio.run(run())


def test_tool_uses_host_anchor_and_rejects_conflicting_streams_before_reading_images(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        context = {"stream_id": "a", "chat_id": "a", "group_id": "13", "user_id": "11", "platform": "qq"}
        invoke = AsyncMock(return_value={"success": True})
        notify = AsyncMock()
        monkeypatch.setattr(plugin, "_start_background_image_request", invoke)
        monkeypatch.setattr(plugin, "_send_invocation_failure_notice", notify)
        for mismatch in ({"chat_id": "b"}, {"message": {"session_id": "c"}}):
            for tool in (plugin.handle_draw, plugin.handle_edit_image, plugin.handle_styled_draw):
                assert not (await tool(prompt="fixture", **{**context, **mismatch}))["success"]
        invoke.assert_not_awaited()
        notify.assert_not_awaited()
        for bad in ({}, {"prompt": 12}, {"prompt": None}):
            assert not (await plugin.handle_draw(**context, **bad))["success"]
        assert notify.await_count == 3
        invoke.assert_not_awaited()
        assert (await plugin.handle_draw(prompt="fixture", model=None, negative_prompt=None, **context))["success"]
        assert invoke.await_args.kwargs["user_id"] == "11" and invoke.await_args.kwargs["group_id"] == "13"
        assert not invoke.await_args.kwargs["requested_model"] and not invoke.await_args.kwargs["request_negative_prompt"]

    asyncio.run(run())


def test_status_progress_recheck_delay_and_delivery_match_integration(make_plugin, monkeypatch):
    from datetime import datetime, timedelta

    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:
            info = {"stream_id": "A", "group_id": "600", "user_id": "109", "platform": "qq"}
            streams = [{"session_id": "A", "platform": "qq", "group_id": "600", "user_id": "109"}]
            monkeypatch.setattr(plugin.ctx.chat, "get_all_streams", AsyncMock(return_value={"success": True, "streams": streams}))
            service = plugin._require_draw_service()
            store = plugin._task_store
            task = store.create_task(
                session_key=service.build_session_key(**info), stream_id="A", task_type="draw",
                prompt="fixture", model="demo", provider="openai", message="受理",
            )
            current = store.update_task(task.task_id, status="running", message="正在查找当前会话的前图")
            current.last_status_query_at = datetime.now() - timedelta(minutes=2)
            writes = Mock(wraps=store.save)
            monkeypatch.setattr(store, "save", writes)
            for _ in range(2):
                progress = await plugin.handle_draw_status(**info)
                assert progress["should_wait"] and not progress["is_finished"]
                assert progress["next_check_after_seconds"] == 20
                assert "正在查找当前会话的前图" in progress["message"] and "20 秒" in progress["message"]
                assert "仍在生成" not in progress["message"]
            writes.assert_not_called()
            command = module("interfaces.chat.texts")
            for expected, missing, outcome, summary in (
                (2, False, "partial", "仅发送 1/2 张"),
                (2, True, "unconfirmed", "送达未确认"),
                (0, False, "unconfirmed", "送达未确认"),
                (1, False, "sent", "已完成"),
            ):
                record = store.update_task(
                    task.task_id, status="completed", message="图片已生成，送达未确认" if missing else "已生成",
                    generated_count=2, expected_delivery_count=expected, sent_count=1, delivery_unconfirmed=missing,
                )
                tool = await plugin.handle_draw_status(**info)
                api = await plugin.drawpic_task(task.task_id)
                assert api["delivery"]["status"] == outcome and api["delivery"]["sent_count"] == 1
                assert summary in command._format_task(record)
                if expected:
                    assert summary in tool["message"]
                else:
                    assert "无法确认是否全部送达" in tool["message"]
                assert tool["is_finished"] and not tool["should_wait"] and tool["next_check_after_seconds"] == 0
                assert tool["delivery_unconfirmed"] is (outcome == "unconfirmed")
        finally:
            await plugin.on_unload()

    asyncio.run(run())
