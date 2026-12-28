"""持久参考资产、实际任务模式与显式开关；不调用真实模型。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import asyncio
import base64
import importlib
import json
import logging

import pytest

from test_workspace import _PACKAGE, image_bytes, make_plugin as make_plugin


def module(name):
    return importlib.import_module(f"{_PACKAGE}.src.maimai_drawpic.{name}")


@pytest.mark.parametrize("supplied,expected", [
    ("off", "off"), (" AUTO ", "auto"), ("required", "required"),
    ("self", "off"), ("", "off"), (None, "off"), (True, "off"),
    (1, "off"), ([], "off"), ({"value": "required"}, "off"),
])
def test_tool_self_reference_defaults_invalid_values_to_off_after_host_schema_validation(make_plugin, supplied, expected):
    from jsonschema import validate

    schema = module("interfaces.tools.schemas").DRAW_TOOL_PARAMETERS_SCHEMA
    request = {"prompt": "海边的麦麦", "reference_options": {"self_reference": supplied}}
    validate(request, schema)
    plugin = make_plugin(False)
    plugin.config.general.references.self_reference_enabled = True
    options = plugin._drawing_reference_options(
        {"message": {"raw_message": [{"type": "text", "data": "画你在海边的样子"}]}}, request["reference_options"],
    )
    parsed = module("domain.references").ReferenceOptions.model_validate(options)
    assert parsed.self_reference == expected and parsed.user_request == "画你在海边的样子"
    if supplied != expected:
        with pytest.raises(ValueError):
            module("domain.references").ReferenceOptions.model_validate({"self_reference": supplied, "user_request": "原话"})


@pytest.mark.parametrize("supplied", ["auto", "required", "self", None, True])
def test_disabled_self_reference_ignores_llm_selection(make_plugin, supplied):
    plugin = make_plugin(False)
    assert not plugin.config.general.references.self_reference_enabled
    result = plugin._drawing_reference_options({}, {
        "self_reference": supplied, "self_reference_ids": ["missing"], "self_reference_tags": ["自拍"],
    })
    assert result == {"self_reference": "off", "material_sources": []}


@pytest.mark.parametrize("supplied", [None, {}, "{}", "", "  ", "null"])
def test_chat_reference_options_accept_empty_optional_value(make_plugin, supplied):
    plugin = make_plugin(False)
    values = plugin._drawing_reference_options({}, supplied)
    assert values == {"self_reference": "off", "material_sources": []}


@pytest.mark.parametrize("serialized", [False, True])
@pytest.mark.parametrize("self_enabled", [False, True])
@pytest.mark.parametrize("sources", [[], ["chat"], ["web"], ["chat", "web"]])
def test_chat_reference_options_decode_json_before_applying_source_switches(make_plugin, serialized, self_enabled, sources):
    plugin = make_plugin(False)
    refs = plugin.config.general.references
    refs.self_reference_enabled = self_enabled
    refs.allow_chat_material_search = "chat" in sources
    refs.allow_web_material_search = "web" in sources
    selection = {"self_reference": "required", "self_reference_tags": ["冬装"], "material_sources": ["chat", "web"],
                 "web_reference_subject": "甘雨"}
    supplied = json.dumps(selection, ensure_ascii=False) if serialized else selection
    values = plugin._drawing_reference_options({}, supplied, prompt="画甘雨")
    parsed = module("domain.references").ChatReferenceOptions.model_validate(values)
    assert parsed.self_reference == ("required" if self_enabled else "off")
    assert parsed.self_reference_tags == (["冬装"] if self_enabled else [])
    assert parsed.material_sources == sources
    assert parsed.web_reference_subject == ("甘雨" if "web" in sources else "")
    assert not sources or parsed.user_request == "画甘雨"
    assert selection["material_sources"] == ["chat", "web"] and selection["self_reference_tags"] == ["冬装"]


@pytest.mark.parametrize("supplied", [
    "off", "{malformed}", "[]", "true", "123", '"{}"', ["off"],
    [("self_reference", "required")], [], False, 0,
    pytest.param('{"user_request":"' + "猫" * 22000 + '"}', id="oversized-json"),
])
def test_chat_reference_options_reject_invalid_objects_without_echoing_input(make_plugin, supplied):
    plugin = make_plugin(False)
    with pytest.raises(ValueError, match="参考选项 reference_options 必须为 JSON 对象"):
        plugin._drawing_reference_options({}, supplied)


def test_serialized_chat_reference_options_cannot_confirm_multi_reference(make_plugin):
    plugin = make_plugin(False)
    with pytest.raises(ValueError, match="多图能力必须由用户确认"):
        plugin._drawing_reference_options({}, '{"multi_reference_confirmed":true}')


@pytest.mark.parametrize("method,with_image", [
    ("handle_draw", False), ("handle_styled_draw", False), ("handle_edit_image", True),
])
def test_serialized_chat_reference_options_reach_agnes_generation(make_plugin, monkeypatch, method, with_image):
    from test_api_settings import provide_streams

    async def run():
        plugin = make_plugin(False)
        config = plugin.get_plugin_config_data()
        config["general"]["references"]["self_reference_enabled"] = True
        config["general"]["failure_reason_enabled"] = False
        plugin.set_plugin_config(config)
        await plugin.on_load()
        try:
            provider_config = module("domain.configuration.platforms.agnes").AgnesModelConfig().model_dump(mode="json")
            provider_config.update(api_key="fixture-agnes-key", models=["agnes-image-2.5-flash"])
            saved = await plugin.workspace_provider_save(json.dumps({
                "kind": "agnes", "name": "Drawing", "config": provider_config,
            }), plugin._platform_store.revision)
            assert saved["saved"], saved
            provide_streams(plugin, monkeypatch)
            raw = image_bytes()
            if with_image:
                await asyncio.to_thread(plugin._workspace().tasks.references.update,
                                        revision=0, operation="save", name="默认图", tags=[], raw=raw)
            output = image_bytes("navy")
            post = AsyncMock(return_value={"data": [{"b64_json": base64.b64encode(output).decode("ascii")}]})
            monkeypatch.setattr(module("infrastructure.providers.agnes").AgnesImage, "_post_json", post)
            llm = AsyncMock(side_effect=AssertionError("不应触发素材识别"))
            monkeypatch.setattr(plugin.ctx.llm, "generate", llm)
            stream_service = plugin._require_stream_service()
            send = AsyncMock(return_value=1)
            failure_notice = AsyncMock()
            monkeypatch.setattr(stream_service, "send_generated_images_with_fallback", send)
            monkeypatch.setattr(stream_service, "send_text_with_fallback", failure_notice)
            stream = {"stream_id": "actual-stream", "group_id": "B" * 32, "platform": "qq"}
            handler = getattr(plugin, method)
            result = await handler("cat", reference_options='{"self_reference":', **stream)
            assert not result["success"] and "参考选项 reference_options" in result["message"]
            assert not plugin._task_store.snapshot()
            post.assert_not_awaited()
            failure_notice.assert_not_awaited()

            options = json.dumps({"self_reference": "required" if with_image else "off", "material_sources": []})
            result = await handler("cat", reference_options=options, **stream)
            assert result["success"], result
            await asyncio.gather(*tuple(plugin._require_draw_service().background_tasks))
            assert plugin._task_store.get_task(result["task_id"]).status == "completed"
            post.assert_awaited_once()
            payload = post.await_args.args[1]
            assert payload["model"] == "agnes-image-2.5-flash"
            if with_image:
                assert payload["extra_body"]["image"] == ["data:image/png;base64," + base64.b64encode(raw).decode("ascii")]
            else:
                assert payload["return_base64"] is True and "extra_body" not in payload
            send.assert_awaited_once()
            assert send.await_args.kwargs["image_bytes_list"] == [output]
            llm.assert_not_awaited()
        finally:
            await plugin.on_unload()

    asyncio.run(run())


@pytest.mark.parametrize("kind, adapter, model, supports_edit", [
    ("openai", "openai.OpenaiImage", "gpt-image-2.5", True),
    ("google", "gemini.GoogleImage", "gemini-3.1-flash-image", True),
    ("aliyun", "aliyun.AliyunImage", "qwen-image-3.0", True),
    ("volcengine", "volcengine.VolcengineImage", "doubao-seedream-5-0-flash-260915", True),
    ("siliconflow", "siliconflow.SiliconFlowImage", "Kwai-Kolors/Kolors", True),
    ("zhipu", "zhipu.ZhipuImage", "glm-image", False),
    ("minimax", "minimax.MiniMaxImage", "MiniMax-H3-Image", True),
    ("novelai", "novelai.NovelAIImage", "nai-diffusion-5-full", True),
    ("comfyui", "comfyui.ComfyUIImage", "comfyui", True),
    ("agnes", "agnes.AgnesImage", "agnes-image-2.5-flash", True),
])
@pytest.mark.parametrize("self_enabled", [False, True])
def test_reference_option_formats_preserve_platform_routing_and_switches(
    make_plugin, monkeypatch, kind, adapter, model, supports_edit, self_enabled,
):
    from test_api_settings import provide_streams

    async def run():
        plugin = make_plugin(False)
        config = plugin.get_plugin_config_data()
        config["general"]["references"].update(self_reference_enabled=self_enabled,
                                               allow_chat_material_search=False, allow_web_material_search=False)
        config["general"].update(failure_reason_enabled=False, group_quota_enabled=False)
        plugin.set_plugin_config(config)
        await plugin.on_load()
        try:
            store = module("infrastructure.storage.platforms").WorkspaceConfigStore
            provider_config = store.platform_model(kind)().model_dump(mode="json")
            provider_config["enabled"] = True
            if "rewrite_prompt_to_english" in provider_config:
                provider_config["rewrite_prompt_to_english"] = False
            if "api_key" in provider_config:
                provider_config["api_key"] = "fixture-key"
            if "models" in provider_config:
                provider_config["models"] = [model]
            saved = await plugin.workspace_provider_save(json.dumps({
                "kind": kind, "name": "Drawing", "config": provider_config,
            }), plugin._platform_store.revision)
            assert saved.get("saved"), saved
            provide_streams(plugin, monkeypatch)
            raw = image_bytes()
            gallery = await asyncio.to_thread(plugin._workspace().tasks.references.update,
                                              revision=0, operation="save", name="默认图", tags=[], raw=raw)
            selection = {"self_reference": "required", "self_reference_ids": [gallery["assets"][0]["id"]],
                         "material_sources": ["chat", "web"], "web_reference_subject": "甘雨"}
            module_name, class_name = adapter.split(".")
            provider_class = getattr(module(f"infrastructure.providers.{module_name}"), class_name)
            draw = AsyncMock(return_value=[raw])
            edit = AsyncMock(return_value=[image_bytes("navy")])
            monkeypatch.setattr(provider_class, "generate_images", draw)
            monkeypatch.setattr(provider_class, "edit_images", edit)
            if kind == "aliyun":
                monkeypatch.setattr(provider_class, "edit_images_with_urls", edit)
            recognize = AsyncMock(side_effect=AssertionError("关闭的素材来源不应调用识别模型"))
            monkeypatch.setattr(plugin.ctx.llm, "generate", recognize)
            monkeypatch.setattr(plugin._require_stream_service(), "send_generated_images_with_fallback", AsyncMock(return_value=1))
            stream = {"stream_id": "actual-stream", "group_id": "B" * 32, "platform": "qq"}
            for options in (selection, json.dumps(selection)):
                result = await plugin.handle_draw("cat", reference_options=options, **stream)
                if self_enabled and not supports_edit:
                    assert not result["success"] and "不支持图生图" in result["message"]
                    assert plugin._task_store.get_task_count() == 0
                    continue
                assert result["success"], result
                await asyncio.gather(*tuple(plugin._require_draw_service().background_tasks))
                record = plugin._task_store.get_task(result["task_id"])
                assert record.status == "completed" and record.task_type == ("edit_image" if self_enabled else "draw")
                assert record.model == f"Drawing/{model}"
            recognize.assert_not_awaited()
            if self_enabled and supports_edit:
                draw.assert_not_awaited()
                assert edit.await_count == 2
                assert all(call.args[1:3] == (model, [raw]) for call in edit.await_args_list)
            elif self_enabled:
                draw.assert_not_awaited()
                edit.assert_not_awaited()
            else:
                edit.assert_not_awaited()
                assert draw.await_count == 2 and all(call.args[1] == model for call in draw.await_args_list)
        finally:
            await plugin.on_unload()

    asyncio.run(run())


@pytest.mark.parametrize("selection", [
    {}, {"self_reference": "auto"}, {"self_reference": True},
    {"self_reference": "auto", "self_reference_ids": ["missing"], "self_reference_tags": ["冬装"]},
])
def test_tool_without_original_request_disables_optional_recognition(make_plugin, selection):
    plugin = make_plugin(False)
    plugin.config.general.references.self_reference_enabled = True
    values = plugin._drawing_reference_options({}, selection)
    parsed = module("domain.references").ReferenceOptions.model_validate(values)
    assert parsed.self_reference == "off" and parsed.material_sources == []
    assert not parsed.self_reference_ids and not parsed.self_reference_tags


@pytest.mark.parametrize("sources", [["chat"], ["web"], ["chat", "web"]])
def test_missing_host_message_only_disables_auto_for_explicit_material_search(make_plugin, sources):
    plugin = make_plugin(False)
    plugin.config.general.references.self_reference_enabled = True
    plugin.config.general.references.allow_chat_material_search = True
    plugin.config.general.references.allow_web_material_search = True
    options = {"self_reference": "auto", "material_sources": sources, "self_reference_tags": ["冬装"]}
    values = plugin._drawing_reference_options({}, options)
    assert values["self_reference"] == "off" and values["material_sources"] == sources
    with pytest.raises(ValueError, match="user_request"):
        module("domain.references").ReferenceOptions.model_validate(values)
    values = plugin._drawing_reference_options({}, {**options, "user_request": "画甘雨"})
    parsed = module("domain.references").ReferenceOptions.model_validate(values)
    assert parsed.self_reference == "off" and parsed.self_reference_tags == []
    assert parsed.material_sources == sources and parsed.user_request == "画甘雨"
    values = plugin._drawing_reference_options({}, options, prompt="画甘雨")
    parsed = module("domain.references").ChatReferenceOptions.model_validate(values)
    assert parsed.self_reference == "off" and parsed.material_sources == sources and parsed.user_request == "画甘雨"


@pytest.mark.parametrize("serialized", [False, True])
@pytest.mark.parametrize("web_enabled, choice, expected", [
    (True, None, True), (True, ["web"], True), (True, [], False), (False, ["web"], False),
])
def test_chat_search_uses_resolved_subject_without_original_or_second_text_model(
    make_plugin, monkeypatch, web_enabled, choice, expected, serialized,
):
    from test_api_settings import provide_streams

    async def run():
        plugin = make_plugin()
        values = plugin.get_plugin_config_data()
        values["general"]["references"].update(
            allow_chat_material_search=True, allow_web_material_search=web_enabled, self_reference_enabled=True,
            material_vision_timeout_seconds=300, material_vision_attempts=2,
        )
        plugin.set_plugin_config(values)
        await plugin.on_load()
        try:
            provide_streams(plugin, monkeypatch)
            recognition = module("application.references.recognition")
            candidate = module("domain.references").ReferenceImage(image_bytes(), "web")
            web = AsyncMock(return_value=[candidate])
            llm = AsyncMock(return_value={"success": True, "response": '{"matches": true}'})
            generate = AsyncMock(return_value=[image_bytes()])
            monkeypatch.setattr(plugin.ctx.llm, "generate", llm)
            monkeypatch.setattr(module("infrastructure.references.materials").MaterialSource, "web", web)
            service = plugin._require_draw_service()
            monkeypatch.setattr(service, "_run_image_request_attempt", generate)
            monkeypatch.setattr(plugin._require_stream_service(), "send_generated_images_with_fallback", AsyncMock(return_value=1))
            options = {"self_reference": "auto", "web_reference_subject": "DeepSeek 娘"}
            if choice is not None:
                options["material_sources"] = choice
            result = await plugin.handle_draw(
                "画 DeepSeek 娘", reference_options=json.dumps(options) if serialized else options,
                stream_id="actual-stream", user_id="A" * 32, group_id="B" * 32, platform="qq",
            )
            assert result["success"], result
            assert "绘图任务已受理" in result["message"] and "正在准备绘图输入" in result["message"]
            await asyncio.gather(*tuple(service.background_tasks))
            assert plugin._task_store.get_task(result["task_id"]).status == "completed"
            assert generate.await_args.kwargs["source_image_bytes_list"] == ([candidate.raw] if expected else [])
            if expected:
                web.assert_awaited_once_with("DeepSeek 娘 参考图", subject="DeepSeek 娘")
                llm.assert_awaited_once()
                assert isinstance(llm.await_args.args[0], list)
                assert llm.await_args.kwargs["rpc_timeout_ms"] == 300000
            else:
                web.assert_not_awaited()
                llm.assert_not_awaited()
        finally:
            await plugin.on_unload()

    public_options = module("domain.references").ReferenceOptions
    with pytest.raises(ValueError, match="web_reference_subject"):
        public_options.model_validate({"web_reference_subject": "DeepSeek 娘"})
    asyncio.run(run())


def test_material_preparation_timeout_uses_workspace_setting(make_plugin, monkeypatch):
    from test_api_settings import provide_streams

    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:
            snapshot = await plugin.workspace_bootstrap()
            assert snapshot["settings"]["general"]["references"]["material_preparation_timeout_seconds"] == 90
            snapshot["settings"]["general"]["references"].update(
                allow_web_material_search=True, material_preparation_timeout_seconds=600,
            )
            snapshot["settings"]["general"]["failure_reason_enabled"] = False
            saved = await plugin.workspace_settings_save(json.dumps(snapshot["settings"]), snapshot["revision"])
            assert saved["saved"]
            provide_streams(plugin, monkeypatch)
            deadlines = []

            def expire_preparation(seconds):
                deadlines.append(seconds)
                return asyncio.timeout(0)

            async def search(*args, **kwargs):
                await asyncio.Future()

            execution = module("application.drawing.execution")
            runtime_asyncio = SimpleNamespace(
                timeout=expire_preparation, CancelledError=asyncio.CancelledError, to_thread=asyncio.to_thread,
            )
            monkeypatch.setattr(execution, "asyncio", runtime_asyncio)
            monkeypatch.setattr(module("infrastructure.references.materials").MaterialSource, "web", search)
            service = plugin._require_draw_service()
            generate = AsyncMock()
            monkeypatch.setattr(service, "_run_image_request_attempt", generate)
            monkeypatch.setattr(plugin._require_stream_service(), "send_generated_images_with_fallback", AsyncMock(return_value=1))
            result = await plugin.handle_draw(
                "画甘雨", reference_options={"web_reference_subject": "甘雨"},
                stream_id="actual-stream", user_id="A" * 32, group_id="B" * 32, platform="qq",
            )
            assert result["success"], result
            await asyncio.gather(*tuple(service.background_tasks))
            task = plugin._task_store.get_task(result["task_id"])
            assert deadlines == [600]
            assert task.error["code"] == "MATERIAL_PREPARATION_TIMEOUT"
            assert "600 秒" in task.error["message"]
            generate.assert_not_awaited()
        finally:
            await plugin.on_unload()

    asyncio.run(run())


@pytest.mark.parametrize("serialized", [False, True])
@pytest.mark.parametrize("message,expected,mode", [
    ({"processed_plain_text": "画你穿冬装的样子"}, "画你穿冬装的样子", "off"),
    ({"raw_message": [], "processed_plain_text": "图中是麦麦"}, "图中是麦麦", "off"),
    ({"processed_plain_text": " ", "raw_message": [{"type": "text", "data": "画你穿冬装的样子"}]}, "画你穿冬装的样子", "auto"),
    ({"processed_plain_text": "图片里有一位人物", "raw_message": [{"type": "image", "data": "图片里有一位人物"}]}, "", "off"),
    ({"raw_message": [{"type": "text", "data": "画你"}, {"type": "image", "data": "人物描述"}, {"type": "text", "data": "在海边"}]}, "画你在海边", "auto"),
    ({"raw_message": [{"type": "text", "data": "画"}, {"type": "at", "data": {"target_user_nickname": "麦麦"}}]}, "画@麦麦", "auto"),
    ({"raw_message": [{"type": "voice", "data": "画你在海边"}]}, "画你在海边", "auto"),
])
def test_tool_uses_current_message_instead_of_llm_rewritten_request(make_plugin, message, expected, mode, serialized):
    plugin = make_plugin(False)
    plugin.config.general.references.self_reference_enabled = True
    options = {"self_reference": "auto", "user_request": "LLM 改写的提示词"}
    values = plugin._drawing_reference_options({"message": message}, json.dumps(options) if serialized else options)
    assert values["user_request"] == expected and values["self_reference"] == mode


def test_current_message_fills_auto_request_without_llm_input(make_plugin):
    plugin = make_plugin(False)
    plugin.config.general.references.self_reference_enabled = True
    values = plugin._drawing_reference_options(
        {"message": {"raw_message": [{"type": "text", "data": "画你在海边"}]}}, {"self_reference": "auto"},
    )
    parsed = module("domain.references").ReferenceOptions.model_validate(values)
    assert parsed.self_reference == "auto" and parsed.user_request == "画你在海边"


@pytest.mark.parametrize("selection", [
    {}, {"self_reference": "auto"}, {"self_reference": True}, {"self_reference": "required"},
    {"self_reference": "auto", "user_request": "画你的自拍"},
    {"self_reference": "auto", "user_request": "画你的自拍", "self_reference_ids": ["missing"], "material_sources": []},
])
def test_chat_without_original_request_still_generates_without_optional_recognition(make_plugin, monkeypatch, selection):
    from test_api_settings import provide_streams

    async def run():
        plugin = make_plugin()
        values = plugin.get_plugin_config_data()
        values["general"].update(failure_reason_enabled=False)
        values["general"]["references"].update(
            self_reference_enabled=True, allow_chat_material_search=True, allow_web_material_search=True,
        )
        plugin.set_plugin_config(values)
        await plugin.on_load()
        try:
            provide_streams(plugin, monkeypatch)
            requires_self = selection.get("self_reference") == "required"
            if requires_self:
                await asyncio.to_thread(plugin._workspace().tasks.references.update,
                                        revision=0, operation="save", name="默认图", tags=[], raw=image_bytes())
            service = plugin._require_draw_service()
            generate = AsyncMock(return_value=[image_bytes()])
            llm = AsyncMock(side_effect=AssertionError("missing original must not trigger recognition"))
            monkeypatch.setattr(service, "_run_image_request_attempt", generate)
            monkeypatch.setattr(plugin.ctx.llm, "generate", llm)
            monkeypatch.setattr(plugin._require_stream_service(), "send_generated_images_with_fallback", AsyncMock(return_value=1))
            result = await plugin.handle_draw(
                "cat", reference_options=selection or None,
                stream_id="actual-stream", user_id="A" * 32, group_id="B" * 32, platform="qq",
            )
            assert result["success"]
            await asyncio.gather(*tuple(service.background_tasks))
            record = plugin._task_store.get_task(result["task_id"])
            assert record.status == "completed" and generate.await_count == 1
            assert generate.call_args.kwargs["source_image_bytes_list"] == ([image_bytes()] if requires_self else [])
            llm.assert_not_awaited()
        finally:
            await plugin.on_unload()
    asyncio.run(run())


def test_chat_edit_requires_an_effective_image_source_before_submission(make_plugin, monkeypatch):
    from test_api_settings import provide_streams

    async def run():
        plugin = make_plugin()
        config = plugin.get_plugin_config_data()
        config["general"]["references"]["self_reference_enabled"] = True
        config["general"]["failure_reason_enabled"] = False
        plugin.set_plugin_config(config)
        await plugin.on_load()
        try:
            provide_streams(plugin, monkeypatch)
            stream = {"stream_id": "actual-stream", "user_id": "A" * 32, "group_id": "B" * 32, "platform": "qq"}
            service = plugin._require_draw_service()
            generate = AsyncMock(return_value=[image_bytes()])
            monkeypatch.setattr(service, "_run_image_request_attempt", generate)
            monkeypatch.setattr(plugin._require_stream_service(), "send_generated_images_with_fallback", AsyncMock(return_value=1))
            denied = await plugin.handle_edit_image("换背景", reference_options={"self_reference": "auto"}, **stream)
            assert not denied["success"] and "图生图需要真实源图片" in denied["message"]
            assert not plugin._task_store.snapshot()
            asset = await asyncio.to_thread(plugin._workspace().tasks.references.update, revision=0, operation="save",
                                            kind="preset", name="夜景", tags=[], raw=image_bytes())
            accepted = await plugin.handle_edit_image("换背景", reference_options={
                "self_reference": "off", "reference_ids": [asset["assets"][0]["id"]],
            }, **stream)
            assert accepted["success"]
            await asyncio.gather(*tuple(service.background_tasks))
            assert plugin._task_store.get_task(accepted["task_id"]).status == "completed"
            assert generate.await_args.kwargs["source_image_bytes_list"] == [image_bytes()]
        finally:
            await plugin.on_unload()

    asyncio.run(run())


@pytest.mark.parametrize("selection", [{"self_reference": "required"}, {"self_reference": "required", "material_sources": []}])
def test_chat_self_portrait_uses_only_gallery_with_sources_enabled(make_plugin, monkeypatch, selection):
    from test_api_settings import provide_streams

    async def run():
        plugin = make_plugin()
        config = plugin.get_plugin_config_data()
        config["general"]["references"].update(
            self_reference_enabled=True, allow_chat_material_search=True, allow_web_material_search=True,
        )
        plugin.set_plugin_config(config)
        await plugin.on_load()
        try:
            provide_streams(plugin, monkeypatch)
            await asyncio.to_thread(plugin._workspace().tasks.references.update,
                                    revision=0, operation="save", name="默认自我图", tags=[], raw=image_bytes())
            service = plugin._require_draw_service()
            generate = AsyncMock(return_value=[image_bytes()])
            recognize = AsyncMock(side_effect=AssertionError("独立的自画像不需要调用素材识别模型"))
            monkeypatch.setattr(service, "_run_image_request_attempt", generate)
            monkeypatch.setattr(plugin.ctx.llm, "generate", recognize)
            monkeypatch.setattr(plugin._require_stream_service(), "send_generated_images_with_fallback", AsyncMock(return_value=1))
            receipt = await plugin.handle_edit_image(
                "汀芽的自画像", reference_options=selection, stream_id="actual-stream",
                user_id="A" * 32, group_id="B" * 32, platform="qq",
                message={"raw_message": [
                    {"type": "at", "data": {"target_user_nickname": "汀芽"}},
                    {"type": "text", "data": " 自画像"},
                ]},
            )
            assert receipt["success"]
            await asyncio.gather(*tuple(service.background_tasks))
            assert plugin._task_store.get_task(receipt["task_id"]).status == "completed"
            generate.assert_awaited_once()
            assert generate.await_args.kwargs["source_image_bytes_list"] == [image_bytes()]
            recognize.assert_not_awaited()
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_chat_self_reference_preserves_explicit_material_search(make_plugin):
    plugin = make_plugin(False)
    plugin.config.general.references.self_reference_enabled = True
    plugin.config.general.references.allow_web_material_search = True
    options = plugin._drawing_reference_options(
        {"message": {"raw_message": [{"type": "text", "data": "画你和甘雨合照"}]}},
        {"self_reference": "required", "material_sources": ["web"]},
    )
    assert options["self_reference"] == "required" and options["material_sources"] == ["web"]


def test_chat_tool_keeps_enabled_sources_and_leaves_invalid_values_for_validation(make_plugin):
    plugin = make_plugin(False)
    plugin.config.general.references.allow_web_material_search = True
    request = {"user_request": "画甘雨", "material_sources": ["chat", "web", "invalid"]}
    values = plugin._drawing_reference_options({}, request)
    assert values["material_sources"] == ["web", "invalid"]
    assert request["material_sources"] == ["chat", "web", "invalid"]
    with pytest.raises(ValueError, match="material_sources"):
        module("domain.references").ReferenceOptions.model_validate(values)


def test_chat_tool_ignores_disabled_source_and_still_draws(make_plugin, monkeypatch):
    from test_api_settings import provide_streams

    async def run():
        plugin = make_plugin()
        config = plugin.get_plugin_config_data()
        config["general"]["references"]["allow_web_material_search"] = True
        plugin.set_plugin_config(config)
        await plugin.on_load()
        try:
            provide_streams(plugin, monkeypatch)
            service = plugin._require_draw_service()
            generate = AsyncMock(return_value=[image_bytes()])
            recognize = AsyncMock(side_effect=AssertionError("关闭的来源不应触发素材识别"))
            monkeypatch.setattr(service, "_run_image_request_attempt", generate)
            monkeypatch.setattr(plugin.ctx.llm, "generate", recognize)
            monkeypatch.setattr(plugin._require_stream_service(), "send_generated_images_with_fallback", AsyncMock(return_value=1))
            stream = {"stream_id": "actual-stream", "user_id": "A" * 32, "group_id": "B" * 32, "platform": "qq"}
            reference_options = {"material_sources": ["chat"]}
            message = {"raw_message": [{"type": "text", "data": "画一只猫"}]}
            receipt = await plugin.handle_draw("一只猫", reference_options=reference_options, message=message, **stream)
            assert receipt["success"]
            await asyncio.gather(*tuple(service.background_tasks))
            assert plugin._task_store.get_task(receipt["task_id"]).status == "completed"
            assert generate.await_args.kwargs["source_image_bytes_list"] == []
            recognize.assert_not_awaited()

            edit = await plugin.handle_edit_image("换背景", reference_options=reference_options, message=message, **stream)
            assert not edit["success"] and "图生图需要真实源图片" in edit["message"]
            generate.assert_awaited_once()
            recognize.assert_not_awaited()
        finally:
            await plugin.on_unload()

    asyncio.run(run())


@pytest.mark.parametrize("selection", ["off", "auto"])
@pytest.mark.parametrize("kind", ["bot", "character"])
def test_disabled_self_reference_never_reads_gallery_or_recognizes_self(monkeypatch, selection, kind):
    async def run():
        config = module("domain.configuration.models").DrawpicConfig()
        config.general.references.self_names = ["甘雨"]
        config.general.references.self_reference_ids = ["stale-first", "stale-second"]
        config.general.references.allow_web_material_search = True
        recognition = module("application.references.recognition")
        references = module("domain.references")
        self_subject = AsyncMock(side_effect=AssertionError("disabled self recognition"))
        monkeypatch.setattr(recognition.ReferenceRecognizer, "self_subject", self_subject)
        monkeypatch.setattr(recognition.ReferenceRecognizer, "needs", AsyncMock(return_value=recognition.MaterialNeeds(
            chat_followup=False, needs=[recognition.MaterialNeed(
                subject="甘雨", mention="甘雨", role="identity", kind=kind, web_search=True, query="甘雨 角色图鉴",
            )],
        )))
        monkeypatch.setattr(recognition.ReferenceRecognizer, "matches", AsyncMock(return_value=True))
        web = AsyncMock(return_value=[references.ReferenceImage(image_bytes(), "web")])
        monkeypatch.setattr(module("infrastructure.references.materials").MaterialSource, "web", web)
        store = SimpleNamespace(
            snapshot=Mock(side_effect=AssertionError("disabled gallery snapshot")),
            read=Mock(side_effect=AssertionError("disabled gallery read")),
            select_self=Mock(side_effect=AssertionError("disabled gallery selection")),
        )
        preparation = await module("application.references.service").freeze_reference_request(
            ctx=SimpleNamespace(logger=logging.getLogger("disabled-reference-test")), config=config, store=store,
            streams=None, prompt="画甘雨", style="", negative="", stream_id="",
            options=references.ReferenceOptions(self_reference=selection, user_request="画甘雨", material_sources=["web"]),
            images=[], urls=[],
        )
        result = await preparation.prepare("disabled-self")
        assert not preparation.frozen and not preparation.self_ids and not preparation.self_reference_used
        self_subject.assert_not_awaited()
        assert web.await_count == int(kind == "character")
        assert result.task_type == ("edit_image" if kind == "character" else "draw")
        assert "identity: bot" not in result.prompt
        assert "Self-reference guidance:" not in result.prompt
    asyncio.run(run())


@pytest.mark.parametrize("stage", ["self_recognition", "materials"])
def test_disabling_self_reference_during_preparation_prevents_use(tmp_path, monkeypatch, stage):
    async def run():
        config = module("domain.configuration.models").DrawpicConfig()
        config.general.references.self_reference_enabled = True
        config.general.references.allow_web_material_search = True
        store = module("infrastructure.storage.reference_assets").ReferenceAssetStore(tmp_path)
        store.update(revision=0, operation="save", name="默认自我图", tags=[], raw=image_bytes())
        recognition = module("application.references.recognition")

        async def subject(*args):
            if stage == "self_recognition":
                config.general.references.self_reference_enabled = False
            return "self"

        async def needs(*args, **kwargs):
            config.general.references.self_reference_enabled = False
            return recognition.MaterialNeeds(chat_followup=False, needs=[recognition.MaterialNeed(
                subject="围巾", mention="围巾", role="clothing", kind="object", web_search=True, query="围巾",
            )])

        monkeypatch.setattr(recognition.ReferenceRecognizer, "self_subject", subject)
        monkeypatch.setattr(recognition.ReferenceRecognizer, "needs", needs)
        match = AsyncMock(side_effect=AssertionError("关闭后不能把已选的自我图发送给素材识别模型"))
        monkeypatch.setattr(recognition.ReferenceRecognizer, "matches", match)
        preparation = await module("application.references.service").freeze_reference_request(
            ctx=SimpleNamespace(logger=logging.getLogger("disabled-reference-test")), config=config, store=store,
            streams=None, prompt="画你的自拍", style="", negative="", stream_id="",
            options=module("domain.references").ReferenceOptions(self_reference="auto", user_request="画你的自拍", material_sources=["web"]),
            images=[], urls=[], get_config=lambda: config,
        )
        with pytest.raises(module("domain.task_errors").TaskRequestError) as failure:
            await preparation.prepare("disabled-inflight")
        assert failure.value.code == "SELF_REFERENCE_DISABLED"
        match.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.parametrize("stage", ["review", "rewrite"])
def test_disabling_self_reference_before_provider_call_prevents_generation(make_plugin, monkeypatch, stage):
    from test_drawing_client import DrawingClient, LocalAPI

    async def run():
        plugin = make_plugin()
        values = plugin.get_plugin_config_data()
        values["general"]["references"]["self_reference_enabled"] = True
        plugin.set_plugin_config(values)
        await plugin.on_load()
        try:
            store = plugin._workspace().tasks.references
            await asyncio.to_thread(store.update, revision=0, operation="save", name="默认自我图", tags=[], raw=image_bytes())
            service = plugin._require_draw_service()

            async def disable(prompt, *args, **kwargs):
                plugin.config.general.references.self_reference_enabled = False
                return prompt

            method = "review_prompt_or_raise" if stage == "review" else "rewrite_prompt_to_english_if_needed"
            monkeypatch.setattr(service, method, disable)
            platform = Mock(side_effect=AssertionError("disabled reference reached provider"))
            monkeypatch.setattr(service.router, "require_platform_for_model", platform)
            result = await DrawingClient(LocalAPI(plugin), poll_interval=0.001).generate(
                "麦麦的自拍", task_type="edit_image", reference_options={"self_reference": "required"}, wait_seconds=5,
            )
            assert result.status == "failed" and result.error.code == "SELF_REFERENCE_DISABLED"
            platform.assert_not_called()
        finally:
            await plugin.on_unload()
    asyncio.run(run())


def test_auto_recognition_uses_bot_names_without_treating_drawing_words_as_identity(monkeypatch):
    async def run():
        recognition = module("application.references.recognition")
        captured = []

        async def response(self, prompt, image=None):
            captured.append(prompt)
            return {"subject": "other"}

        monkeypatch.setattr(recognition.ReferenceRecognizer, "_json", response)
        classifier = recognition.ReferenceRecognizer(SimpleNamespace())
        assert await classifier.self_subject("不要画你的自拍，画我的照片", ["麦麦", "小麦"]) == "other"
        assert "不要画你的自拍，画我的照片" in captured[0] and "不能仅凭" in captured[0]
        for prompts in module("application.references.prompts").PROMPTS.values():
            assert "麦麦" in prompts["self"].format(request="用户原话", names="麦麦")

    asyncio.run(run())


@pytest.mark.parametrize("user_text,followup,named,sources,expected", [
    ("画一只猫", False, False, ["chat", "web"], (0, 0, "draw")),
    ("画甘雨", False, True, ["chat", "web"], (0, 1, "edit_image")),
    ("画甘雨", False, True, ["chat"], (0, 0, "draw")),
    ("继续改刚才那张图", True, False, ["chat", "web"], (1, 0, "edit_image")),
    ("不要使用以前的图，画一只猫", False, False, ["chat", "web"], (0, 0, "draw")),
])
def test_material_triggers_only_fetch_sources_needed_for_this_request(tmp_path, monkeypatch, user_text, followup, named, sources, expected):
    async def run():
        recognition = module("application.references.recognition")
        service = module("application.references.service")
        references = module("domain.references")
        config = module("domain.configuration.models").DrawpicConfig()
        config.general.references.allow_chat_material_search = True
        config.general.references.allow_web_material_search = True
        counts = {"chat": 0, "web": 0}

        async def needs(self, original, *, source_count=0):
            assert original == user_text and source_count == 0
            return recognition.MaterialNeeds(chat_followup=followup, needs=[
                recognition.MaterialNeed(subject="甘雨", mention="甘雨", web_search=True, role="identity", query="甘雨 官方"),
            ] if named else [])

        async def chat(*args, **kwargs):
            counts["chat"] += 1
            return [references.ReferenceImage(image_bytes(), "chat", description="刚才的图片")]

        async def web(*args, **kwargs):
            counts["web"] += 1
            return [references.ReferenceImage(image_bytes(), "web")]

        async def matches(*args):
            return True

        async def context(stream_id):
            return {"stream_id": stream_id, "user_id": "1001", "group_id": "", "platform": "qq"}

        monkeypatch.setattr(recognition.ReferenceRecognizer, "needs", needs)
        monkeypatch.setattr(recognition.ReferenceRecognizer, "matches", matches)
        monkeypatch.setattr(service, "read_chat_materials", chat)
        monkeypatch.setattr(module("infrastructure.references.materials").MaterialSource, "web", web)
        prepared = await service.freeze_reference_request(
            ctx=SimpleNamespace(logger=logging.getLogger("trigger-test")), config=config,
            store=module("infrastructure.storage.reference_assets").ReferenceAssetStore(tmp_path),
            streams=SimpleNamespace(existing_stream_context=context), prompt=user_text, style="", negative="",
            stream_id="real-stream", options=references.ReferenceOptions(user_request=user_text, material_sources=sources),
            images=[], urls=[],
        )
        result = await prepared.prepare("trigger-test")
        assert (counts["chat"], counts["web"], result.task_type) == expected

    asyncio.run(run())


@pytest.mark.parametrize("followup", [False, True])
@pytest.mark.parametrize("multi_reference", [False, True])
def test_material_multi_reference_limits_automatic_images(make_plugin, monkeypatch, followup, multi_reference):
    from test_api_settings import provide_streams
    from test_drawing_client import DrawingClient, LocalAPI

    async def run():
        service = module("application.references.service")
        recognition = module("application.references.recognition")
        references = module("domain.references")
        raw = image_bytes()
        chat_image = references.ReferenceImage(raw + b"previous", "chat")
        subjects = ("甘雨", "刻晴")
        web_images = {
            subject: references.ReferenceImage(raw + subject.encode(), "web", url=f"https://example.org/{i}.png")
            for i, subject in enumerate(subjects)
        }
        chat = AsyncMock(return_value=[chat_image, references.ReferenceImage(raw + b"unrelated", "chat")])
        web = AsyncMock(side_effect=lambda query, *, subject: [web_images[subject]])
        plan = recognition.MaterialNeeds(chat_followup=followup, needs=[
            recognition.MaterialNeed(subject=subject, mention=subject, web_search=True, role="identity", query=subject)
            for subject in subjects
        ])
        monkeypatch.setattr(service, "read_chat_materials", chat)
        monkeypatch.setattr(recognition.ReferenceRecognizer, "needs", AsyncMock(return_value=plan))
        monkeypatch.setattr(recognition.ReferenceRecognizer, "matches",
                            AsyncMock(side_effect=lambda image, need: image.raw == web_images[need.subject].raw))
        monkeypatch.setattr(module("infrastructure.references.materials").MaterialSource, "web", web)
        plugin = make_plugin()
        await plugin.on_load()
        try:
            workspace = await plugin.workspace_bootstrap()
            refs = workspace["settings"]["general"]["references"]
            assert refs["allow_material_multi_reference"] is False
            refs.update(allow_chat_material_search=True, allow_web_material_search=True,
                        allow_material_multi_reference=multi_reference)
            await plugin.workspace_settings_save(json.dumps(workspace["settings"]), workspace["revision"])
            provide_streams(plugin, monkeypatch)
            generate = AsyncMock(return_value=[raw])
            sender = AsyncMock(return_value=1)
            monkeypatch.setattr(plugin._require_draw_service(), "_run_image_request_attempt", generate)
            monkeypatch.setattr(plugin._require_stream_service(), "send_generated_images_with_fallback", sender)
            client = DrawingClient(LocalAPI(plugin), poll_interval=0.001)
            result = await client.generate("画甘雨和刻晴", task_type="edit_image", stream_id="actual-stream",
                                           reference_options={"user_request": "画甘雨和刻晴", "material_sources": ["chat", "web"],
                                                              "multi_reference_confirmed": True}, wait_seconds=5)
            assert result.status == "completed", result.error
            candidates = ([chat_image] if followup else []) + list(web_images.values())
            expected = candidates if multi_reference else candidates[:1]
            generate.assert_awaited_once()
            assert generate.await_args.kwargs["source_image_bytes_list"] == [image.raw for image in expected]
            assert generate.await_args.kwargs["source_image_urls"] == [image.url for image in expected]
            assert web.await_count == len(expected) - int(followup)
            assert chat.await_count == int(followup)
        finally:
            await plugin.on_unload()

    asyncio.run(run())


@pytest.mark.parametrize("status,expected,calls", [("match", True, 1), ("mismatch", False, 1), ("uncertain", True, 2)])
def test_cached_chat_description_reuses_text_before_viewing_image(status, expected, calls):
    async def run():
        recognition = module("application.references.recognition")
        prompts = []

        async def generate(prompt, **kwargs):
            assert kwargs["task_name"] == "vlm" and kwargs["model_name"] == "fast-multimodal"
            prompts.append(prompt)
            payload = {"result": status} if len(prompts) == 1 else {"matches": True}
            return {"success": True, "response": json.dumps(payload)}

        classifier = recognition.ReferenceRecognizer(SimpleNamespace(llm=SimpleNamespace(generate=generate)), "fast-multimodal")
        image = module("domain.references").ReferenceImage(image_bytes(), "chat", description="蓝发角色甘雨")
        need = recognition.MaterialNeed(subject="甘雨", mention="甘雨", web_search=True, role="identity", query="甘雨 官方")
        assert await classifier.matches(image, need) is expected
        assert len(prompts) == calls and isinstance(prompts[0], str)
        if calls == 2:
            assert isinstance(prompts[1], list)

    asyncio.run(run())


def test_material_queries_cannot_invent_entities_outside_original_request(monkeypatch):
    async def run():
        recognition = module("application.references.recognition")

        async def response(*args, **kwargs):
            return {"chat_followup": False, "needs": [{"subject": "甘雨", "mention": "甘雨", "role": "identity",
                    "kind": "character", "web_search": True, "query": "甘雨 官方"}]}

        monkeypatch.setattr(recognition.ReferenceRecognizer, "_json", response)
        with pytest.raises(ValueError, match="原始请求"):
            await recognition.ReferenceRecognizer(SimpleNamespace()).needs("画一只猫")
        for prompts in module("application.references.prompts").PROMPTS.values():
            assert "chat_followup" in prompts["needs"].format(request="画猫", source_count=0)

    asyncio.run(run())


def test_gallery_default_tags_revision_and_frozen_content(tmp_path):
    store = module("infrastructure.storage.reference_assets").ReferenceAssetStore(tmp_path)
    raw = image_bytes()
    first = store.update(revision=0, operation="save", name="默认", tags=["居家"], raw=raw, prompt="保留白色长发")
    identifier = first["assets"][0]["id"]
    assert first["default_reference_id"] == identifier
    second = store.update(revision=1, operation="save", name="冬装", tags=["冬装"], raw=raw)
    winter = second["assets"][1]["id"]
    assert second["default_reference_id"] == identifier
    assert store.select_self(["冬装"]) == winter
    assert store.select_self([], "画你穿冬装") == winter
    assert store.select_self(["没有命中"]) == identifier
    with pytest.raises(ValueError, match="刷新"):
        store.update(revision=1, operation="default", asset_id=winter)
    frozen = store.read(identifier, kind="self")
    assert frozen.note == "保留白色长发"
    store.update(revision=2, operation="save", asset_id=identifier, name="替换", tags=[], raw=raw + b"version2")
    assert frozen.raw == raw and frozen.version != store.read(identifier, kind="self").version
    assert store.read(identifier, kind="self").note == "保留白色长发"
    current = store.update(revision=3, operation="delete", asset_id=identifier)
    assert current["default_reference_id"] == winter
    with pytest.raises(ValueError, match="引用"):
        store.update(revision=4, operation="delete", asset_id=winter, referenced_ids=[winter])
    assert store.update(revision=4, operation="delete", asset_id=winter)["default_reference_id"] == ""


def test_gallery_corruption_and_asset_scope_are_not_defaulted(tmp_path):
    store = module("infrastructure.storage.reference_assets").ReferenceAssetStore(tmp_path)
    result = store.update(revision=0, operation="save", name="场景", tags=[], kind="preset", raw=image_bytes())
    with pytest.raises(ValueError, match="用途"):
        store.read(result["assets"][0]["id"], kind="self")
    with pytest.raises(ValueError, match="ID"):
        store.read("../outside", kind="preset")
    original = store.index.read_text(encoding="utf-8")
    store.index.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError):
        store.snapshot()
    assert store.index.read_text(encoding="utf-8") == "{broken"
    store.index.write_text(original, encoding="utf-8")
    image = result["assets"][0]
    store._path(image["id"], image["version"]).write_bytes(b"broken")
    with pytest.raises(ValueError, match="版本"):
        store.read(image["id"], kind="preset")


def test_legacy_gallery_gains_empty_prompt_without_rewriting_index(tmp_path):
    store = module("infrastructure.storage.reference_assets").ReferenceAssetStore(tmp_path)
    snapshot = store.update(revision=0, operation="save", name="旧图片", tags=[], raw=image_bytes())
    identifier = snapshot["assets"][0]["id"]
    del snapshot["assets"][0]["prompt"]
    original = json.dumps(snapshot).encode()
    store.index.write_bytes(original)
    assert store.read(identifier, kind="self").note == ""
    assert store.index.read_bytes() == original
    with pytest.raises(ValueError, match="提示词"):
        store.update(revision=1, operation="save", asset_id=identifier, name="旧图片", tags=[], prompt="a" * 501)
    assert store.index.read_bytes() == original


@pytest.mark.parametrize("kind", ["self", "preset"])
def test_reference_image_prompt_is_frozen_and_used_in_generation(tmp_path, kind):
    async def run():
        config_module = module("domain.configuration.models")
        config = config_module.DrawpicConfig()
        store = module("infrastructure.storage.reference_assets").ReferenceAssetStore(tmp_path)
        snapshot = store.update(revision=0, operation="save", name="水彩参考", tags=[], kind=kind,
                                raw=image_bytes(), prompt="保留水彩笔触")
        identifier = snapshot["assets"][0]["id"]
        if kind == "self":
            config.general.references.self_reference_enabled = True
            options = module("domain.references").ReferenceOptions(self_reference="required")
            style = ""
        else:
            config.style.image_edit_presets_enabled = True
            config.style.presets = [config_module.StylePresetConfig(
                name="水彩", preset_type="image_to_image", reference_bindings=[{"asset_id": identifier}],
            )]
            options = module("domain.references").ReferenceOptions()
            style = "水彩"
        prepared = await module("application.references.service").freeze_reference_request(
            ctx=SimpleNamespace(logger=logging.getLogger("reference-test")), config=config, store=store,
            streams=None, prompt="画一只猫", style=style, negative="", stream_id="", options=options,
            images=[], urls=[], required_mode="edit_image",
        )
        store.update(revision=1, operation="save", asset_id=identifier, kind=kind,
                     name="水彩参考", tags=[], prompt="新的参考提示词")
        result = await prepared.prepare("frozen-prompt")
        assert result.prompt.count("保留水彩笔触") == 1
        assert "新的参考提示词" not in result.prompt
        assert result.images == [image_bytes()]

    asyncio.run(run())


@pytest.mark.parametrize("selection", ["explicit", "spaced", "default", "tag"])
def test_preset_can_supply_the_only_source_image(tmp_path, selection):
    async def run():
        config_module = module("domain.configuration.models")
        config = config_module.DrawpicConfig()
        store = module("infrastructure.storage.reference_assets").ReferenceAssetStore(tmp_path)
        snapshot = store.update(revision=0, operation="save", name="水彩参考", tags=[], kind="preset",
                                raw=image_bytes(), prompt="保留水彩笔触")
        config.style.image_edit_presets_enabled = True
        config.style.presets = [config_module.StylePresetConfig(
            name="水彩", preset_type="image_to_image", tags=["水彩"],
            reference_bindings=[{"asset_id": snapshot["assets"][0]["id"]}],
        )]
        if selection == "default":
            config.style.default_image_edit_preset = "水彩"
        preparation = await module("application.references.service").freeze_reference_request(
            ctx=SimpleNamespace(logger=logging.getLogger("reference-test")), config=config, store=store,
            streams=None, prompt="水彩猫" if selection == "tag" else "画猫",
            style={"explicit": "水彩", "spaced": " 水彩 "}.get(selection, ""), negative="", stream_id="",
            options=module("domain.references").ReferenceOptions(), images=[], urls=[], required_mode="edit_image",
        )
        result = await preparation.prepare("preset-only")
        assert result.task_type == "edit_image" and result.images == [image_bytes()]
        assert result.style == "水彩" and result.prompt.count("保留水彩笔触") == 1

    asyncio.run(run())


def test_presets_mode_defaults_and_legacy_contract():
    styles = module("domain.styles")
    config = module("domain.configuration.models")
    current = config.StyleConfig(default_style="水彩", presets=[
        config.StylePresetConfig(name="水彩", positive_prompt_template="watercolor, {prompt}"),
        config.StylePresetConfig(name="夜景", preset_type="image_to_image", positive_prompt_template="night, {prompt}"),
    ])
    resolver = styles.StylePromptResolver(current)
    assert resolver.resolve(style_name="", user_prompt="cat", task_type="draw").positive_prompt == "watercolor, cat"
    assert resolver.resolve(style_name="", user_prompt="cat", task_type="edit_image").positive_prompt == "cat"
    with pytest.raises(ValueError, match="未启用"):
        resolver.resolve(style_name="夜景", user_prompt="cat", task_type="edit_image")
    # 旧 API 未传任务模式，保留历史文字模板行为。
    assert resolver.resolve(style_name="", user_prompt="cat").positive_prompt == "watercolor, cat"
    current.image_edit_presets_enabled = True
    assert resolver.select_for_task("", "edit_image") is None
    current.presets[0].apply_to_image_edit = True
    assert resolver.select_for_task("", "edit_image").name == "水彩"
    current.default_image_edit_preset = "夜景"
    assert resolver.select_for_task("", "edit_image").name == "夜景"
    assert resolver.select_for_task("none", "edit_image") is None
    with pytest.raises(ValueError, match="不兼容"):
        resolver.select_for_task("夜景", "draw")
    current.default_image_edit_preset = "失效"
    with pytest.raises(ValueError):
        resolver.select_for_task("", "edit_image")


@pytest.mark.parametrize("values", [
    {"preset_type": "text_to_image", "reference_bindings": [{"asset_id": "id"}]},
    {"preset_type": "image_to_image", "apply_to_image_edit": True},
    {"preset_type": "image_to_image", "reference_bindings": [{"asset_id": "a"}, {"asset_id": "b"}]},
])
def test_invalid_preset_configuration_is_rejected(values):
    with pytest.raises(ValueError):
        module("domain.configuration.models").StylePresetConfig(**values)


@pytest.mark.parametrize("values", [
    {"self_reference": "auto"},
    {"self_reference_ids": ["id"]},
    {"material_sources": ["chat", "chat"], "user_request": "画猫"},
    {"material_sources": ["web"]},
    {"unknown": True},
])
def test_reference_options_reject_ambiguous_or_unknown_input(values):
    with pytest.raises(ValueError):
        module("domain.references").ReferenceOptions.model_validate(values)


def test_public_self_reference_opt_in_and_idempotent_frozen_asset(make_plugin, monkeypatch):
    from test_drawing_client import DrawingClient, LocalAPI

    async def run():
        plugin = make_plugin()
        values = plugin.get_plugin_config_data()
        values["general"]["references"]["self_reference_enabled"] = True
        plugin.set_plugin_config(values)
        await plugin.on_load()
        try:
            store = plugin._workspace().tasks.references
            first = await asyncio.to_thread(store.update, revision=0, operation="save", name="默认", tags=[], raw=image_bytes())
            selected = await asyncio.to_thread(store.update, revision=1, operation="save", name="冬装", tags=["冬装"], raw=image_bytes() + b"winter", prompt="保留白色长发")
            calls = []

            async def no_recognition(*args, **kwargs):
                raise AssertionError("未选择自动识别时不能调用 LLM")

            async def generate(**kwargs):
                calls.append(kwargs)
                return [image_bytes()]

            monkeypatch.setattr(plugin.ctx.llm, "generate", no_recognition)
            monkeypatch.setattr(plugin._require_draw_service(), "_run_image_request_attempt", generate)
            client = DrawingClient(LocalAPI(plugin), poll_interval=0.001)
            assert (await client.generate("cat", request_id="plain-refs-001", wait_seconds=5)).status == "completed"
            assert calls[-1]["task_type"] == "draw"
            assert "Self-reference guidance:" not in calls[-1]["prompt"]
            options = {"self_reference": "required", "self_reference_tags": ["冬装"]}
            result = await client.generate("麦麦", task_type="edit_image", request_id="self-refs-001", reference_options=options, wait_seconds=5)
            assert result.status == "completed" and calls[-1]["source_image_bytes_list"] == [image_bytes() + b"winter"]
            assert "identity: bot" in calls[-1]["prompt"]
            assert "保留白色长发" in calls[-1]["prompt"]
            default_self_prompt = module("domain.configuration.references").DEFAULT_SELF_REFERENCE_PROMPT
            assert calls[-1]["prompt"].count(default_self_prompt) == 1
            identifier = selected["assets"][1]["id"]
            await asyncio.to_thread(store.update, revision=2, operation="save", asset_id=identifier, name="新版", tags=[], raw=image_bytes() + b"changed")
            repeat = await client.submit("麦麦", task_type="edit_image", request_id="self-refs-001", reference_options=options)
            assert repeat.task_id == result.task_id and repeat.reused and len(calls) == 2
            directory = await client.references()
            assert directory["total"] == 2
            assert directory["chat_material_search_limit"] == 50
            assert set(directory["assets"][0]) == {"id", "name", "tags", "default", "kind", "version", "size", "prompt"}
            assert directory["assets"][0]["default"]
            conflict = await plugin.drawpic_submit("麦麦", reference_options=options)
            assert conflict["accepted"] is False and conflict["error"]["code"] == "TASK_MODE_CONFLICT"
            settings = await client.reference_settings()
            await client.set_reference_settings(revision=settings["revision"], self_reference_prompt="把本次画面画成单幅插画")
            monkeypatch.setattr(plugin._require_draw_service(), "_run_image_request_attempt", generate)
            recognize = AsyncMock(return_value={"success": True, "response": '{"subject":"self"}'})
            monkeypatch.setattr(plugin.ctx.llm, "generate", recognize)
            auto = await client.generate("肖像", task_type="edit_image", request_id="self-refs-auto",
                                         reference_options={"self_reference": "auto", "user_request": "给麦麦画一张肖像"},
                                         wait_seconds=5)
            assert auto.status == "completed" and calls[-1]["source_image_bytes_list"] == [image_bytes()]
            assert calls[-1]["prompt"].count("把本次画面画成单幅插画") == 1
            assert default_self_prompt not in calls[-1]["prompt"]
            recognize.assert_awaited_once()
            assert "给麦麦画一张肖像" in recognize.await_args.args[0]
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_source_flags_and_missing_chat_do_not_create_tasks(make_plugin):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:
            result = await plugin.drawpic_submit("甘雨", task_type="edit_image", reference_options={"user_request": "画甘雨", "material_sources": ["web"]})
            assert not result["accepted"] and result["error"]["code"] == "MATERIAL_SOURCE_DISABLED"
            assert not plugin._task_store.snapshot()
            result = await plugin.drawpic_submit("麦麦", task_type="edit_image", reference_options={'self_reference': 'required'})
            assert not result["accepted"] and result["error"]["code"] == "SELF_REFERENCE_DISABLED"
            assert not plugin._task_store.snapshot()
        finally:
            await plugin.on_unload()

    asyncio.run(run())


@pytest.mark.parametrize("attached_matches", [False, True])
def test_search_verifies_each_subject_and_reuse_does_not_search_again(make_plugin, monkeypatch, attached_matches):
    from test_drawing_client import DrawingClient, LocalAPI

    async def run():
        plugin = make_plugin()
        values = plugin.get_plugin_config_data()
        values["general"]["references"]["allow_web_material_search"] = True
        plugin.set_plugin_config(values)
        await plugin.on_load()
        try:
            counts = {"web": 0, "generation": 0}
            images = module("domain.references")

            needs = {"chat_followup": False, "needs": [
                {"subject": "甘雨", "mention": "甘雨", "web_search": True, "role": "identity", "query": "原神 甘雨 官方"},
            ]}
            replies = [
                {"success": True, "response": f"```json\n{json.dumps(needs, ensure_ascii=False)}\n```"},
                {"success": True, "response": json.dumps({"matches": attached_matches})},
            ]
            if not attached_matches:
                replies.append({"success": True, "response": '{"matches":true}'})
            recognize = AsyncMock(side_effect=replies)

            attached = image_bytes()
            web_image = attached + b"ganyu"
            expected_images = [attached] if attached_matches else [attached, web_image]
            expected_urls = [""] if attached_matches else ["", "https://example.org/ganyu.png"]

            async def web(self, query, *, subject=""):
                counts["web"] += 1
                assert query == "原神 甘雨 官方" and subject == "甘雨"
                return [images.ReferenceImage(web_image, "web", url="https://example.org/ganyu.png")]

            async def generate(**kwargs):
                counts["generation"] += 1
                assert kwargs["source_image_bytes_list"] == expected_images
                assert kwargs["source_image_urls"] == expected_urls
                assert "identity: 甘雨" in kwargs["prompt"]
                return [image_bytes()]

            monkeypatch.setattr(plugin.ctx.llm, "generate", recognize)
            monkeypatch.setattr(module("infrastructure.references.materials").MaterialSource, "web", web)
            monkeypatch.setattr(plugin._require_draw_service(), "_run_image_request_attempt", generate)
            client = DrawingClient(LocalAPI(plugin), poll_interval=0.001)
            options = {"user_request": "让图中的人物与甘雨合照", "material_sources": ["web"]}
            result = await client.generate("人物与甘雨合照", task_type="edit_image", source_images=[attached],
                                           reference_options=options, request_id="search-refs-001", wait_seconds=5)
            assert result.status == "completed"
            receipt = await client.submit("人物与甘雨合照", task_type="edit_image", source_images=[attached],
                                          reference_options=options, request_id="search-refs-001")
            assert receipt.reused and counts == {"web": int(not attached_matches), "generation": 1}
            assert recognize.await_count == 1 + len(expected_images)
            needs_call, *match_calls = recognize.await_args_list
            assert options["user_request"] in needs_call.args[0]
            for call, raw in zip(match_calls, expected_images, strict=True):
                image_part = call.args[0][0]["content"][1]
                assert image_part["type"] == "image"
                assert base64.b64decode(image_part["image_base64"]) == raw
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_multi_preset_public_write_requires_dialog_and_preserves_unspecified_fields(make_plugin):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:
            bootstrap = await plugin.workspace_bootstrap()
            binding_schema = bootstrap["schema"]["sections"]["style"]["fields"]["presets"]["item_fields"]["reference_bindings"]
            assert binding_schema["item_type"] == "object"
            assert set(binding_schema["item_fields"]) == {"asset_id", "role", "subject_id", "note"}
            result = await plugin.drawpic_presets("save", "多图", {"name": "多图", "preset_type": "image_to_image",
                "reference_bindings": [{"asset_id": "a"}, {"asset_id": "b"}], "multi_reference_confirmed": True})
            assert result["error"]["code"] == "MULTI_REFERENCE_CONFIRMATION_REQUIRED"
            await plugin.drawpic_presets("save", "水彩", {"name": "水彩", "tags": ["海边"], "apply_to_image_edit": True})
            await plugin.drawpic_presets("save", "水彩", {"name": "水彩", "description": "新版说明"})
            current = await plugin.drawpic_presets("get", "水彩")
            assert current["preset"]["tags"] == ["海边"] and current["preset"]["apply_to_image_edit"]
            assert current["preset"]["preset_type"] == "text_to_image"
            assert current["preset"]["description"] == "新版说明"
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_gallery_write_failure_keeps_previous_index_and_owned_file(tmp_path, monkeypatch):
    storage = module("infrastructure.storage.reference_assets")
    store = storage.ReferenceAssetStore(tmp_path)
    first = store.update(revision=0, operation="save", name="默认", tags=[], raw=image_bytes())
    before = store.index.read_bytes()

    def fail(*args):
        raise OSError("simulated index write failure")

    monkeypatch.setattr(storage, "write_json_atomically", fail)
    with pytest.raises(OSError):
        store.update(revision=1, operation="save", asset_id=first["assets"][0]["id"], name="替换", tags=[], raw=image_bytes() + b"new")
    assert store.index.read_bytes() == before
    assert len(list(store.root.glob("*.image"))) == 1
    assert store.read(first["assets"][0]["id"], kind="self").raw == image_bytes()
    store.index.unlink()
    with pytest.raises(ValueError, match="索引缺失"):
        store.snapshot()
    assert len(list(store.root.glob("*.image"))) == 1


@pytest.mark.parametrize("chat_fails", [False, True])
@pytest.mark.parametrize("live_limit", [20, 100])
def test_chat_material_order_and_errors_do_not_silently_enable_web(tmp_path, monkeypatch, chat_fails, live_limit):
    async def run():
        service = module("application.references.service")
        recognition = module("application.references.recognition")
        references = module("domain.references")
        config = module("domain.configuration.models").DrawpicConfig()
        config.general.references.allow_chat_material_search = True
        config.general.references.allow_web_material_search = True
        config.general.references.chat_material_search_limit = 70
        live = config.model_copy(deep=True)
        live.general.references.chat_material_search_limit = live_limit
        counts = {"chat": 0, "web": 0}

        async def context(stream_id):
            assert stream_id == "real-stream"
            return {"stream_id": stream_id, "user_id": "1001", "group_id": "", "platform": "qq"}

        async def chat(ctx, stream_id, *, message_limit, check_access, previous_for, supplied, requester_id):
            assert requester_id == '1001'
            check_access()
            counts["chat"] += 1
            assert message_limit == min(70, live_limit)
            assert previous_for == "画甘雨" and supplied == []
            if chat_fails:
                raise RuntimeError("chat service unavailable")
            return [references.ReferenceImage(image_bytes(), "chat")]

        async def web(self, query, *, subject=""):
            counts["web"] += 1
            return [references.ReferenceImage(image_bytes(), "web", url="https://example.org/ganyu.png")]

        async def needs(self, request, *, source_count=0):
            return recognition.MaterialNeeds(chat_followup=True, needs=[recognition.MaterialNeed(subject="甘雨", mention="甘雨", web_search=True, role="identity", query="甘雨 官方")])

        async def matches(self, image, need):
            return True

        monkeypatch.setattr(service, "read_chat_materials", chat)
        monkeypatch.setattr(recognition.ReferenceRecognizer, "needs", needs)
        monkeypatch.setattr(recognition.ReferenceRecognizer, "matches", matches)
        monkeypatch.setattr(module("infrastructure.references.materials").MaterialSource, "web", web)
        prepared = await service.freeze_reference_request(
            ctx=SimpleNamespace(logger=logging.getLogger("reference-test")), config=config,
            store=module("infrastructure.storage.reference_assets").ReferenceAssetStore(tmp_path),
            streams=SimpleNamespace(existing_stream_context=context), prompt="甘雨", style="", negative="",
            stream_id="real-stream", options=references.ReferenceOptions(user_request="画甘雨", material_sources=["chat", "web"]),
            images=[], urls=[], required_mode="edit_image", get_config=lambda: live,
        )
        if chat_fails:
            with pytest.raises(ValueError) as failure:
                await prepared.prepare("fixture")
            assert failure.value.code == "CHAT_MATERIAL_UNAVAILABLE" and counts == {"chat": 1, "web": 0}
        else:
            result = await prepared.prepare("fixture")
            assert result.task_type == "edit_image" and result.images == [image_bytes()]
            assert counts == {"chat": 1, "web": 0}

    asyncio.run(run())


@pytest.mark.parametrize("message_limit", [1, 50, 200])
def test_sdk_chat_materials_read_once_with_configured_limit_and_real_images(message_limit):
    from maibot_sdk import PluginContext

    async def run():
        calls = []
        raw = image_bytes()

        async def rpc(method, plugin_id, payload):
            assert method == "cap.call" and plugin_id == "chat-material-test"
            calls.append(payload)
            return {"success": True, "messages": [
                {"message_id": str(index), "is_self": index == message_limit - 1, "message_segments": [
                    {"type": "image", "base64": base64.b64encode(raw + bytes([index])).decode("ascii"),
                     "url": f"https://example.org/{index}.png", "data": f"MaiBot 已识别图片 {index}"},
                ]} for index in range(message_limit)
            ]}

        images = await module("application.references.chat").read_chat_materials(
            PluginContext("chat-material-test", rpc_call=rpc), "real-stream", message_limit=message_limit,
        )
        assert calls == [{"capability": "message.get_recent", "args": {
            "chat_id": "real-stream", "limit": message_limit, "hours": 24,
            "limit_mode": "latest", "include_binary_data": False,
        }}]
        assert [image.url for image in images] == [
            f"https://example.org/{index}.png" for index in reversed(range(message_limit))
        ][:6]
        assert all(image.raw == raw + bytes([message_limit - 1 - i]) and image.source == "chat" for i, image in enumerate(images))
        assert images[0].description == f"MaiBot 已识别图片 {message_limit - 1}"

    asyncio.run(run())


def test_chat_materials_reject_host_response_exceeding_search_limit():
    async def recent(*args, **kwargs):
        return [{}, {}]

    async def run():
        with pytest.raises(ValueError, match="搜索上限"):
            await module("application.references.chat").read_chat_materials(
                SimpleNamespace(call_capability=recent), "real-stream", message_limit=1,
            )

    asyncio.run(run())


@pytest.mark.parametrize("origin", ["input", "self", "preset"])
def test_reference_limit_counts_unique_images_before_acceptance(make_plugin, monkeypatch, origin):
    from test_drawing_client import DrawingClient, LocalAPI

    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:
            raw = image_bytes()
            style, options = "", {}
            if origin != "input":
                snapshot = await asyncio.to_thread(
                    plugin._workspace().tasks.references.update, revision=0, operation="save",
                    name="参考", tags=[], kind=origin, raw=raw,
                )
                workspace = await plugin.workspace_bootstrap()
                if origin == "self":
                    workspace["settings"]["general"]["references"]["self_reference_enabled"] = True
                    options = {"self_reference": "required"}
                else:
                    workspace["settings"]["style"].update(image_edit_presets_enabled=True, presets=[{
                        "name": "参考", "preset_type": "image_to_image",
                        "reference_bindings": [{"asset_id": snapshot["assets"][0]["id"]}],
                    }])
                    style = "参考"
                await plugin.workspace_settings_save(json.dumps(workspace["settings"]), workspace["revision"])
            calls = []

            async def generate(**kwargs):
                calls.append(kwargs)
                return [raw]

            monkeypatch.setattr(module("application.routing.capabilities").TaskCapabilityMixin,
                                "get_max_source_images", lambda self, model: 1)
            monkeypatch.setattr(plugin._require_draw_service(), "_run_image_request_attempt", generate)
            result = await DrawingClient(LocalAPI(plugin), poll_interval=0.001).generate(
                "画猫", task_type="edit_image", style=style, request_id=f"unique-reference-{origin}",
                source_images=[raw, raw] if origin == "input" else [raw],
                reference_options=options, wait_seconds=5,
            )
            assert result.status == "completed" and len(calls) == 1
            assert calls[0]["source_image_bytes_list"] == [raw]
        finally:
            await plugin.on_unload()

    asyncio.run(run())


@pytest.mark.parametrize("selection", ["explicit", "default", "tag"])
def test_preset_source_limit_is_checked_before_task_creation(make_plugin, monkeypatch, selection):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:
            snapshot = await asyncio.to_thread(
                plugin._workspace().tasks.references.update, revision=0, operation="save",
                name="参考", tags=[], kind="preset", raw=image_bytes(),
            )
            workspace = await plugin.workspace_bootstrap()
            workspace["settings"]["style"].update(
                image_edit_presets_enabled=True, default_image_edit_preset="参考" if selection == "default" else "",
                presets=[{"name": "参考", "preset_type": "image_to_image", "tags": ["水彩"],
                          "reference_bindings": [{"asset_id": snapshot["assets"][0]["id"]}]}],
            )
            await plugin.workspace_settings_save(json.dumps(workspace["settings"]), workspace["revision"])
            monkeypatch.setattr(module("application.routing.capabilities").TaskCapabilityMixin,
                                "get_max_source_images", lambda self, model: 1)
            result = await plugin.drawpic_submit(
                "水彩猫" if selection == "tag" else "画猫", task_type="edit_image",
                style=" 参考 " if selection == "explicit" else "",
                source_images=[base64.b64encode(image_bytes() + b"different-input").decode("ascii")],
            )
            assert not result["accepted"] and "最多支持 1" in result["error"]["message"]
            assert plugin._task_store.get_task_count() == 0
        finally:
            await plugin.on_unload()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["self", "preset"])
@pytest.mark.parametrize("confirmed", [False, True])
def test_reference_dedup_preserves_multi_image_confirmation(tmp_path, kind, confirmed):
    async def run():
        config_module = module("domain.configuration.models")
        config = config_module.DrawpicConfig()
        store = module("infrastructure.storage.reference_assets").ReferenceAssetStore(tmp_path)
        raw = image_bytes()
        snapshot = store.update(revision=0, operation="save", name="参考", tags=[], kind=kind, raw=raw)
        options = module("domain.references").ReferenceOptions()
        style = ""
        if kind == "self":
            config.general.references.self_reference_enabled = True
            config.general.references.multi_reference_confirmed = confirmed
            options = module("domain.references").ReferenceOptions(self_reference="required")
        else:
            config.style.image_edit_presets_enabled = True
            config.style.presets = [config_module.StylePresetConfig(
                name="参考", preset_type="image_to_image", multi_reference_confirmed=confirmed,
                reference_bindings=[{"asset_id": snapshot["assets"][0]["id"]}],
            )]
            style = "参考"
        preparation = await module("application.references.service").freeze_reference_request(
            ctx=SimpleNamespace(logger=logging.getLogger("reference-test")), config=config, store=store,
            streams=None, prompt="画猫", style=style, negative="", stream_id="", options=options,
            images=[raw, raw + b"second"], urls=["", ""], required_mode="edit_image",
        )
        if confirmed:
            result = await preparation.prepare("dedup-test")
            assert result.images == [raw, raw + b"second"] and result.strict_reference_inputs
        else:
            with pytest.raises(ValueError) as failure:
                await preparation.prepare("dedup-test")
            assert failure.value.code == "MULTI_REFERENCE_CONFIRMATION_REQUIRED"

    asyncio.run(run())


def test_multi_reference_rejection_never_switches_to_fallback_model(make_plugin, monkeypatch):
    from test_drawing_client import DrawingClient, LocalAPI

    async def run():
        plugin = make_plugin()
        config = plugin.get_plugin_config_data()
        config["openai"]["models"] = ["sample-image", "backup-image"]
        config["general"]["fallback_models"] = ["backup-image"]
        plugin.set_plugin_config(config)
        await plugin.on_load()
        try:
            store = plugin._workspace().tasks.references
            await asyncio.to_thread(store.update, revision=0, operation="save", name="正面", tags=[], raw=image_bytes())
            snapshot = await asyncio.to_thread(store.update, revision=1, operation="save", name="侧面", tags=[], raw=image_bytes() + b"side")
            workspace = await plugin.workspace_bootstrap()
            workspace["settings"]["general"]["references"].update(self_reference_enabled=True,
                self_reference_ids=[item["id"] for item in snapshot["assets"]], multi_reference_confirmed=True)
            await plugin.workspace_settings_save(json.dumps(workspace["settings"]), workspace["revision"])
            models = []

            async def reject(**kwargs):
                models.append(kwargs["attempt"].model)
                raise module("domain.errors").ProviderRequestError(400, "unsupported_reference_count", "model rejects multiple references")

            monkeypatch.setattr(plugin._require_draw_service(), "_run_image_request_attempt", reject)
            client = DrawingClient(LocalAPI(plugin), poll_interval=0.001)
            result = await client.generate("麦麦", task_type="edit_image", request_id="multi-reject-001",
                                           reference_options={"self_reference": "required"}, wait_seconds=5)
            assert result.status == "failed" and len(models) == 1
            assert "sample-image" in models[0] and result.error.code == "UPSTREAM_REJECTED"
        finally:
            await plugin.on_unload()

    asyncio.run(run())


@pytest.mark.parametrize("operation,payload", [
    ("self_subject", {"subject": ["self"]}),
    ("needs", {"needs": [{"subject": "甘雨", "role": "invented", "query": "甘雨"}]}),
    ("needs", {"needs": [], "unexpected": True}),
    ("matches", {"matches": "true"}),
])
def test_invalid_recognition_has_stable_error(operation, payload):
    async def run():
        recognition = module("application.references.recognition")

        generate = AsyncMock(return_value={"success": True, "response": json.dumps(payload)})
        recognizer = recognition.ReferenceRecognizer(SimpleNamespace(llm=SimpleNamespace(generate=generate)))
        with pytest.raises(ValueError) as failure:
            if operation == "self_subject":
                await recognizer.self_subject("画麦麦", ["麦麦"])
            elif operation == "needs":
                await recognizer.needs("画甘雨")
            else:
                await recognizer.matches(module("domain.references").ReferenceImage(image_bytes(), "input"),
                    recognition.MaterialNeed(subject="甘雨", mention="甘雨", web_search=True, role="identity", query="甘雨"))
        assert failure.value.code == "REFERENCE_RECOGNITION_FAILED"

    asyncio.run(run())


@pytest.mark.parametrize("payload,reason", [
    (None, "无效的参考素材识别状态"),
    ({"response": '{"subject":"self"}'}, "无效的参考素材识别状态"),
    ({"success": "true", "response": '{"subject":"self"}'}, "无效的参考素材识别状态"),
    ({"success": False, "response": '{"subject":"self"}'}, "宿主未提供错误原因"),
    ({"success": True, "content": '{"subject":"self"}'}, "未返回有效文本"),
    ({"success": True, "response": "   "}, "未返回有效文本"),
    ({"success": True, "response": {"subject": "self"}}, "未返回有效文本"),
    ({"success": True, "response": '说明：{"subject":"self"}'}, "无效 JSON"),
    ({"success": True, "response": "[]"}, "必须为 JSON 对象"),
])
def test_reference_recognizer_rejects_invalid_host_responses(payload, reason):
    recognition = module("application.references.recognition")
    generate = AsyncMock(return_value=payload)
    recognizer = recognition.ReferenceRecognizer(SimpleNamespace(llm=SimpleNamespace(generate=generate)))
    error_type = module("domain.task_errors").TaskRequestError
    with pytest.raises(error_type, match=reason) as failure:
        asyncio.run(recognizer.self_subject("画你的自拍", ["麦麦"]))
    assert failure.value.code == "REFERENCE_RECOGNITION_FAILED"
    generate.assert_awaited_once()


@pytest.mark.parametrize("result,attempts,expected_calls", [
    ("success", 3, 2), ("timeout", 3, 3), ("timeout", 1, 1),
    ("mismatch", 3, 1), ("invalid", 3, 1), ("cancelled", 3, 1),
])
def test_visual_recognition_retries_only_transient_failures(monkeypatch, result, attempts, expected_calls):
    recognition = module("application.references.recognition")
    timeout = TimeoutError()
    generate = AsyncMock(side_effect={
        "success": [timeout, {"success": True, "response": '{"matches":true}'}],
        "timeout": [timeout] * 3,
        "mismatch": [{"success": True, "response": '{"matches":false}'}],
        "invalid": [{"success": True, "response": '{"matches":"true"}'}],
        "cancelled": [asyncio.CancelledError()],
    }[result])
    logger = Mock()
    backoff = AsyncMock()
    monkeypatch.setattr(recognition.asyncio, "sleep", backoff)
    recognizer = recognition.ReferenceRecognizer(
        SimpleNamespace(llm=SimpleNamespace(generate=generate), logger=logger),
        vision_timeout_seconds=33, vision_attempts=attempts, task_id="test-task",
    )
    image = module("domain.references").ReferenceImage(image_bytes(), "web")
    need = recognition.MaterialNeed(subject="甘雨", mention="甘雨", web_search=True, role="identity", query="甘雨")
    if result == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(recognizer.matches(image, need))
    elif result in {"timeout", "invalid"}:
        error_type = module("domain.task_errors").TaskRequestError
        with pytest.raises(error_type) as failure:
            asyncio.run(recognizer.matches(image, need))
        assert failure.value.code == "REFERENCE_RECOGNITION_FAILED"
        if attempts == 3 and result == "timeout":
            assert "已重试 2 次" in str(failure.value)
    else:
        assert asyncio.run(recognizer.matches(image, need)) is (result == "success")
    assert generate.await_count == expected_calls
    assert backoff.await_count == logger.warning.call_count == expected_calls - 1
    assert all(call.kwargs["rpc_timeout_ms"] == 33000 for call in generate.await_args_list)
    assert all(call.args[0] is generate.await_args.args[0] for call in generate.await_args_list)


@pytest.mark.parametrize("markup_in_fetch", [False, True])
def test_sdk_web_pages_produce_real_image_inputs_with_original_urls(monkeypatch, markup_in_fetch):
    from maibot_sdk import PluginContext

    async def run():
        materials = module("infrastructure.references.materials")
        config = module("domain.configuration.models").DrawpicConfig()
        calls, downloads = [], []
        page_url = "https://example.org/character/"
        markup = '<meta property="og:image" content="/images/ganyu.png"><img src="/images/ganyu.png">'

        async def rpc(method, plugin_id, payload, *, timeout_ms):
            assert method == "cap.call" and plugin_id == "material-sdk-test"
            assert timeout_ms == 310000
            calls.append((payload["capability"], payload["args"]))
            if payload["capability"] == "web.search":
                return {"results": [{"title": "甘雨", "url": page_url, "snippet": "character"}]}
            assert payload["capability"] == "web.fetch"
            return {"url": page_url, "content": markup if markup_in_fetch else "角色资料正文，无图片链接"}

        async def document(url, *, image_content, **options):
            assert url == page_url and image_content is False
            assert options["proxy_settings"].enabled is False
            assert options["skip_ip_check"] is False
            return url, markup.encode("utf-8")

        async def download(url, **options):
            downloads.append(url)
            return image_bytes()

        monkeypatch.setattr(materials, "fetch_media", document)
        monkeypatch.setattr(materials, "download_image", download)
        result = await materials.MaterialSource(PluginContext("material-sdk-test", rpc_call=rpc), config).web("甘雨 官方")
        assert calls == [("web.search", {"query": "甘雨 官方", "max_results": 6}),
                         ("web.fetch", {"url": page_url})]
        assert downloads == ["https://example.org/images/ganyu.png"]
        assert len(result) == 1 and result[0].raw == image_bytes()
        assert result[0].source == "web" and result[0].url == downloads[0]

    asyncio.run(run())


@pytest.mark.parametrize("sources,expected", [
    (None, []), ("", []), (" WEB ", ["web"]), (["web", "Web"], ["web"]), ("chat", []),
])
def test_chat_nullable_reference_fields_preserve_opt_out_without_relaxing_public_api(make_plugin, sources, expected):
    plugin = make_plugin(False)
    plugin.config.general.references.allow_web_material_search = True
    references = module("domain.references")
    options = {"self_reference": "auto", "material_sources": sources, "web_reference_subject": None,
               "user_request": None, "reference_ids": None, "self_reference_tags": None}
    data = plugin._drawing_reference_options({}, options, prompt="找一张悉尼歌剧院参考图")
    parsed = references.ChatReferenceOptions.model_validate(data)
    assert parsed.material_sources == expected
    assert not parsed.reference_ids and parsed.self_reference == "off"
    assert parsed.user_request == ("找一张悉尼歌剧院参考图" if expected else "")
    assert options["reference_ids"] is None
    with pytest.raises(ValueError):
        references.ReferenceOptions.model_validate({"material_sources": sources, "user_request": None})


@pytest.mark.parametrize("flags,reason", [
    ({"finish_reason": "length"}, "截断"), ({"completion_tokens": 2048}, "截断"),
    ({"refusal": "declined"}, "拒绝识别"), ({"finishReason": "SAFETY"}, "拒绝识别"),
    ({"stop_reason": "invalid_reason"}, "状态异常"),
])
@pytest.mark.parametrize("operation", ["self", "needs", "matches"])
def test_reference_recognition_never_trusts_an_incomplete_affirmative(operation, flags, reason):
    recognition = module("application.references.recognition")
    payload = {"self": {"subject": "self"}, "needs": {"chat_followup": True, "needs": []},
               "matches": {"matches": True}}[operation]
    generate = AsyncMock(return_value={"success": True, "response": json.dumps(payload), **flags})
    recognizer = recognition.ReferenceRecognizer(SimpleNamespace(llm=SimpleNamespace(generate=generate)))
    candidate = module("domain.references").ReferenceImage(image_bytes(), "web")
    need = recognition.MaterialNeed(subject="悉尼歌剧院", role="object", query="悉尼歌剧院", mention="悉尼歌剧院", web_search=True)
    with pytest.raises(module("domain.task_errors").TaskRequestError, match=reason):
        if operation == "self":
            asyncio.run(recognizer.self_subject("画你自己", []))
        elif operation == "needs":
            asyncio.run(recognizer.needs("请修改上一张"))
        else:
            asyncio.run(recognizer.matches(candidate, need))
    generate.assert_awaited_once()
