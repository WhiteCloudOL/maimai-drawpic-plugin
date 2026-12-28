"""Lifecycle and settlement regressions, using only temporary storage and mocks."""

from dataclasses import fields
from threading import Event
from unittest.mock import AsyncMock, Mock
import asyncio
import importlib
import json

import pytest

from test_workspace import _PACKAGE, image_bytes, make_plugin


def module(name):
    return importlib.import_module(f"{_PACKAGE}.src.maimai_drawpic.{name}")


async def configured_plugin(make_plugin, monkeypatch, *, mock_notice=True):
    plugin = make_plugin()
    config = plugin.get_plugin_config_data()
    config["general"].update(private_quota_enabled=True, private_quota_period="daily", private_default_quota=1)
    plugin.set_plugin_config(config)
    await plugin.on_load()

    async def context(**kwargs):
        return {"stream_id": "mock-stream", "user_id": "12345678", "group_id": "", "platform": "qq"}

    async def notice(**kwargs):
        return None

    async def streams(**kwargs):
        return {"success": True, "streams": [await context()]}

    monkeypatch.setattr(plugin._require_stream_service(), "resolve_live_stream_context", context)
    monkeypatch.setattr(plugin.ctx.chat, "get_all_streams", streams)
    if mock_notice:
        monkeypatch.setattr(plugin, "_send_draw_failure_notice", notice)
    return plugin


def remaining(plugin):
    return plugin._usage_store.get_remaining("qq:user:12345678", period="daily", default_quota=1)


def block_stage(plugin, service, monkeypatch, stage):
    entered, release = Event(), Event()
    if stage == "persist":
        create = plugin._task_store.create_task

        def persist(**kwargs):
            record = create(**kwargs)
            entered.set()
            assert release.wait(5)
            return record

        monkeypatch.setattr(plugin._task_store, "create_task", persist)
    else:
        async def block(*args, **kwargs):
            entered.set()
            await asyncio.to_thread(release.wait, 5)
            if stage == "stream":
                return {"stream_id": "mock-stream", "user_id": "12345678", "group_id": "", "platform": "qq"}

        if stage == "stream":
            monkeypatch.setattr(service.stream_service, "resolve_live_stream_context", block)
        else:
            monkeypatch.setattr(service, "review_prompt_or_raise", block)
    return entered, release


@pytest.mark.parametrize("stage", ["stream", "review", "persist"])
def test_refresh_preserves_submitting_service_for_cancel(make_plugin, monkeypatch, stage):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch)
        old = plugin._require_draw_service()
        entered, release = block_stage(plugin, old, monkeypatch, stage)
        generating = asyncio.Event()

        async def generate(**kwargs):
            generating.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(old, "_run_image_request_attempt", generate)
        incoming = asyncio.create_task(plugin._start_background_image_request(prompt="cat", stream_id="mock-stream"))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            await plugin._workspace_service.refresh()
            assert plugin._draw_service is not old
            assert old in module("application.workspace.lifecycle").active_services(plugin)
            release.set()
            receipt = await incoming
            await asyncio.wait_for(generating.wait(), 5)
            await plugin._workspace_service.tasks.cancel(receipt["task_id"])
            assert not old.background_tasks
            assert remaining(plugin) == 1
            assert plugin._task_store.get_task(receipt["task_id"]).error["code"] == "CANCELLED"
        finally:
            release.set()
            if not incoming.done():
                incoming.cancel()
            await asyncio.gather(incoming, return_exceptions=True)
            await plugin.on_unload()
    asyncio.run(run())


@pytest.mark.parametrize("stage", ["stream", "review", "persist"])
def test_unload_drains_inflight_submission_before_return(make_plugin, monkeypatch, stage):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch)
        old = plugin._require_draw_service()
        entered, release = block_stage(plugin, old, monkeypatch, stage)
        calls = []

        async def generate(**kwargs):
            calls.append(kwargs)
            return [image_bytes()]

        monkeypatch.setattr(old, "_run_image_request_attempt", generate)
        incoming = asyncio.create_task(plugin._start_background_image_request(prompt="cat", stream_id="mock-stream"))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            await plugin._workspace_service.refresh()
            closing = asyncio.create_task(plugin.on_unload())
            await asyncio.sleep(0)
            release.set()
            await closing
            assert incoming.done() and incoming.cancelled()
            assert not calls and not old.has_active_work and remaining(plugin) == 1
            with pytest.raises(RuntimeError, match="卸载"):
                await old.start_background_image_request(
                    prompt="late", stream_id="", resolved_model="sample-image", resolved_openai_mode="", provider_name="openai"
                )
            with pytest.raises(RuntimeError, match="卸载"):
                await plugin._start_background_image_request(prompt="late", stream_id="mock-stream")
            if stage == "persist":
                record = plugin._task_store.snapshot()[0]
                assert record["status"] == "failed"
                assert record["error"]["code"] == "SUBMISSION_INTERRUPTED"
        finally:
            release.set()
            await asyncio.gather(incoming, return_exceptions=True)
    asyncio.run(run())


def test_cancel_during_quota_io_waits_and_refunds_once(make_plugin, monkeypatch):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch)
        entered, release = Event(), Event()
        original = plugin._reserve_draw_quota

        def reserve(*args, **kwargs):
            result = original(*args, **kwargs)
            entered.set()
            assert release.wait(5)
            return result

        monkeypatch.setattr(plugin, "_reserve_draw_quota", reserve)
        pending = asyncio.create_task(plugin._start_background_image_request(prompt="cat", stream_id="mock-stream"))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            pending.cancel()
            await asyncio.sleep(0)
            pending.cancel()
            await asyncio.sleep(0)
            assert not pending.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert remaining(plugin) == 1
            assert not plugin._task_store.snapshot()
            assert not plugin._require_draw_service().background_tasks
        finally:
            release.set()
            await plugin.on_unload()
    asyncio.run(run())


def test_cancel_before_first_execution_settles_quota(make_plugin, monkeypatch):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch)
        service = plugin._require_draw_service()
        calls = []

        async def generate(**kwargs):
            calls.append(kwargs)
            return [image_bytes()]

        monkeypatch.setattr(service, "_run_image_request_attempt", generate)
        try:
            receipt = await plugin._start_background_image_request(prompt="cat", stream_id="mock-stream")
            await service.cancel_background_tasks()
            await service.cancel_background_tasks()
            record = plugin._task_store.get_task(receipt["task_id"])
            assert not calls and record.status == "failed" and record.error["code"] == "CANCELLED"
            assert remaining(plugin) == 1 and not service.has_active_work
        finally:
            await plugin.on_unload()
    asyncio.run(run())


def test_cancel_does_not_wait_for_or_abort_another_tasks_notice(make_plugin, monkeypatch):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch)
        service = plugin._require_draw_service()
        notifying, generating, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        notices = []

        async def notice(**kwargs):
            notifying.set()
            await release.wait()
            notices.append(kwargs["task_id"])

        async def generate(**kwargs):
            generating.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(service, "SHUTDOWN_WAIT_SECONDS", 0.05)
        monkeypatch.setattr(service, "_run_image_request_attempt", generate)
        monkeypatch.setattr(plugin, "_send_draw_failure_notice", notice)
        try:
            first = await plugin._start_background_image_request(prompt="cat", stream_id="mock-stream")
            next(iter(service.background_tasks)).cancel()
            await asyncio.wait_for(notifying.wait(), 2)
            second = await plugin.drawpic_submit(prompt="dog", request_id="isolated-cancellation")
            await asyncio.wait_for(generating.wait(), 2)
            result = await asyncio.wait_for(plugin.drawpic_cancel(second["task_id"]), 2)
            assert result["status"] == "cancelled" and result["cancel_requested"]
            assert service.active_task_ids == {first["task_id"]}
            with pytest.raises(ValueError, match="仍在处理中"):
                await plugin._workspace_service.tasks.delete(json.dumps([first["task_id"]]))

            # 等待方取消或卸载超时时，原任务的收尾仍由服务持有。
            waiter = asyncio.create_task(service.wait_settlement())
            await asyncio.sleep(0)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            with pytest.raises(RuntimeError, match="任务结算"):
                await asyncio.wait_for(plugin.on_unload(), 2)
            assert service.active_task_ids == {first["task_id"]}
            release.set()
            await asyncio.wait_for(service.wait_settlement(), 2)
            assert notices == [first["task_id"]] and not service.has_active_work
            assert remaining(plugin) == 1
        finally:
            release.set()
            await plugin.on_unload()

    asyncio.run(run())


@pytest.mark.parametrize("abort_waiter", [False, True])
def test_cancel_before_start_bounds_wait_without_inventing_terminal_state(make_plugin, monkeypatch, abort_waiter):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch)
        service = plugin._require_draw_service()
        persisting, release = asyncio.Event(), asyncio.Event()
        persist_terminal = service.persist_terminal
        task_ids = []

        async def pause_persistence(*args, **kwargs):
            persisting.set()
            await release.wait()
            await persist_terminal(*args, **kwargs)

        async def submit_and_cancel():
            receipt = await plugin._start_background_image_request(prompt="cat", stream_id="mock-stream")
            task_ids.append(receipt["task_id"])
            return await plugin._workspace_service.tasks.cancel(receipt["task_id"])

        monkeypatch.setattr(service, "CANCEL_WAIT_SECONDS", 2 if abort_waiter else 0.05)
        monkeypatch.setattr(service, "persist_terminal", pause_persistence)
        try:
            caller = asyncio.create_task(submit_and_cancel())
            await asyncio.wait_for(persisting.wait(), 2)
            if abort_waiter:
                caller.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await caller
            else:
                result = await asyncio.wait_for(caller, 2)
                assert result["cancel_requested"] and not result["cancelled"]
            assert service.active_task_ids == set(task_ids)
            assert plugin._task_store.get_task(task_ids[0]).status == "pending"
            assert remaining(plugin) == 0
            release.set()
            await asyncio.wait_for(service.wait_settlement(), 2)
            assert not service.has_active_work and remaining(plugin) == 1
            assert plugin._task_store.get_task(task_ids[0]).error["code"] == "CANCELLED"
        finally:
            release.set()
            await plugin.on_unload()

    asyncio.run(run())


def test_task_write_failure_cannot_skip_refund(make_plugin, monkeypatch):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch)
        store, service = plugin._task_store, plugin._require_draw_service()
        original_create, original_save = store.create_task, store.save
        calls = []

        async def generate(**kwargs):
            calls.append(kwargs)
            return [image_bytes()]

        def fail_save():
            raise OSError("mock disk failure")

        def create_then_fail(**kwargs):
            record = original_create(**kwargs)
            monkeypatch.setattr(store, "save", fail_save)
            return record

        monkeypatch.setattr(service, "_run_image_request_attempt", generate)
        monkeypatch.setattr(store, "create_task", create_then_fail)
        try:
            receipt = await plugin._start_background_image_request(prompt="cat", stream_id="mock-stream")
            await asyncio.gather(*tuple(service.background_tasks))
            assert remaining(plugin) == 1 and not calls
            assert store.get_task(receipt["task_id"]).status == "failed"
            assert store.get_task(receipt["task_id"]).persistence_pending
            assert json.loads(store.path.read_text(encoding="utf-8"))["tasks"][receipt["task_id"]]["status"] == "pending"
        finally:
            monkeypatch.setattr(store, "save", original_save)
            await plugin.on_unload()
    asyncio.run(run())


@pytest.mark.parametrize("mutation", [
    lambda value: value.pop("tasks"),
    lambda value: value.update(tasks=[]),
    lambda value: value.update(latest_task_id_by_session=[]),
    lambda value: next(iter(value["tasks"].values())).update(submission=[]),
    lambda value: next(iter(value["tasks"].values())).update(submission={"request_id": "request"}),
    lambda value: next(iter(value["tasks"].values())).update(submission={"request_id": 12, "signature": "hash"}),
    lambda value: next(iter(value["tasks"].values())).update(sent_count=-1),
    lambda value: next(iter(value["tasks"].values())).update(delivery_unconfirmed="false"),
    lambda value: next(iter(value["tasks"].values())).update(status=[]),
    lambda value: next(iter(value["tasks"].values())).update(task_type=[]),
    lambda value: next(iter(value["tasks"].values())).update(created_at=20261015),
])
def test_corrupt_task_schema_preserves_bytes_and_current_records(tmp_path, mutation):
    cls = module("infrastructure.storage.tasks").DrawTaskStore
    store = cls(tmp_path / "tasks.json")
    record = store.create_task(session_key="session", stream_id="", task_type="draw", prompt="", model="model", provider="test", message="")
    value = json.loads(store.path.read_text(encoding="utf-8"))
    mutation(value)
    store.path.write_text(json.dumps(value))
    original = store.path.read_bytes()
    with pytest.raises(ValueError, match="未清空幂等记录"):
        store.load()
    assert store.path.read_bytes() == original
    assert store.get_task(record.task_id) is record
    with pytest.raises(ValueError, match="拒绝覆盖"):
        store.save()
    with pytest.raises(ValueError, match="拒绝覆盖"):
        store.create_task(session_key="new", stream_id="", task_type="draw", prompt="", model="model", provider="test", message="")
    assert store.path.read_bytes() == original
    assert store.get_task_count() == 1


def test_legacy_task_schema_and_new_delivery_fields_roundtrip(tmp_path):
    cls = module("infrastructure.storage.tasks").DrawTaskStore
    store = cls(tmp_path / "tasks.json")
    record = store.create_task(session_key="session", stream_id="", task_type="draw", prompt="", model="model", provider="test", message="")
    store.update_task(record.task_id, status="failed", message="unknown", expected_delivery_count=2, delivery_unconfirmed=True, sent_count=1)
    restarted = cls(store.path)
    restarted.load()
    current = restarted.get_task(record.task_id)
    assert current.expected_delivery_count == 2 and current.delivery_unconfirmed and current.sent_count == 1
    payload = json.loads(store.path.read_text(encoding="utf-8"))
    for key in ("submission", "expected_delivery_count", "delivery_unconfirmed", "generated_count", "error"):
        payload["tasks"][record.task_id].pop(key)
    store.path.write_text(json.dumps(payload))
    restarted.load()
    current = restarted.get_task(record.task_id)
    assert current.expected_delivery_count == 0 and not current.delivery_unconfirmed and current.submission == {}


def test_success_commits_quota_and_clears_reservation(make_plugin, monkeypatch):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch)
        service = plugin._require_draw_service()

        async def generate(**kwargs):
            return [image_bytes()]

        async def send(**kwargs):
            return len(kwargs["image_bytes_list"])

        monkeypatch.setattr(service, "_run_image_request_attempt", generate)
        monkeypatch.setattr(service.stream_service, "send_generated_images_with_fallback", send)
        try:
            receipt = await plugin._start_background_image_request(prompt="cat", stream_id="mock-stream")
            await asyncio.gather(*tuple(service.background_tasks))
            assert plugin._task_store.get_task(receipt["task_id"]).status == "completed"
            assert remaining(plugin) == 0
            saved = json.loads(plugin._usage_store.path.read_text(encoding="utf-8"))["qq:user:12345678"]
            assert saved["used"] == 1 and saved["reservation_ids"] == []
        finally:
            await plugin.on_unload()
    asyncio.run(run())


@pytest.mark.parametrize("confirmed,notify,command,expect_notice", [
    (0, True, False, True), (0, False, False, False), (0, False, True, True), (1, True, False, False),
])
def test_unconfirmed_receipt_settles_chat_quota_and_notice(make_plugin, monkeypatch, confirmed, notify, command, expect_notice):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch, mock_notice=False)
        try:
            plugin.config.general.failure_reason_enabled = notify
            service = plugin._require_draw_service()
            generate = AsyncMock(return_value=[image_bytes()] * (confirmed + 1))
            missing_receipt = TimeoutError("adapter timed out") if notify else False
            send = AsyncMock(side_effect=[True] * confirmed + [missing_receipt])
            notice = AsyncMock(return_value=True)
            monkeypatch.setattr(service, "_run_image_request_attempt", generate)
            monkeypatch.setattr(plugin.ctx.send, "image", send)
            monkeypatch.setattr(service.stream_service, "send_text_with_fallback", notice)
            request = {"prompt": "cat", "stream_id": "mock-stream", "request_id": "receipt-check-19"}
            if command:
                receipt = await plugin._start_background_image_request(prompt="cat", stream_id="mock-stream", from_command=True)
            else:
                receipt = await plugin.drawpic_submit(**request)
                assert receipt["accepted"]
            await asyncio.gather(*tuple(service.background_tasks))
            record = plugin._task_store.get_task(receipt["task_id"])
            assert record.status == "completed" and record.delivery_unconfirmed
            if not command:
                recovered = await plugin.drawpic_request(request["request_id"])
                reused = await plugin.drawpic_submit(**request)
                assert reused["accepted"] and reused["reused"]
                for response in (recovered, reused):
                    assert response["task_id"] == record.task_id and response["status"] == "completed"
                    assert response["generation_completed"] and response["retry_after_ms"] == 0
                    assert response["delivery"] == {"requested": True, "status": "unconfirmed", "sent_count": confirmed}
                    assert response["error"]["code"] == "DELIVERY_UNCONFIRMED" and not response["error"]["retry_submit"]
            assert remaining(plugin) == (0 if confirmed else 1)
            assert not plugin._usage_store.records["qq:user:12345678"].reservation_ids
            assert generate.await_count == 1 and send.await_count == confirmed + 1
            assert notice.await_count == int(expect_notice)
            if expect_notice:
                text = notice.await_args.kwargs["text"]
                assert "图片已生成，送达状态未确认" in text and "绘图失败" not in text and record.task_id in text
        finally:
            await plugin.on_unload()
    asyncio.run(run())


@pytest.mark.parametrize("notify,command", [(False, False), (True, False), (False, True), (True, True)])
def test_recognition_host_error_preserves_safe_reason_and_refunds_quota(make_plugin, monkeypatch, notify, command):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch, mock_notice=False)
        try:
            plugin.config.general.failure_reason_enabled = notify
            plugin.config.general.references.allow_web_material_search = True
            service = plugin._require_draw_service()
            notice = AsyncMock(return_value=True)
            draw = AsyncMock()
            web = AsyncMock()
            rpc = AsyncMock(return_value={
                "success": False,
                "error": "HTTP 429 request_id=req-llm Authorization: Bearer FAKE_TOKEN https://example.invalid/chat?sig=FAKE_SIGNATURE",
                "response": '{"chat_followup":false,"needs":[]}',
            })
            monkeypatch.setattr(plugin.ctx, "call_capability", rpc)
            monkeypatch.setattr(service, "_run_image_request_attempt", draw)
            monkeypatch.setattr(service.stream_service, "send_text_with_fallback", notice)
            monkeypatch.setattr(module("infrastructure.references.materials").MaterialSource, "web", web)
            request = {
                "prompt": "画甘雨", "stream_id": "mock-stream",
                "reference_options": {"user_request": "画甘雨", "material_sources": ["web"]},
            }
            if command:
                receipt = await plugin._start_background_image_request(
                    **request, from_command=True, use_reference_features=True, notify_start=False,
                )
            else:
                receipt = await plugin.drawpic_submit(**request, task_type="edit_image", request_id="recognition-failure")
                assert receipt["accepted"]
            await asyncio.gather(*tuple(service.background_tasks))

            result = await plugin.drawpic_task(receipt["task_id"])
            assert result["status"] == "failed"
            assert result["error"]["code"] == "REFERENCE_RECOGNITION_FAILED"
            assert remaining(plugin) == 1
            assert rpc.await_count == 1 and rpc.await_args.args == ("llm.generate",)
            web.assert_not_awaited()
            draw.assert_not_awaited()
            assert notice.await_count == int(notify or command)

            diagnostics = [result["error"]["message"], plugin._task_store.path.read_text(encoding="utf-8")]
            if notify or command:
                diagnostics.append(notice.await_args.kwargs["text"])
            for text in diagnostics:
                assert "HTTP 429 request_id=req-llm" in text
                assert "FAKE_TOKEN" not in text and "FAKE_SIGNATURE" not in text
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_old_zero_receipt_task_loads_as_generated(tmp_path):
    cls = module("infrastructure.storage.tasks").DrawTaskStore
    store = cls(tmp_path / "tasks.json")
    record = store.create_task(session_key="s", stream_id="s", task_type="draw", prompt="cat", model="m", provider="test", message="")
    store.update_task(record.task_id, status="failed", message="旧投递诊断", generated_count=1, expected_delivery_count=1,
                      delivery_unconfirmed=True, error={"code": "DELIVERY_UNCONFIRMED", "message": "旧投递诊断"})
    loaded = cls(store.path)
    loaded.load()
    old = loaded.get_task(record.task_id)
    assert old.status == "completed" and old.error["message"] == "旧投递诊断"
    assert old.sent_count == 0 and "送达状态未确认" in old.message


def test_cancel_during_delivery_preserves_unknown_outcome(make_plugin, monkeypatch):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch)
        service = plugin._require_draw_service()
        sending = asyncio.Event()

        async def generate(**kwargs):
            return [image_bytes()]

        async def send(**kwargs):
            sending.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(service, "_run_image_request_attempt", generate)
        monkeypatch.setattr(service.stream_service, "send_generated_images_with_fallback", send)
        try:
            receipt = await plugin._start_background_image_request(prompt="cat", stream_id="mock-stream")
            await asyncio.wait_for(sending.wait(), 5)
            await plugin._workspace_service.tasks.cancel(receipt["task_id"])
            record = plugin._task_store.get_task(receipt["task_id"])
            assert record.status == "failed" and record.delivery_unconfirmed
            assert record.generated_count == 1 and record.expected_delivery_count == 1
            result = await plugin.drawpic_task(receipt["task_id"])
            assert result["status"] == "cancelled" and result["delivery"]["status"] == "unconfirmed"
            assert "送达状态未确认" in result["message"] and result["generation_completed"]
            assert "送达状态未确认" in service.build_task_status_message(record)
            assert "送达未确认" in module("interfaces.chat.texts")._format_task(record)
            assert remaining(plugin) == 1
        finally:
            await plugin.on_unload()
    asyncio.run(run())


def test_duplicate_request_keys_block_loading_until_original_is_restored(tmp_path):
    cls = module("infrastructure.storage.tasks").DrawTaskStore
    store = cls(tmp_path / "tasks.json")
    record = store.create_task(
        session_key="session", stream_id="", task_type="draw", prompt="", model="model", provider="test", message="",
        submission={"request_id": "stable-key", "signature": "hash", "origin": "plugin"},
    )
    original = store.path.read_bytes()
    payload = json.loads(original)
    duplicate_id = "f" * 12 if record.task_id != "f" * 12 else "a" * 12
    payload["tasks"][duplicate_id] = {**payload["tasks"][record.task_id], "task_id": duplicate_id}
    store.path.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="请求键重复"):
        store.load()
    store.path.write_bytes(original)
    store.load()
    store.save()
    assert store.find_request("stable-key")["task_id"] == record.task_id


@pytest.mark.parametrize("success", [False, True])
def test_transient_quota_settlement_io_retries_same_reservation(make_plugin, monkeypatch, success):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch)
        service, store = plugin._require_draw_service(), plugin._usage_store
        original_save = store.save
        writes, provider_calls = [], []

        def fail_once():
            writes.append(1)
            if len(writes) == 1:
                raise OSError("transient settlement write failure")
            original_save()

        async def generate(**kwargs):
            provider_calls.append(1)
            monkeypatch.setattr(store, "save", fail_once)
            if not success:
                raise module("domain.errors").ProviderError("mock provider rejection")
            return [image_bytes()]

        async def send(**kwargs):
            return len(kwargs["image_bytes_list"])

        monkeypatch.setattr(service, "_run_image_request_attempt", generate)
        monkeypatch.setattr(service.stream_service, "send_generated_images_with_fallback", send)
        try:
            receipt = await plugin._start_background_image_request(prompt="cat", stream_id="mock-stream")
            await asyncio.gather(*tuple(service.background_tasks))
            assert plugin._task_store.get_task(receipt["task_id"]).status == ("completed" if success else "failed")
            assert len(provider_calls) == 1 and len(writes) == 2
            assert remaining(plugin) == (0 if success else 1)
            assert json.loads(store.path.read_text(encoding="utf-8"))["qq:user:12345678"]["reservation_ids"] == []
        finally:
            monkeypatch.setattr(store, "save", original_save)
            await plugin.on_unload()
    asyncio.run(run())


@pytest.mark.parametrize("result,used", [("failed", 0), ("zero", 0), ("partial", 1), ("sent", 1)])
def test_exhausted_settlement_recovers_on_unload_or_restart_without_replay(make_plugin, monkeypatch, result, used):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch)
        service, store = plugin._require_draw_service(), plugin._usage_store
        request = {"prompt": "cat", "stream_id": "mock-stream", "request_id": "quota-recovery"}
        account = "qq:user:12345678"
        original_save = store.save
        unavailable = Mock(side_effect=OSError("quota storage unavailable"))

        async def generate(**kwargs):
            monkeypatch.setattr(store, "save", unavailable)
            if result == "failed":
                raise module("domain.errors").ProviderError("provider rejection")
            return [image_bytes()] * (2 if result == "partial" else 1)

        send = AsyncMock(side_effect=[result in {"sent", "partial"}, False])
        monkeypatch.setattr(service, "_run_image_request_attempt", generate)
        monkeypatch.setattr(plugin.ctx.send, "image", send)
        try:
            receipt = await plugin.drawpic_submit(**request)
            assert receipt["accepted"]
            await asyncio.gather(*tuple(service.background_tasks))
            assert unavailable.call_count == 3
            task_id = receipt["task_id"]
            record = plugin._task_store.get_task(task_id)
            assert record.status == ("failed" if result == "failed" else "completed")
            assert record.delivery_unconfirmed == (result in {"partial", "zero"})
            assert record.sent_count == used
            pending = store.path.read_bytes()
            assert json.loads(pending)[account]["reservation_ids"] == [record.quota_reservation_id]
            for public in (plugin._task_store.snapshot(), await plugin.drawpic_request(request["request_id"])):
                assert record.quota_reservation_id not in json.dumps(public)
        finally:
            monkeypatch.setattr(store, "save", original_save)
            await plugin.on_unload()
        saved = json.loads(store.path.read_bytes())[account]
        assert saved["used"] == used and saved["reservation_ids"] == []

        # 模拟已写入任务终态，但进程没来得及保存额度便退出。
        store.path.write_bytes(pending)
        for _ in range(2):
            restarted = await configured_plugin(make_plugin, monkeypatch)
            try:
                generate_again = AsyncMock(side_effect=AssertionError("must not regenerate"))
                monkeypatch.setattr(restarted._require_draw_service(), "_run_image_request_attempt", generate_again)
                retry = await restarted.drawpic_submit(**request)
                assert retry["accepted"] and retry["reused"] and retry["task_id"] == task_id
                generate_again.assert_not_awaited()
                assert remaining(restarted) == 1 - used
                assert json.loads(store.path.read_bytes())[account] == saved
            finally:
                await restarted.on_unload()

    asyncio.run(run())


@pytest.mark.parametrize("rejection", [OSError, asyncio.CancelledError])
def test_next_submission_flushes_unsettled_refund_before_quota_check(make_plugin, monkeypatch, rejection):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch)
        service, store = plugin._require_draw_service(), plugin._usage_store
        try:
            with monkeypatch.context() as patch:
                def fail_before_admission(**kwargs):
                    patch.setattr(store, "save", Mock(side_effect=OSError("cannot repay")))
                    raise rejection("cannot submit")

                patch.setattr(plugin._task_store, "create_task", fail_before_admission)
                with pytest.raises(rejection, match="cannot submit"):
                    await plugin._start_background_image_request(prompt="cat", stream_id="mock-stream")
                assert not plugin._task_store.snapshot()
                assert remaining(plugin) == 0
            generate = AsyncMock(return_value=[image_bytes()])
            monkeypatch.setattr(service, "_run_image_request_attempt", generate)
            monkeypatch.setattr(plugin.ctx.send, "image", AsyncMock(return_value=True))
            await plugin._start_background_image_request(prompt="cat", stream_id="mock-stream")
            await asyncio.gather(*tuple(service.background_tasks))
            generate.assert_awaited_once()
            assert remaining(plugin) == 0
            assert not store.records["qq:user:12345678"].reservation_ids
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_cancel_during_completion_preserves_actual_success(make_plugin, monkeypatch):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch)
        service = plugin._require_draw_service()
        entered, release = Event(), Event()
        original_update = plugin._task_store.update_task
        sends, provider_calls = [], []

        async def generate(**kwargs):
            provider_calls.append(1)
            return [image_bytes()]

        async def send(**kwargs):
            sends.append(1)
            return 1

        def update(*args, **kwargs):
            if kwargs.get("status") == "completed":
                entered.set()
                assert release.wait(5)
            return original_update(*args, **kwargs)

        monkeypatch.setattr(service, "_run_image_request_attempt", generate)
        monkeypatch.setattr(service.stream_service, "send_generated_images_with_fallback", send)
        monkeypatch.setattr(plugin._task_store, "update_task", update)
        try:
            receipt = await plugin.drawpic_submit("cat", stream_id="mock-stream", request_id="cancel-completed")
            assert await asyncio.to_thread(entered.wait, 5)
            cancelling = asyncio.create_task(plugin.drawpic_cancel(receipt["task_id"]))
            await asyncio.sleep(0.02)
            assert not cancelling.done()
            release.set()
            result = await cancelling
            assert result["status"] == "completed" and result["cancel_requested"]
            assert result["error"] is None and result["delivery"]["status"] == "sent"
            assert plugin._task_store.get_task(receipt["task_id"]).status == "completed"
            assert len(sends) == len(provider_calls) == 1 and remaining(plugin) == 0
            assert plugin._usage_store.records["qq:user:12345678"].reservation_ids == []
        finally:
            release.set()
            await plugin.on_unload()
    asyncio.run(run())


@pytest.mark.parametrize("stage", ["initial", "attempt", "generated", "failed"])
def test_cancellation_waits_for_owned_status_io(make_plugin, monkeypatch, stage):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch)
        service, store = plugin._require_draw_service(), plugin._task_store
        entered, release = Event(), Event()
        original_update = store.update_task
        provider_calls = []

        async def generate(**kwargs):
            provider_calls.append(1)
            if stage == "failed":
                raise module("domain.errors").ProviderError("mock provider rejection")
            return [image_bytes()]

        def update(*args, **kwargs):
            message = kwargs.get("message", "")
            block = (
                stage == "initial" and message == "图片正在生成中"
                or stage == "attempt" and message.startswith("首选模型 ")
                or stage == "generated" and message == "图片已生成，正在审核结果"
                or stage == "failed" and kwargs.get("status") == "failed"
            )
            if block and not entered.is_set():
                entered.set()
                assert release.wait(5)
            return original_update(*args, **kwargs)

        monkeypatch.setattr(service, "_run_image_request_attempt", generate)
        monkeypatch.setattr(store, "update_task", update)
        try:
            receipt = await plugin.drawpic_submit("cat", stream_id="mock-stream", request_id="cancel-status-io")
            assert await asyncio.to_thread(entered.wait, 5)
            cancelling = asyncio.create_task(plugin.drawpic_cancel(receipt["task_id"]))
            await asyncio.sleep(0.02)
            assert not cancelling.done()
            release.set()
            result = await cancelling
            record = store.get_task(receipt["task_id"])
            assert record.status == "failed" and not service.has_active_work
            assert result["status"] == ("failed" if stage == "failed" else "cancelled")
            assert record.error["code"] == ("UPSTREAM_REJECTED" if stage == "failed" else "CANCELLED")
            assert len(provider_calls) == (1 if stage in {"generated", "failed"} else 0)
            assert remaining(plugin) == 1
        finally:
            release.set()
            await plugin.on_unload()
    asyncio.run(run())


def test_late_progress_cannot_overwrite_terminal_record(tmp_path):
    store = module("infrastructure.storage.tasks").DrawTaskStore(tmp_path / "tasks.json")
    record = store.create_task(session_key="session", stream_id="", task_type="draw", prompt="", model="model", provider="test", message="")
    terminal = store.update_task(record.task_id, status="failed", message="cancelled", error={"code": "CANCELLED", "message": "cancelled"})
    original = store.path.read_bytes()
    assert store.update_task(record.task_id, status="running", message="late progress") is terminal
    assert store.path.read_bytes() == original and store.get_task(record.task_id).status == "failed"


def test_cancel_after_first_receipt_keeps_partial_charge_and_delivery_evidence(make_plugin, monkeypatch):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch)
        try:
            service = plugin._require_draw_service()
            waiting = asyncio.Event()

            async def send(*args, **kwargs):
                if sender.await_count == 1:
                    return True
                waiting.set()
                await asyncio.Event().wait()

            sender = AsyncMock(side_effect=send)
            monkeypatch.setattr(service, "_run_image_request_attempt", AsyncMock(return_value=[
                image_bytes("red"), image_bytes("green"), image_bytes("blue"),
            ]))
            monkeypatch.setattr(plugin.ctx.send, "image", sender)
            receipt = await plugin._start_background_image_request(prompt="cat", stream_id="mock-stream")
            await asyncio.wait_for(waiting.wait(), 5)
            detail = await plugin.drawpic_cancel(receipt["task_id"])
            assert detail["status"] == "completed" and detail["generation_completed"]
            assert detail["delivery"] == {"status": "unconfirmed", "sent_count": 1, "requested": True}
            assert detail["error"]["code"] == "DELIVERY_UNCONFIRMED"
            assert sender.await_count == 2 and remaining(plugin) == 0
            assert "已确认发送 1 张" in detail["message"]
            assert (await plugin.drawpic_task(detail["task_id"]))["delivery"] == detail["delivery"]
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_failed_plan_has_one_atomic_terminal_even_when_the_first_write_fails(make_plugin, monkeypatch):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch)
        try:
            store, service = plugin._task_store, plugin._require_draw_service()
            terminal_writes = []
            original = store.update_task

            def delayed_write(*args, **changes):
                if changes["status"] == "failed":
                    terminal_writes.append(changes)
                    if len(terminal_writes) == 1:
                        raise OSError("temporary")
                return original(*args, **changes)

            generation = AsyncMock(side_effect=module("domain.errors").ProviderRequestError(503, "", "status 503"))
            monkeypatch.setattr(store, "update_task", delayed_write)
            monkeypatch.setattr(service, "_run_image_request_attempt", generation)
            receipt = await plugin.drawpic_submit("coast", stream_id="mock-stream")
            await asyncio.gather(*tuple(service.background_tasks))
            result = await plugin.drawpic_task(receipt["task_id"])
            assert result["status"] == "unconfirmed" and result["error"]["code"] == "UPSTREAM_UNCONFIRMED"
            assert len(terminal_writes) == 2 and terminal_writes[0] == terminal_writes[1]
            assert "首选模型" in terminal_writes[0]["message"]
            generation.assert_awaited_once()
            assert remaining(plugin) == 1
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_failed_local_execution_does_not_echo_unknown_backend_errors(make_plugin, monkeypatch):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch)
        try:
            service = plugin._require_draw_service()
            failure = RuntimeError("private-debug-marker-not-for-chat")
            notice = AsyncMock()
            monkeypatch.setattr(plugin, "_send_draw_failure_notice", notice)
            monkeypatch.setattr(service, "_run_image_request_attempt", AsyncMock(side_effect=failure))
            receipt = await plugin.drawpic_submit("coast", stream_id="mock-stream")
            await asyncio.gather(*tuple(service.background_tasks))
            result = await plugin.drawpic_task(receipt["task_id"])
            assert result["status"] == "failed" and result["error"]["code"] == "EXECUTION_FAILED"
            assert str(failure) not in json.dumps(result)
            assert str(failure) not in notice.await_args.kwargs["reason"]
            assert remaining(plugin) == 1
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_restart_reconciles_all_interrupted_tasks_once_and_never_loses_intent(tmp_path, monkeypatch):
    storage = module("infrastructure.storage.tasks")
    store = storage.DrawTaskStore(tmp_path / "tasks.json")
    tasks = [
        store.create_task(session_key=f"user-{i}", stream_id="", task_type="draw", prompt="", model="m",
                          provider="loopback", message="", submission={"request_id": f"job-key-{i}", "signature": "hash"})
        for i in range(5)
    ]
    store.update_task(tasks[0].task_id, status="completed", message="ok")
    store.update_task(tasks[1].task_id, status="running", message="busy")
    before = store.path.read_bytes()
    with monkeypatch.context() as patch:
        def unavailable(*args):
            raise OSError("disk unavailable")

        patch.setattr(storage, "write_json_atomically", unavailable)
        with pytest.raises(OSError):
            store.mark_interrupted()
        assert store.path.read_bytes() == before
        assert store.get_task(tasks[1].task_id).status == "running"
    write = Mock(wraps=storage.write_json_atomically)
    monkeypatch.setattr(storage, "write_json_atomically", write)
    assert store.mark_interrupted() == 4
    assert store.mark_interrupted() == 0
    write.assert_called_once()
    restored = storage.DrawTaskStore(store.path)
    restored.load()
    assert restored.find_request("job-key-0")["status"] == "completed"
    for i in range(1, 5):
        record = restored.find_request(f"job-key-{i}")
        assert record["error"]["code"] == "RESTART_UNCONFIRMED"
        assert record["task_id"] == tasks[i].task_id
    assert set(record) == {field.name for field in fields(storage.DrawTaskRecord)} - {"quota_reservation_id"}
    private_fields = {"submission", "session_key", "stream_id", "prompt", "quota_reservation_id"}
    assert all(set(row).isdisjoint(private_fields) for row in restored.summaries())
    restored.summaries()[-1]["error"]["code"] = "tampered"
    assert restored.find_request("job-key-4")["error"]["code"] == "RESTART_UNCONFIRMED"


def test_duplicate_json_keys_never_drop_existing_task_keys(tmp_path):
    storage = module("infrastructure.storage.tasks")
    store = storage.DrawTaskStore(tmp_path / "tasks.json")
    data = b'{"tasks": {"bad": {}}, "tasks": {}}'
    store.path.write_bytes(data)
    with pytest.raises(ValueError, match="未清空"):
        store.load()
    with pytest.raises(ValueError, match="拒绝覆盖"):
        store.save()
    assert store.path.read_bytes() == data


def test_cancel_visible_pending_before_worker_registration_prevents_generation(make_plugin, monkeypatch):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch)
        service = plugin._require_draw_service()
        entered, release = block_stage(plugin, service, monkeypatch, "persist")
        send = AsyncMock(return_value=1)
        generate = AsyncMock(return_value=[image_bytes()])
        monkeypatch.setattr(service, "_run_image_request_attempt", generate)
        monkeypatch.setattr(service.stream_service, "send_generated_images_with_fallback", send)
        incoming = asyncio.create_task(plugin.drawpic_submit("cat", stream_id="mock-stream", request_id="before-worker"))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            snapshot = (await plugin.drawpic_tasks())["items"][0]
            assert snapshot["status"] == "pending"
            cancellation = await plugin.drawpic_cancel(snapshot["task_id"])
            assert cancellation["cancel_requested"]
            release.set()
            receipt = await incoming
            assert receipt["task_id"] == snapshot["task_id"]
            await asyncio.gather(*tuple(service.background_tasks), return_exceptions=True)
            await service.wait_settlement()
            settled = await plugin.drawpic_task(snapshot["task_id"])
            generate.assert_not_awaited()
            send.assert_not_awaited()
            assert settled["status"] == "cancelled" and settled["sent_count"] == 0
            assert not settled["generation_completed"] and settled["delivery"]["status"] == "failed"
            assert remaining(plugin) == 1 and not service.has_active_work
        finally:
            release.set()
            await asyncio.gather(incoming, return_exceptions=True)
            await plugin.on_unload()

    asyncio.run(run())


def test_mixed_local_and_iso_offsets_survive_reload_pruning_and_query(tmp_path):
    from datetime import datetime, timedelta, timezone

    cls = module("infrastructure.storage.tasks").DrawTaskStore
    path = tmp_path / "tasks.json"
    store = cls(path)
    args = dict(session_key="same", stream_id="same", task_type="draw",
                model="m", provider="test", prompt="", message="ready")
    old = store.create_task(**args)
    new = store.create_task(**args)
    source = json.loads(path.read_text(encoding="utf8"))
    utc = datetime(2026, 1, 1, 0, 15, tzinfo=timezone.utc)
    local = utc.astimezone().replace(tzinfo=None)
    source["tasks"][old.task_id]["created_at"] = (local - timedelta(hours=1)).isoformat()
    source["tasks"][new.task_id].update(
        created_at=utc.astimezone(timezone(timedelta(hours=-7))).isoformat(),
        updated_at=utc.astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat(),
        last_status_query_at=utc.isoformat().replace("+00:00", "Z"),
    )
    path.write_text(json.dumps(source), encoding="utf8")
    loaded = cls(path)
    loaded.load()
    latest = loaded.get_latest_task("same", stream_id="same")
    assert latest.task_id == new.task_id
    assert latest.created_at == latest.updated_at == latest.last_status_query_at == local
    loaded.mark_status_queried(new.task_id)
    loaded.mark_interrupted()
    loaded.load()
    assert loaded.get_latest_task("same").task_id == new.task_id
    assert loaded.get_task(new.task_id).error["code"] == "RESTART_UNCONFIRMED"


@pytest.mark.parametrize("input_status,public,code", [
    ("failed", "cancelled", "CANCELLED"),
    ("failed", "unconfirmed", "UPSTREAM_UNCONFIRMED"),
    ("failed", "unconfirmed", "RESTART_UNCONFIRMED"),
])
def test_status_filters_use_identical_semantics_in_workspace_api_and_chat(make_plugin, input_status, public, code):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:
            store = plugin._task_store
            entry = store.create_task(session_key="same", stream_id="stream", task_type="draw", model="m", provider="test",
                                      prompt="test", message="ready")
            row = store.update_task(entry.task_id, status=input_status, message="end",
                                    error={"code": code, "message": "end"})
            workspace = plugin._workspace().tasks
            listing = await workspace.tasks(status=public)
            assert listing["total"] == listing["counts"][public] == 1
            assert listing["counts"]["failed"] == 0 and listing["deletable_ids"] == [entry.task_id]
            assert listing["items"][0]["status"] == (await workspace.detail(entry.task_id, include_prompt=True))["status"] == public
            for bad in ([], 0, None, {}):
                with pytest.raises(ValueError, match="任务状态"):
                    await workspace.tasks(status=bad)
            item = (await plugin.drawpic_tasks(status=public))["items"][0]
            assert item["status"] == public
            assert item["delivery"]["status"] == ("unconfirmed" if code == "RESTART_UNCONFIRMED" else "failed")
            assert "失败" not in module("interfaces.chat.texts")._format_task(row)
        finally:
            await plugin.on_unload()
    asyncio.run(run())



@pytest.mark.parametrize("stage", ["attempt", "generated", "delivery"])
def test_stale_execution_cannot_resume_after_a_terminal_transition(make_plugin, monkeypatch, stage):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch)
        service = plugin._require_draw_service()
        store = plugin._task_store
        original = store.update_task
        changed = []
        generated = AsyncMock(return_value=[image_bytes()])
        review = AsyncMock(return_value=([image_bytes()], []))
        send = AsyncMock(return_value=1)

        def update(task_id, **changes):
            message = changes.get("message", "")
            if not changed and (
                stage == "attempt" and message.startswith("首选模型 ")
                or stage == "generated" and message == "图片已生成，正在审核结果"
                or stage == "delivery" and message == "图片已生成"
            ):
                changed.append(task_id)
                original(task_id, status="failed", message="已停止", error={"code": "CANCELLED", "message": "已停止"})
            return original(task_id, **changes)

        monkeypatch.setattr(store, "update_task", update)
        monkeypatch.setattr(service, "_run_image_request_attempt", generated)
        monkeypatch.setattr(service, "filter_reviewed_images", review)
        monkeypatch.setattr(service.stream_service, "send_generated_images_with_fallback", send)
        try:
            result = await plugin.drawpic_submit("cat", stream_id="mock-stream", request_id="stale-execution")
            await asyncio.wait_for(asyncio.gather(*tuple(service.background_tasks)), 3)
            task = store.get_task(result["task_id"])
            assert changed == [task.task_id]
            assert task.status == "failed" and task.error["code"] == "CANCELLED"
            assert generated.await_count == int(stage != "attempt")
            assert review.await_count == int(stage == "delivery")
            send.assert_not_awaited()
            assert remaining(plugin) == 1
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_terminal_transition_during_rewrite_blocks_generation(make_plugin, monkeypatch):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch)
        service = plugin._require_draw_service()
        store = plugin._task_store
        changed = []
        provider = AsyncMock(return_value=[image_bytes()])
        send = AsyncMock(return_value=1)

        async def terminate(prompt, *args, **kwargs):
            if not changed:
                task_id = store.snapshot()[0]["task_id"]
                changed.append(task_id)
                await asyncio.to_thread(
                    store.update_task, task_id, status="failed", message="已停止",
                    error={"code": "CANCELLED", "message": "已停止"},
                )
            return prompt

        monkeypatch.setattr(service, "_rewrite_for_attempt", terminate)
        monkeypatch.setattr(service, "run_provider_call", provider)
        monkeypatch.setattr(service.stream_service, "send_generated_images_with_fallback", send)
        try:
            result = await plugin.drawpic_submit("cat", stream_id="mock-stream", request_id="stale-rewrite")
            await asyncio.wait_for(asyncio.gather(*tuple(service.background_tasks)), 3)
            assert changed == [result["task_id"]]
            provider.assert_not_awaited()
            send.assert_not_awaited()
            assert store.get_task(changed[0]).error["code"] == "CANCELLED"
            assert remaining(plugin) == 1
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_unload_signals_held_submission_before_waiting_for_slow_settings(make_plugin, monkeypatch):
    async def run():
        plugin = await configured_plugin(make_plugin, monkeypatch)
        workspace = plugin._workspace()
        service = plugin._require_draw_service()
        started, release = block_stage(plugin, service, monkeypatch, "persist")
        entered, finish = asyncio.Event(), asyncio.Event()
        render = AsyncMock(return_value=[image_bytes()])
        monkeypatch.setattr(service, "_run_image_request_attempt", render)

        async def save_in_progress():
            entered.set()
            await finish.wait()

        saving = asyncio.create_task(workspace._run_transaction(save_in_progress))
        await entered.wait()
        submission = asyncio.create_task(plugin._start_background_image_request(prompt="cat", stream_id="mock-stream"))
        closing = None
        try:
            assert await asyncio.to_thread(started.wait, 5)
            closing = asyncio.create_task(plugin.on_unload())
            await asyncio.sleep(0)
            assert submission.cancelling() and not closing.done()
            with pytest.raises(RuntimeError, match="卸载"):
                plugin._require_draw_service()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(submission, 3)
            assert not closing.done() and not saving.done()
            assert remaining(plugin) == 1
            assert plugin._task_store.snapshot()[0]["error"]["code"] == "SUBMISSION_INTERRUPTED"
            render.assert_not_awaited()
        finally:
            finish.set()
            release.set()
            await asyncio.gather(submission, saving, return_exceptions=True)
            await (closing if closing else plugin.on_unload())

    asyncio.run(run())


@pytest.mark.asyncio
async def test_changed_review_before_acceptance_does_not_use_stale_rules(make_plugin, monkeypatch):
    plugin = await configured_plugin(make_plugin, monkeypatch)
    old = plugin._require_draw_service()
    entered, release = block_stage(plugin, old, monkeypatch, "review")
    generate = AsyncMock(return_value=[image_bytes()])
    monkeypatch.setattr(old, "_run_image_request_attempt", generate)
    pending = asyncio.create_task(plugin._start_background_image_request(prompt="fixture", stream_id="mock-stream"))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        workspace = plugin._workspace()
        saved = await plugin.workspace_settings_save(
            '{"general":{"prompt_review_enabled":true}}', workspace.store.revision
        )
        assert saved["saved"] and not workspace.runtime_refresh_pending
        assert plugin.config.general.prompt_review_enabled and plugin._require_draw_service() is not old
        release.set()
        with pytest.raises(module("domain.task_errors").TaskRequestError) as error:
            await pending
        assert error.value.code == "CONFIG_REVISION_CONFLICT" and error.value.retry_submit
        assert remaining(plugin) == 1 and not plugin._task_store.get_task_count()
        generate.assert_not_awaited()
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await plugin.on_unload()
