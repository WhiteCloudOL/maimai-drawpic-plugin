"""NAI 多角色反向词的归属、实例开关和改写失败边界，不访问真实平台。"""

from copy import deepcopy
from unittest.mock import AsyncMock
import asyncio
import base64
import json

import pytest

from test_routing_review_fixes import add_provider, module, set_settings
from test_workspace import image_bytes, make_plugin as make_plugin


def test_english_rewrite_applies_workspace_model_token_and_timeout_settings(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin(False)
        await plugin.on_load()
        try:
            await add_provider(
                plugin, "novelai", "NAI", models=["nai-diffusion-3"],
                negative_prompt_enabled=False, rewrite_prompt_to_english=True,
            )
            capability = AsyncMock(return_value={"success": True, "response": "a cat"})
            monkeypatch.setattr(plugin.ctx, "call_capability", capability)
            service = plugin._require_draw_service()
            assert await service.rewrite_prompt_to_english_if_needed("猫", "novelai", "NAI/nai-diffusion-3") == "a cat"
            assert capability.await_args.args == ("llm.generate",)
            assert {key: value for key, value in capability.await_args.kwargs.items() if key != "prompt"} == {
                "model": "", "task_name": "replyer", "temperature": 0.0, "max_tokens": 1024, "rpc_timeout_ms": 60000,
            }

            snapshot = await plugin.workspace_bootstrap()
            fields = snapshot["schema"]["sections"]["general"]["fields"]
            timeout = fields["prompt_rewrite_timeout_seconds"]
            assert (timeout["min"], timeout["max"], timeout["default"]) == (5, 600, 60)
            await set_settings(
                plugin, prompt_rewrite_model="model:replyer",
                prompt_rewrite_timeout_seconds=120, prompt_rewrite_max_tokens=4096,
            )
            service = plugin._require_draw_service()
            assert await service.rewrite_prompt_to_english_if_needed("猫", "novelai", "NAI/nai-diffusion-3") == "a cat"
            assert {key: value for key, value in capability.await_args.kwargs.items() if key != "prompt"} == {
                "model": "", "task_name": "replyer", "model_name": "replyer", "temperature": 0.0,
                "max_tokens": 4096, "rpc_timeout_ms": 120000,
            }
            observed_timeouts = []

            def expire_rewrite(seconds):
                observed_timeouts.append(seconds)
                return asyncio.timeout(0)

            async def stall(*args, **kwargs):
                await asyncio.Future()

            capability.side_effect = stall
            monkeypatch.setattr(module("application.llm"), "timeout", expire_rewrite)
            with pytest.raises(RuntimeError, match="英文提示词改写超时，超过 120 秒"):
                await service.rewrite_prompt_to_english_if_needed("猫", "novelai", "NAI/nai-diffusion-3")
            assert observed_timeouts == [120]
        finally:
            await plugin.on_unload()

    asyncio.run(run())


@pytest.mark.parametrize("scenario,code", [
    ("cancel", "CANCELLED"),
    ("late_result", "PROMPT_REWRITE_TIMEOUT"),
    ("invalid_model", "PROMPT_REWRITE_FAILED"),
    ("invalid_text", "PROMPT_REWRITE_FAILED"),
])
def test_rewrite_failure_stops_before_generation(make_plugin, monkeypatch, scenario, code):
    async def run():
        plugin = make_plugin(False)
        await plugin.on_load()
        try:
            await add_provider(
                plugin, "novelai", "NAI", models=["nai-diffusion-3"],
                negative_prompt_enabled=False, rewrite_prompt_to_english=True,
            )
            entered = asyncio.Event()

            async def rewrite(*args, **kwargs):
                entered.set()
                if scenario == "invalid_model":
                    return {"success": False, "error": "unknown model fixture-key"}
                if scenario == "invalid_text":
                    return {"success": True, "response": "仍然不是英文"}
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    return {"success": True, "response": "a cat"}

            if scenario == "late_result":
                monkeypatch.setattr(module("application.llm"), "timeout", lambda seconds: asyncio.timeout(0))
            monkeypatch.setattr(plugin.ctx.llm, "generate", rewrite)
            generate = AsyncMock(return_value=[image_bytes()])
            monkeypatch.setattr(module("infrastructure.providers.novelai").NovelAIImage, "generate_images", generate)
            service = plugin._require_draw_service()
            receipt = await plugin.drawpic_submit("猫")
            await asyncio.wait_for(entered.wait(), 2)
            if scenario == "cancel":
                await plugin.drawpic_cancel(receipt["task_id"])
            await asyncio.gather(*tuple(service.background_tasks), return_exceptions=True)
            result = await plugin.drawpic_task(receipt["task_id"])
            assert result["status"] == ("cancelled" if scenario == "cancel" else "failed")
            assert result["error"]["code"] == code
            assert "fixture-key" not in result["error"]["message"]
            assert not result["generation_completed"]
            generate.assert_not_awaited()
        finally:
            await plugin.on_unload()

    asyncio.run(run())


@pytest.mark.parametrize("model", ["gateway-custom-image", "nai-diffusion-3", "nai-diffusion-5-full"])
@pytest.mark.parametrize("task_type", ["draw", "edit_image"])
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("extra_preset", [None, 0, 1])
def test_novelai_legacy_uc_preset_obeys_instance_switch(
    make_plugin, monkeypatch, model, task_type, enabled, extra_preset,
):
    async def run():
        plugin = make_plugin(False)
        await plugin.on_load()
        try:
            saved = await add_provider(
                plugin, "novelai", "NAI", models=[model], negative_prompt_enabled=enabled,
                negative_prompt="", uc_preset=2,
                extra_parameters=["custom_flag=false"] + (
                    [f"ucPreset={extra_preset}"] if extra_preset is not None else []
                ),
            )
            assert saved["saved"], saved
            payloads = []

            async def generate(provider, prompt, selected_model, *args):
                payloads.append(provider._build_payload(
                    prompt=prompt, model=selected_model,
                    action="img2img" if task_type == "edit_image" else "generate", n=1,
                ))
                return [image_bytes()]

            provider_class = module("infrastructure.providers.novelai").NovelAIImage
            monkeypatch.setattr(provider_class, "generate_images", generate)
            monkeypatch.setattr(provider_class, "edit_images", generate)
            service = plugin._require_draw_service()
            receipt = await plugin.drawpic_submit(
                "a cat", task_type=task_type,
                source_images=[base64.b64encode(image_bytes("navy")).decode("ascii")] if task_type == "edit_image" else None,
            )
            await asyncio.gather(*tuple(service.background_tasks))
            result = await plugin.drawpic_task(receipt["task_id"])
            assert result["status"] == "completed", result["message"]
            assert len(payloads) == 1
            parameters = payloads[0]["parameters"]
            assert parameters["custom_flag"] is False
            if enabled and model == "gateway-custom-image":
                assert parameters["ucPreset"] == (2 if extra_preset is None else extra_preset)
            else:
                assert "ucPreset" not in parameters
        finally:
            await plugin.on_unload()

    asyncio.run(run())


@pytest.mark.parametrize("model", ["nai-diffusion-4-full", "nai-diffusion-4-5-full", "nai-diffusion-5-full"])
@pytest.mark.parametrize("task_type", ["draw", "edit_image"])
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("rewrite_enabled", [False, True])
def test_novelai_character_negatives_keep_binding_in_actual_payload(
    make_plugin, monkeypatch, model, task_type, enabled, rewrite_enabled,
):
    async def run():
        plugin = make_plugin(False)
        await plugin.on_load()
        try:
            negative = {
                "caption": {
                    "base_caption": "全图，水印",
                    "char_captions": [
                        {"char_caption": "眼镜，水印，眼镜", "centers": [{"x": 0.2, "y": 0.4}]},
                        {"char_caption": "", "centers": [{"x": 0.4, "y": 0.4}]},
                        {"centers": [{"x": 0.5, "y": 0.4}]},
                        {"char_caption": "帽衫，水印，帽衫", "centers": [{"x": 0.8, "y": 0.4}]},
                        {"char_caption": "眼镜，水印", "centers": [{"x": 0.9, "y": 0.4}]},
                    ],
                },
                "use_coords": True,
                "use_order": False,
                "legacy_uc": False,
            }
            positive = {
                "caption": {
                    "base_caption": "a scene with five characters",
                    "char_captions": [
                        {"char_caption": f"character {index}", "centers": deepcopy(character["centers"])}
                        for index, character in enumerate(negative["caption"]["char_captions"], start=1)
                    ],
                },
                "use_coords": True,
                "use_order": False,
            }
            await add_provider(
                plugin, "novelai", "NAI", models=[model], negative_prompt_enabled=enabled,
                negative_prompt="默认，水印", rewrite_prompt_to_english=rewrite_enabled,
                extra_parameters=[
                    f"v4_negative_prompt={json.dumps(negative, ensure_ascii=False)}",
                    f"v4_prompt={json.dumps(positive)}", "custom_flag=false",
                ],
            )
            await plugin.workspace_settings_save(json.dumps({"style": {"image_edit_presets_enabled": True, "presets": [{
                "name": "fixture", "positive_prompt_template": "{prompt}",
                "negative_prompt_template": "风格，{negative_prompt}",
                "apply_to_image_edit": True,
            }]}}), plugin._platform_store.revision)
            original_disk = plugin._platform_store.path.read_bytes()
            original_records = deepcopy(plugin._platform_store.providers)
            prompts, payloads = [], []
            translations = {
                "猫": "a cat", "风格": "style", "请求": "request", "水印": "watermark",
                "默认": "default", "全图": "global", "眼镜": "glasses", "帽衫": "hoodie",
            }

            async def rewrite(rendered, **kwargs):
                text = rendered.rsplit("用户提示词：\n", 1)[1]
                prompts.append(text)
                caption, separator, references = text.partition("\nReference image uses")
                return {"success": True, "response": ", ".join(
                    translations[part.strip()] for part in caption.split(",")
                ) + separator + references}

            async def generate(provider, prompt, selected_model, *args):
                payloads.append(provider._build_payload(
                    prompt=prompt, model=selected_model, action="img2img" if task_type == "edit_image" else "generate", n=1,
                ))
                return [image_bytes()]

            monkeypatch.setattr(plugin.ctx.llm, "generate", rewrite)
            provider_class = module("infrastructure.providers.novelai").NovelAIImage
            monkeypatch.setattr(provider_class, "generate_images", generate)
            monkeypatch.setattr(provider_class, "edit_images", generate)
            service = plugin._require_draw_service()
            receipt = await plugin.drawpic_submit(
                "猫", negative_prompt="请求，水印", style="fixture", task_type=task_type,
                source_images=[base64.b64encode(image_bytes("navy")).decode("ascii")] if task_type == "edit_image" else None,
            )
            await asyncio.gather(*tuple(service.background_tasks))
            result = await plugin.drawpic_task(receipt["task_id"])
            assert result["status"] == "completed", result["message"]
            parameters = payloads[0]["parameters"]
            assert parameters["v4_prompt"] == positive
            assert parameters["custom_flag"] is False
            base = "风格, 请求, 水印, 默认, 全图" if enabled else "风格"
            if rewrite_enabled:
                base = ", ".join(translations[part.strip()] for part in base.split(","))
            assert parameters["negative_prompt"] == base
            if enabled:
                expected = deepcopy(negative)
                expected["caption"]["base_caption"] = base
                characters = expected["caption"]["char_captions"]
                characters[0]["char_caption"] = "glasses, watermark" if rewrite_enabled else "眼镜, 水印"
                characters[3]["char_caption"] = "hoodie, watermark" if rewrite_enabled else "帽衫, 水印"
                characters[4]["char_caption"] = "glasses, watermark" if rewrite_enabled else "眼镜, 水印"
                assert parameters["v4_negative_prompt"] == expected
            else:
                assert parameters["v4_negative_prompt"] == {"caption": {"base_caption": base, "char_captions": []}}
            expected_calls = 5 if enabled else 2
            assert len(prompts) == (expected_calls if rewrite_enabled else 0)
            if enabled and rewrite_enabled:
                assert prompts[-3:] == ["眼镜, 水印", "帽衫, 水印", "眼镜, 水印"]
            assert plugin._platform_store.providers == original_records
            assert plugin._platform_store.path.read_bytes() == original_disk
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_novelai_character_rewrite_failure_reports_index_and_stops_generation(make_plugin, monkeypatch, caplog):
    async def run():
        plugin = make_plugin(False)
        await plugin.on_load()
        try:
            negative = {"caption": {"char_captions": [
                {"char_caption": "眼镜", "centers": [{"x": 0.2, "y": 0.5}]},
                {"char_caption": "帽衫", "centers": [{"x": 0.8, "y": 0.5}]},
            ]}}
            await add_provider(
                plugin, "novelai", "NAI", models=["nai-diffusion-5-full"],
                negative_prompt_enabled=True, negative_prompt="", rewrite_prompt_to_english=True,
                extra_parameters=[f"v4_negative_prompt={json.dumps(negative, ensure_ascii=False)}"],
            )
            original_disk = plugin._platform_store.path.read_bytes()

            async def rewrite(rendered, **kwargs):
                text = rendered.rsplit("用户提示词：\n", 1)[1]
                if text == "帽衫":
                    raise ValueError("fixture-key role rewrite failed")
                return {"success": True, "response": "glasses" if text == "眼镜" else "a scene"}

            async def unexpected_generate(*args, **kwargs):
                pytest.fail("A role rewrite failure must stop before generation")

            monkeypatch.setattr(plugin.ctx.llm, "generate", rewrite)
            monkeypatch.setattr(module("infrastructure.providers.novelai").NovelAIImage, "generate_images", unexpected_generate)
            service = plugin._require_draw_service()
            receipt = await plugin.drawpic_submit("a scene")
            await asyncio.gather(*tuple(service.background_tasks))
            result = await plugin.drawpic_task(receipt["task_id"])
            assert result["status"] == "failed"
            assert "第 2 个角色反向提示词英文改写失败" in result["message"]
            assert result["error"]["code"] == "PROMPT_REWRITE_FAILED"
            assert "fixture-key" not in result["message"]
            assert "role_index=2" in caplog.text
            assert "fixture-key" not in caplog.text
            assert plugin._platform_store.path.read_bytes() == original_disk
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_novelai_base_only_extension_keeps_empty_character_array(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin(False)
        await plugin.on_load()
        try:
            await add_provider(
                plugin, "novelai", "NAI", models=["nai-diffusion-5-full"], negative_prompt="",
                extra_parameters=['v4_negative_prompt={"caption":{"base_caption":"blurry"},"use_order":true}'],
            )
            requests = []

            async def generate(provider, prompt, selected_model, n=1):
                requests.append(provider._build_payload(prompt=prompt, model=selected_model, action="generate", n=n))
                return [image_bytes()]

            monkeypatch.setattr(module("infrastructure.providers.novelai").NovelAIImage, "generate_images", generate)
            service = plugin._require_draw_service()
            receipt = await plugin.drawpic_submit("a scene")
            await asyncio.gather(*tuple(service.background_tasks))
            result = await plugin.drawpic_task(receipt["task_id"])
            assert result["status"] == "completed", result["message"]
            assert requests[0]["parameters"]["v4_negative_prompt"] == {
                "caption": {"base_caption": "blurry", "char_captions": []}, "use_order": True,
            }
        finally:
            await plugin.on_unload()

    asyncio.run(run())


@pytest.mark.parametrize("primary_enabled", [False, True])
def test_novelai_fallback_reads_character_negatives_from_its_own_instance(make_plugin, monkeypatch, primary_enabled):
    async def run():
        plugin = make_plugin(False)
        await plugin.on_load()
        try:
            for name, enabled, text in (("Primary", primary_enabled, "first"), ("Backup", not primary_enabled, "second")):
                negative = {"caption": {"char_captions": [{"char_caption": text, "centers": [{"x": 0.3, "y": 0.5}]}]}}
                await add_provider(
                    plugin, "novelai", name, models=["nai-diffusion-5-full"], negative_prompt_enabled=enabled,
                    negative_prompt="", extra_parameters=[f"v4_negative_prompt={json.dumps(negative)}"],
                )
            await set_settings(plugin, request_retry_count=0, fallback_models=["Backup/nai-diffusion-5-full"])
            requests = []

            async def generate(provider, prompt, selected_model, n=1):
                payload = provider._build_payload(prompt=prompt, model=selected_model, action="generate", n=n)
                requests.append(payload["parameters"]["v4_negative_prompt"]["caption"]["char_captions"])
                if len(requests) == 1:
                    raise module("domain.errors").ProviderConnectionError("connection not established")
                return [image_bytes()]

            monkeypatch.setattr(module("infrastructure.providers.novelai").NovelAIImage, "generate_images", generate)
            service = plugin._require_draw_service()
            receipt = await plugin.drawpic_submit("a scene")
            await asyncio.gather(*tuple(service.background_tasks))
            result = await plugin.drawpic_task(receipt["task_id"])
            assert result["status"] == "completed", result["message"]
            expected_first = [{"char_caption": "first", "centers": [{"x": 0.3, "y": 0.5}]}]
            expected_second = [{"char_caption": "second", "centers": [{"x": 0.3, "y": 0.5}]}]
            assert requests == [expected_first if primary_enabled else [], [] if primary_enabled else expected_second]
        finally:
            await plugin.on_unload()

    asyncio.run(run())


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("characters", [None, {}, ["wrong"], [{"char_caption": 123}]])
def test_novelai_invalid_character_shapes_are_ignored_only_when_disabled(make_plugin, monkeypatch, enabled, characters):
    async def run():
        plugin = make_plugin(False)
        await plugin.on_load()
        try:
            negative = {"caption": {"char_captions": characters}}
            await add_provider(
                plugin, "novelai", "NAI", models=["nai-diffusion-5-full"], negative_prompt_enabled=enabled,
                negative_prompt="", extra_parameters=[f"v4_negative_prompt={json.dumps(negative)}"],
            )
            requests = []

            async def generate(provider, prompt, selected_model, n=1):
                requests.append(provider._build_payload(prompt=prompt, model=selected_model, action="generate", n=n))
                return [image_bytes()]

            monkeypatch.setattr(module("infrastructure.providers.novelai").NovelAIImage, "generate_images", generate)
            service = plugin._require_draw_service()
            receipt = await plugin.drawpic_submit("a scene")
            await asyncio.gather(*tuple(service.background_tasks))
            result = await plugin.drawpic_task(receipt["task_id"])
            assert result["status"] == ("failed" if enabled else "completed")
            assert len(requests) == (0 if enabled else 1)
            if enabled:
                assert "扩展参数 v4_negative_prompt" in result["message"]
        finally:
            await plugin.on_unload()

    asyncio.run(run())


@pytest.mark.parametrize("field", ["v4_negative_prompt", "v4_prompt"])
def test_character_limit_is_checked_before_rewrite_and_generation(make_plugin, monkeypatch, field):
    async def run():
        plugin = make_plugin(False)
        await plugin.on_load()
        try:
            terms = {"caption": {"char_captions": [{"char_caption": "水印"}] * 7}}
            await add_provider(
                plugin, "novelai", "NAI", models=["nai-diffusion-4-5-full"], rewrite_prompt_to_english=True,
                negative_prompt_enabled=True, extra_parameters=[f"{field}={json.dumps(terms)}"],
            )
            generate, rewrite = AsyncMock(), AsyncMock()
            monkeypatch.setattr(plugin.ctx.llm, "generate", rewrite)
            monkeypatch.setattr(module("infrastructure.providers.novelai").NovelAIImage, "generate_images", generate)
            receipt = await plugin.drawpic_submit("山水")
            await asyncio.gather(*tuple(plugin._require_draw_service().background_tasks))
            result = await plugin.drawpic_task(receipt["task_id"])
            assert result["status"] == "failed" and "6 个角色上限" in result["message"]
            generate.assert_not_awaited()
            rewrite.assert_not_awaited()
        finally:
            await plugin.on_unload()

    asyncio.run(run())
