"""正式客户端通过实际 SDK 能力代理和组件声明连接隔离插件；不调用真实模型或聊天。"""

from functools import partial
from pathlib import Path
from threading import Event
from typing import Any, Dict
from unittest.mock import AsyncMock
import asyncio
import ast
import base64
import importlib
import json
import re
import shutil
import subprocess
import sys

from maibot_sdk import PluginContext
from maibot_sdk.components import collect_components
import pytest

from test_workspace import _PACKAGE, image_bytes, make_plugin as make_plugin

sys.path.insert(0, str(Path(__file__).parents[1] / "clients"))
from maimai_drawing_client import DrawingClient, DrawingError, DrawingTransportError  # noqa: E402


def module(name):
    return importlib.import_module(f"{_PACKAGE}.src.maimai_drawpic.{name}")


class LocalAPI:
    def __init__(self, plugin: Any) -> None:
        self.plugin, self.calls = plugin, []
        self.api = PluginContext("drawpic-client-test", rpc_call=self._call_host).api
        self.handlers = {
            (item["name"], item["metadata"]["version"]): item["metadata"]["handler_name"]
            for item in collect_components(plugin)
            if item["type"] == "API"
        }

    async def call(self, api_name: str, version: str = "", **kwargs: Any) -> Dict[str, Any]:
        return await self.api.call(api_name, version=version, **kwargs)

    async def _call_host(self, method: str, plugin_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """模拟 Host 边界，业务响应经过实际 SDK 的规范化路径。"""

        assert method == "cap.call" and plugin_id == "drawpic-client-test"
        assert payload["capability"] == "api.call"
        arguments = payload["args"]
        api_name, version, kwargs = arguments["api_name"], arguments["version"], arguments["args"]
        self.calls.append((api_name, version, kwargs))
        name = api_name.rsplit(".", 1)[1]
        candidates = [handler for (registered, declared_version), handler in self.handlers.items()
                      if registered == name and (not version or declared_version == version)]
        assert len(candidates) == 1, (name, version)
        handler = candidates[0]
        result = await getattr(self.plugin, handler)(**kwargs)
        if api_name.endswith("drawpic_task"):
            result["retry_after_ms"] = 1  # 加速模拟轮询，不改变产品接口。
        return {"success": True, "result": result}


def test_incomplete_submission_receipt_preserves_key_and_rejects_invalid_key():
    async def run():
        class IncompleteAPI:
            def __init__(self):
                self.calls = 0

            async def call(self, *args, **kwargs):
                self.calls += 1
                return {"accepted": True}

        api = IncompleteAPI()
        client = DrawingClient(api)
        result = await client.generate("cat", request_id="incomplete-receipt-01")
        assert result.request_id == "incomplete-receipt-01" and result.task_id is None
        assert result.error.code == "SUBMISSION_UNKNOWN" and not result.error.retry_submit
        assert result.error.request_id == result.request_id and api.calls == 1
        with pytest.raises(ValueError, match="request_id"):
            await client.submit("cat", request_id="invalid key")
        assert api.calls == 1

    asyncio.run(run())


def documented_examples():
    namespace = {"DrawingClient": partial(DrawingClient, poll_interval=0.001), "DrawingError": DrawingError}
    document = (Path(__file__).parents[1] / "docs/integration.md").read_text(encoding="utf-8")
    for code in re.findall(r"```python\n(.*?)\n```", document, re.S):
        tree = ast.parse(code)
        body = [
            node
            for node in tree.body
            if isinstance(node, (ast.AsyncFunctionDef, ast.Import))
            or isinstance(node, ast.ImportFrom)
            and not node.level
        ]
        exec(compile(ast.Module(body=body, type_ignores=[]), "docs/integration.md", "exec"), namespace)
    return namespace


def test_documented_preferences_presets_references_and_group_delivery(make_plugin, monkeypatch, tmp_path):
    from test_api_settings import provide_streams

    async def run():
        namespace = documented_examples()
        plugin = make_plugin()
        await plugin.on_load()
        try:
            generations = []

            async def generate(**kwargs):
                generations.append(kwargs)
                return [image_bytes()]

            monkeypatch.setattr(plugin._require_draw_service(), "_run_image_request_attempt", generate)
            plugin.ctx.api = LocalAPI(plugin)
            model = (await plugin.drawpic_models())["models"][0]["name"]
            # 直接调用文档中的函数，覆盖读取、图库、单次和按会话提交的示例。
            ctx = plugin.ctx
            provide_streams(plugin, monkeypatch)
            once = await namespace["submit_once"](ctx, "cat", "docs-simple-001")
            assert once.status == "completed" and len(generations) == 1
            assert (await namespace["query_task"](ctx, once.task_id))["task_id"] == once.task_id
            found = await namespace["recover_receipt"](ctx, "docs-simple-001")
            assert found.task_id == once.task_id and len(generations) == 1
            calls = len(ctx.api.calls)
            saved_path = await namespace["obtain_image"](ctx, once.task_id, tmp_path / "read.png")
            assert saved_path.read_bytes() == image_bytes()
            assert sum(n.endswith("drawpic_image") for n, _, _ in ctx.api.calls[calls:]) == 1
            own_bytes = image_bytes("red")
            asset_id = await namespace["configure_self_reference"](ctx, own_bytes)
            assert (await namespace["list_self_options"](ctx))["assets"][0]["id"] == asset_id
            destination = await namespace["copy_reference_image"](ctx, asset_id, tmp_path / "ref.png")
            assert destination.read_bytes() == own_bytes
            prefs = await namespace["choose_session_model"](ctx, "actual-stream", model)
            assert prefs["preferences"]["model"] == model
            assert (await namespace["save_watercolor"](ctx))["preset"]["tags"] == ["海边"]
            workspace = await plugin.workspace_bootstrap()
            refs = workspace["settings"]["general"]["references"]
            refs.update(allow_web_material_search=True, allow_chat_material_search=False, multi_reference_confirmed=True)
            await plugin.workspace_settings_save(json.dumps(workspace["settings"]), workspace["revision"])
            # 配置保存可能重建服务，模拟器绑定到当前实例。
            monkeypatch.setattr(plugin._require_draw_service(), "_run_image_request_attempt", generate)
            client = DrawingClient(ctx.api, poll_interval=0.001)
            quick = await namespace["quick_draw"](ctx, "solo", "docs-quick-001", asset_id)
            assert quick.status == "completed" and generations[-1]["source_image_bytes_list"] == [own_bytes]
            bot = await namespace["draw_bot"](ctx, "docs-self-001")
            assert (await client.wait(bot, wait_seconds=5)).status == "completed"
            assert generations[-1]["source_image_bytes_list"] == [own_bytes]
            candidate = module("domain.references").ReferenceImage(image_bytes("blue"), "web")
            web = AsyncMock(return_value=[candidate])
            monkeypatch.setattr(module("infrastructure.references.materials").MaterialSource, "web", web)
            monkeypatch.setattr(ctx.llm, "generate", AsyncMock(side_effect=[
                {"success": True, "response": json.dumps({"chat_followup": False, "needs": [
                    {"subject": "甘雨", "role": "identity", "web_search": True}
                ]})}, {"success": True, "response": '{"matches":true}'},
            ]))
            sender = AsyncMock(return_value=1)
            monkeypatch.setattr(plugin._require_stream_service(), "send_generated_images_with_fallback", sender)
            group = await namespace["draw_group"](ctx, "actual-stream", "docs-group-001")
            result = await client.wait(group, wait_seconds=5)
            assert result.status == "completed" and result.delivery["status"] == "sent", result.error
            assert generations[-1]["source_image_bytes_list"] == [own_bytes, candidate.raw]
            assert len(generations) == 4
            web.assert_awaited_once()
            sender.assert_awaited_once()
            assert sender.await_args.kwargs["stream_id"] == "actual-stream"
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_documented_background_llm_edit_and_recovery_examples(make_plugin, monkeypatch, tmp_path):
    async def run():
        namespace = documented_examples()
        plugin = make_plugin()
        await plugin.on_load()
        try:
            generations = []

            async def generate(**kwargs):
                generations.append(kwargs)
                return [image_bytes()]

            monkeypatch.setattr(plugin._require_draw_service(), "_run_image_request_attempt", generate)
            plugin.ctx.api = LocalAPI(plugin)
            assert (await namespace["call_drawing"](plugin.ctx, "models"))["models"]
            output = tmp_path / "result.png"
            background = await namespace["background_draw"](plugin.ctx, "cat", "docs-background-01", output)
            assert background.status == "completed" and output.read_bytes() == image_bytes()
            receipt = await namespace["llm_submit"](plugin.ctx, "cat", "docs-llm-01", 10)
            await asyncio.gather(*tuple(plugin._require_draw_service().background_tasks))
            queried = await namespace["llm_query"](plugin.ctx, receipt["task_id"])
            assert queried["status"] == "completed" and "data" not in queried["images"][0]
            snapshot = await namespace["call_drawing"](plugin.ctx, "task", task_id=receipt["task_id"])
            assert snapshot["task_id"] == receipt["task_id"]
            model = (await plugin.drawpic_models())["models"][0]["name"]
            edited = await namespace["edit_picture"](plugin.ctx, image_bytes(), model, "docs-edit-01")
            assert edited.status == "completed" and generations[-1]["task_type"] == "edit_image"
            saved = {"task_id": receipt["task_id"], "request_id": receipt["request_id"], "request": {"prompt": "cat"}}
            resumed = await namespace["resume_drawing"](plugin.ctx, saved, 5)
            assert resumed.task_id == receipt["task_id"] and resumed.images
            saved["task_id"] = None  # 模拟回执丢失，仍用原键找回。
            recovered = await namespace["resume_drawing"](plugin.ctx, saved, 5)
            assert recovered.task_id == receipt["task_id"] and len(generations) == 3
            assert (await namespace["call_drawing"](plugin.ctx, "task", task_id=receipt["task_id"]))["status"] == "completed"
            assert "presets" in await namespace["call_drawing"](plugin.ctx, "presets", operation="list")
            assert all(not kwargs["stream_id"] for _, _, kwargs in plugin.ctx.api.calls if "stream_id" in kwargs)
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_generate_uses_unified_api_and_returns_images_without_sending(make_plugin, monkeypatch, tmp_path):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:
            generated = []

            async def generate(**kwargs):
                # 执行开始前，磁盘上已存在任务及同文件幂等映射。
                disk = json.loads(plugin._task_store.path.read_text(encoding="utf-8"))
                record = disk["tasks"][kwargs["task_id"]]
                assert record["submission"]["request_id"] == "client-request-01"
                generated.append(kwargs)
                return [image_bytes()]

            monkeypatch.setattr(plugin._require_draw_service(), "_run_image_request_attempt", generate)
            api = LocalAPI(plugin)
            client = DrawingClient(api, poll_interval=0.001)
            result = await client.generate("watercolor", request_id="client-request-01", wait_seconds=5)
            assert result.status == "completed" and not result.wait_expired
            assert result.images[0].data == image_bytes()
            assert result.generation_completed and result.results_readable
            assert result.delivery == {"requested": False, "status": "not_requested", "sent_count": 0}
            assert "expires_at" in result.image_references[0]
            assert not any(key in result.image_references[0] for key in ["data", "data_url", "file"])
            target = tmp_path / "calling-plugin/output.png"
            assert await client.save_image(result.task_id, target) == target
            assert target.read_bytes() == image_bytes()
            with pytest.raises(FileExistsError):
                await client.save_image(result.task_id, target)
            assert len(generated) == 1
            again = await client.submit("watercolor", request_id="client-request-01")
            assert again.task_id == result.task_id and again.reused
            with pytest.raises(DrawingError) as conflict:
                await client.submit("changed prompt", request_id="client-request-01")
            assert conflict.value.code == "REQUEST_ID_CONFLICT"
            task = await client.task(result.task_id)
            assert "submission" not in task and "prompt" not in task and "signature" not in json.dumps(task)
            assert len({(item[0], item[1]) for item in api.calls}) >= 3
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_generated_but_review_rejected_is_distinct_from_prompt_rejection(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:

            async def generate(**kwargs):
                return [image_bytes()]

            async def reject_images(prompt, images, *, task_id):
                assert task_id
                return [], ["fixture image review rejected"]

            service = plugin._require_draw_service()
            monkeypatch.setattr(service, "_run_image_request_attempt", generate)
            monkeypatch.setattr(service, "filter_reviewed_images", reject_images)
            result = await DrawingClient(LocalAPI(plugin), poll_interval=0.001).generate("cat", wait_seconds=5)
            assert result.status == "rejected" and result.generation_completed
            assert result.error.code == "MODERATION_REJECTED" and not result.results_readable
            assert not result.images and not result.image_references
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_wait_timeout_then_resume_same_task_and_expiry(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:
            ready, generated = asyncio.Event(), []

            async def generate(**kwargs):
                generated.append(kwargs)
                await ready.wait()
                return [image_bytes()]

            monkeypatch.setattr(plugin._require_draw_service(), "_run_image_request_attempt", generate)
            client = DrawingClient(LocalAPI(plugin), poll_interval=0.001)
            first = await client.generate("cat", request_id="resume-request-01", wait_seconds=0.08)
            assert first.wait_expired and first.task_id and first.status in {"pending", "running"}
            ready.set()
            result = await client.wait(first.task_id, request_id=first.request_id, wait_seconds=5)
            assert result.status == "completed" and len(generated) == 1
            await asyncio.to_thread(shutil.rmtree, plugin._result_store.root / first.task_id)
            expired = await client.wait(first.task_id, wait_seconds=1)
            assert expired.generation_completed and not expired.results_readable
            assert expired.error.code == "RESULT_EXPIRED" and not expired.error.retry_submit
            with pytest.raises(DrawingError, match="过期"):
                await client.read_image(first.task_id)
        finally:
            await plugin.on_unload()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["timeout", "host_error", "sdk_error", "budget"])
def test_submission_unknown_always_keeps_request_id_and_never_resubmits(mode):
    async def run():
        calls = []

        class API:
            async def call(self, *args, **kwargs):
                calls.append(kwargs)
                if mode in {"timeout", "budget"}:
                    await asyncio.sleep(2)
                if mode == "sdk_error":
                    raise ConnectionError("IPC closed")
                return {"success": False, "error": "Host lost response"}

        client = DrawingClient(API(), rpc_timeout=0.02)
        result = await client.generate(
            "cat", request_id="uncertain-id-01", wait_seconds=0.005 if mode == "budget" else 1
        )
        assert result.task_id is None and result.request_id == "uncertain-id-01"
        assert result.status == "submission_unknown" and result.error.code == "SUBMISSION_UNKNOWN"
        assert not result.error.retry_submit and len(calls) == 1

    asyncio.run(run())


def test_api_failures_unknown_cancellation_and_concurrency(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:
            service = plugin._require_draw_service()

            async def fail(**kwargs):
                raise module("domain.errors").ProviderOutcomeUnknown("远端受理状态未知")

            monkeypatch.setattr(service, "_run_image_request_attempt", fail)
            client = DrawingClient(LocalAPI(plugin), poll_interval=0.001)
            result = await client.generate("cat", wait_seconds=5)
            assert result.status == "unconfirmed" and result.error.code == "UPSTREAM_UNCONFIRMED"
            assert not result.error.retry_submit
            assert plugin._task_store.get_task(result.task_id).status == "failed"

            async def block(**kwargs):
                await asyncio.Event().wait()

            monkeypatch.setattr(service, "_run_image_request_attempt", block)
            handles = [await client.submit("cat", request_id=f"concurrent-id-{index}") for index in range(4)]
            with pytest.raises(DrawingError) as full:
                await client.submit("fifth")
            assert full.value.code == "CONCURRENCY_LIMIT" and full.value.retry_submit
            cancelled = await client.cancel(handles[0].task_id)
            assert cancelled["status"] == "cancelled" and cancelled["upstream_cancelled"] is None
            assert plugin._task_store.get_task(handles[0].task_id).status == "failed"
            again = await client.cancel(handles[0].task_id)
            assert not again["cancel_requested"] and again["status"] == "cancelled"
            listing = await plugin.drawpic_tasks(status="cancelled")
            assert listing["total"] == 1 and "thumbnail" not in listing["items"][0]
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_failed_persistence_does_not_execute_or_leave_phantom_dedup(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:
            service, generated = plugin._require_draw_service(), []

            async def generate(**kwargs):
                generated.append(kwargs)
                return [image_bytes()]

            monkeypatch.setattr(service, "_run_image_request_attempt", generate)
            store_module = module("infrastructure.storage.tasks")
            with monkeypatch.context() as patch:

                def fail(*args):
                    raise OSError("simulated disk failure")

                patch.setattr(store_module, "write_json_atomically", fail)
                with pytest.raises(OSError):
                    await plugin.drawpic_submit("cat", request_id="disk-failure-id")
                assert not generated and not service.background_tasks
                assert plugin._task_store.find_request("disk-failure-id") is None
            await plugin.drawpic_submit("cat", request_id="disk-failure-id")
            await asyncio.gather(*tuple(service.background_tasks))
            assert len(generated) == 1
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_idempotency_is_loaded_from_task_file_after_restart(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()

        async def generate(**kwargs):
            return [image_bytes()]

        monkeypatch.setattr(plugin._require_draw_service(), "_run_image_request_attempt", generate)
        first = await plugin.drawpic_submit("cat", request_id="restart-id-01")
        await asyncio.gather(*tuple(plugin._require_draw_service().background_tasks))
        metadata_path = plugin._workspace_service.tasks.metadata_path
        await plugin.on_unload()
        # 删除辅助元数据，主任务文件本身必须足以恢复 request_id 映射。
        metadata_path.unlink(missing_ok=True)
        restarted = make_plugin()
        await restarted.on_load()
        try:
            result = await restarted.drawpic_submit("cat", request_id="restart-id-01")
            assert result["task_id"] == first["task_id"] and result["reused"]
            assert not restarted._require_draw_service().background_tasks
        finally:
            await restarted.on_unload()

    asyncio.run(run())


def test_client_copy_imports_without_plugin_or_sdk(tmp_path):
    source = Path(__file__).parents[1] / "clients/maimai_drawing_client"
    shutil.copytree(source, tmp_path / "maimai_drawing_client", ignore=shutil.ignore_patterns("__pycache__"))
    script = "import sys;sys.path.insert(0,'.');from maimai_drawing_client import DrawingClient;assert 'maibot_sdk' not in sys.modules;print(DrawingClient.__name__)"
    result = subprocess.run([sys.executable, "-I", "-c", script], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_cancellation_during_persistence_keeps_intent_and_does_not_execute(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:
            store = plugin._task_store
            original, persisted, release = store.create_task, Event(), Event()

            def slow_create(**kwargs):
                result = original(**kwargs)
                persisted.set()
                assert release.wait(5)
                return result

            monkeypatch.setattr(store, "create_task", slow_create)
            pending = asyncio.create_task(plugin.drawpic_submit("cat", request_id="cancel-admission-01"))
            assert await asyncio.to_thread(persisted.wait, 5)
            pending.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await pending
            saved = store.find_request("cancel-admission-01")
            assert saved["error"]["code"] == "SUBMISSION_INTERRUPTED"
            assert not plugin._require_draw_service().background_tasks
            reused = await plugin.drawpic_submit("cat", request_id="cancel-admission-01")
            assert reused["accepted"] and reused["reused"] and reused["task_id"] == saved["task_id"]
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_restart_intent_is_unconfirmed_and_never_replayed(make_plugin):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        saved = plugin._task_store.create_task(
            session_key="",
            stream_id="",
            task_type="draw",
            prompt="",
            model="sample-image",
            provider="openai",
            message="admitted",
            submission={"request_id": "orphaned-intent-01", "signature": "saved", "origin": "plugin"},
        )
        await plugin.on_unload()
        restarted = make_plugin()
        await restarted.on_load()
        try:
            state = await restarted.drawpic_task(saved.task_id)
            assert state["status"] == "unconfirmed" and state["error"]["code"] == "RESTART_UNCONFIRMED"
            assert state["request_id"] == "orphaned-intent-01"
            assert not restarted._require_draw_service().background_tasks
        finally:
            await restarted.on_unload()

    asyncio.run(run())


def test_corrupt_task_file_is_preserved_instead_of_clearing_idempotency(tmp_path):
    store_class = module("infrastructure.storage.tasks").DrawTaskStore
    path = tmp_path / "tasks.json"
    for value in ["invalid json", "[]", '{"tasks": []}', '{"tasks":{"bad-id":{}}}']:
        path.write_text(value, encoding="utf-8")
        with pytest.raises(ValueError):
            store_class(path).load()
        assert path.read_text(encoding="utf-8") == value


@pytest.mark.parametrize("change", ["offset", "size", "done", "data", "next_offset"])
def test_client_rejects_invalid_chunk_protocol_without_looping(change):
    async def run():
        class API:
            async def call(self, *args, **kwargs):
                data = {
                    "error": None,
                    "size": 1,
                    "mime": "image/png",
                    "filename": "a.png",
                    "data": base64.b64encode(b"x").decode(),
                    "offset": 0,
                    "next_offset": 1,
                    "done": True,
                }
                data[change] = {"offset": 1, "size": 0, "done": False, "data": "!", "next_offset": 0}[change]
                return data

        with pytest.raises(DrawingTransportError):
            await DrawingClient(API()).read_image("abcdef123456")

    asyncio.run(run())


def test_client_checks_request_identity_before_polling_or_reading():
    class API:
        def __init__(self):
            self.calls = []

        async def call(self, name, **kwargs):
            self.calls.append(name.rsplit(".", 1)[-1])
            return {
                "accepted": True, "status": "completed", "reused": False, "task_id": "123456abcdef",
                "request_id": "another-request", "error": None, "generation_completed": True,
                "results_readable": True, "images": [{"size": 3, "index": 0}], "retry_after_ms": 0,
                "delivery": {"requested": False, "sent_count": 0, "status": "not_requested"},
            }

    async def run():
        api = API()
        client = DrawingClient(api)
        result = await client.generate("cat", request_id="own-request", wait_seconds=1)
        assert result.task_id is None and result.error.code == "SUBMISSION_UNKNOWN"
        assert api.calls == ["drawpic_submit"]
        with pytest.raises(DrawingTransportError, match="原请求键"):
            await client.wait("123456abcdef", request_id="own-request", wait_seconds=1)
        result = await client.recover("another-request", wait_seconds=1, read_images=False)
        assert result.status == "completed" and result.results_readable
        assert api.calls == ["drawpic_submit", "drawpic_task", "drawpic_request"]

    asyncio.run(run())


@pytest.mark.parametrize("mismatch", ["index", "task_id", "tiny_chunks"])
def test_client_bounds_fragmented_image_reads_and_rejects_wrong_source(mismatch):
    class API:
        calls = 0

        async def call(self, name, **kwargs):
            self.calls += 1
            offset = kwargs["offset"]
            return {
                **kwargs, "size": 100, "data": "YQ==", "filename": "x.png", "mime": "image/png",
                "task_id": "000000000000" if mismatch == "task_id" else kwargs["task_id"],
                "index": 1 if mismatch == "index" else kwargs["index"], "next_offset": offset + 1,
                "done": offset == 99, "error": None,
            }

    api = API()
    with pytest.raises(DrawingTransportError, match="图片分块"):
        asyncio.run(DrawingClient(api).read_image("abcdef123456"))
    assert api.calls <= 35 if mismatch == "tiny_chunks" else api.calls == 1


@pytest.mark.parametrize("outer", [True, False])
def test_late_sdk_receipt_cannot_escape_wait_budget_or_rpc_deadline(outer):
    class API:
        calls = 0

        async def call(self, name, **kwargs):
            self.calls += 1
            try:
                await asyncio.sleep(2)
            except asyncio.CancelledError:
                return {"accepted": True, "status": "running", "task_id": "abcdef123456", "reused": False}

    async def run():
        api = API()
        client = DrawingClient(api, rpc_timeout=1 if outer else 0.01)
        result = await client.generate("cat", wait_seconds=0.01 if outer else 1, request_id="same-request")
        assert api.calls == 1 and result.task_id is None and result.request_id == "same-request"
        assert result.error.code == "SUBMISSION_UNKNOWN" and result.wait_expired == outer

    asyncio.run(run())


@pytest.mark.parametrize("seconds", [True, 0, -1, float("nan"), float("inf"), None, "2"])
def test_drawing_client_rejects_non_time_values(seconds):
    with pytest.raises(ValueError):
        DrawingClient(None, rpc_timeout=seconds)
    with pytest.raises(ValueError):
        DrawingClient(None, poll_interval=seconds)
    with pytest.raises(ValueError):
        asyncio.run(DrawingClient(None).wait("abcdef123456", wait_seconds=seconds))
