"""阿里云百炼图像模型能力与协议测试。"""
from __future__ import annotations

from aiohttp import web
from importlib import import_module
from io import BytesIO
from pathlib import Path
from PIL import Image
from typing import Any

import asyncio
import base64
import pytest
import sys
import types


_PLUGIN_DIR = Path(__file__).resolve().parent.parent
_PKG_NAME = "maimai_drawpic_pkg"


def _source_png(size: tuple[int, int] = (320, 320), mode: str = "RGB") -> bytes:
    buf = BytesIO()
    Image.new(mode, size).save(buf, format="PNG")
    return buf.getvalue()


def _bootstrap_plugin_package() -> None:
    """建立不依赖插件运行时的包导入环境。"""

    if _PKG_NAME not in sys.modules:
        package = types.ModuleType(_PKG_NAME)
        package.__path__ = [str(_PLUGIN_DIR)]
        sys.modules[_PKG_NAME] = package



def _aliyun_models() -> Any:
    _bootstrap_plugin_package()
    return import_module(f"{_PKG_NAME}.src.maimai_drawpic.domain.models.aliyun_profiles")


def _request_options(**overrides: Any) -> Any:
    models = _aliyun_models()
    values: dict[str, Any] = {
        "default_size": "1024*1024",
        "model_size_overrides": {},
        "negative_prompt": "模糊",
        "prompt_extend": True,
        "qwen_prompt_extend_mode": "direct",
        "qwen_enable_thinking": True,
        "zimage_prompt_extend": False,
        "seed": 42,
        "watermark": False,
        "max_images": 6,
        "kling_aspect_ratio": "1:1",
        "kling_resolution": "1k",
        "kling_result_type": "single",
        "kling_series_amount": 4,
        "qwen_extra_parameters": {},
        "zimage_extra_parameters": {},
        "kling_extra_parameters": {},
        "vidu_extra_parameters": {},
        "legacy_extra_parameters": {},
    }
    values.update(overrides)
    return models.AliyunRequestOptions(**values)


def _aliyun_provider_class() -> Any:
    _bootstrap_plugin_package()
    return import_module(f"{_PKG_NAME}.src.maimai_drawpic.infrastructure.providers.aliyun").AliyunImage


def _config_module() -> Any:
    _bootstrap_plugin_package()
    return import_module(f"{_PKG_NAME}.src.maimai_drawpic.domain.configuration.models")


def _provider_router_class() -> Any:
    _bootstrap_plugin_package()
    return import_module(f"{_PKG_NAME}.src.maimai_drawpic.application.routing").ProviderRouter


def _provider(**overrides: Any) -> Any:
    values: dict[str, Any] = {
        "api_key": "test-key",
        "base_url": "https://workspace.example/api/v1",
        "async_poll_interval_seconds": 0,
        "default_size": "1024*1024",
        "seed": 42,
        "max_images": 6,
    }
    values.update(overrides)
    return _aliyun_provider_class()(**values)


def test_builtin_models_have_expected_families_and_capabilities() -> None:
    """模型注册错误会把任务发往不兼容接口或允许不支持的能力。"""

    models = _aliyun_models()
    qwen = models.resolve_aliyun_model_profile("qwen-image-3.0-pro")
    zimage = models.resolve_aliyun_model_profile("z-image-turbo")
    kling = models.resolve_aliyun_model_profile("kling/kling-v3-image-generation")
    vidu = models.resolve_aliyun_model_profile("vidu/viduq3-fast_reference2image")

    assert (qwen.family, qwen.supports_draw, qwen.supports_edit, qwen.is_async) == (
        "qwen",
        True,
        True,
        False,
    )
    assert (zimage.family, zimage.supports_draw, zimage.supports_edit) == (
        "zimage",
        True,
        False,
    )
    assert (kling.family, kling.max_input_images, kling.is_async) == ("kling", 1, True)
    assert (vidu.family, vidu.max_input_images, vidu.max_output_images, vidu.is_async) == (
        "vidu",
        14,
        1,
        True,
    )


def test_qwen_generation_and_edit_only_models_are_distinguished() -> None:
    """千问纯生成与纯编辑型号不能被误判为双能力模型。"""

    models = _aliyun_models()
    generation = models.resolve_aliyun_model_profile("qwen-image-max")
    editing = models.resolve_aliyun_model_profile("qwen-image-edit-plus")

    assert (generation.supports_draw, generation.supports_edit) == (True, False)
    assert (editing.supports_draw, editing.supports_edit) == (False, True)


def test_kling_long_image_does_not_use_the_regular_image_contract() -> None:
    models = _aliyun_models()
    model = "kling/kling-v4-long-image-generation"
    profile = models.resolve_aliyun_model_profile(model)
    assert not profile.supports_draw and not profile.supports_edit
    for task_type, count in (("draw", 0), ("edit_image", 1)):
        with pytest.raises(ValueError, match="不支持"):
            models.validate_aliyun_task(model, task_type, count, "auto")
        with pytest.raises(ValueError, match="长图"):
            models.build_aliyun_parameters(model, task_type, 1, _request_options())


@pytest.mark.parametrize("host", [
    "dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com", "dashscope-us.aliyuncs.com",
    "cn-hongkong.dashscope.aliyuncs.com", "workspace.cn-beijing.maas.aliyuncs.com",
])
def test_aliyun_retired_model_ids_only_match_public_endpoints(host: str) -> None:
    availability = _aliyun_models().aliyun_model_availability_error
    url = f"https://{host}/api/v1"
    for model in ("qwen-image", "qwen-image-edit-max", "qwen-image-plus-2026-01-09"):
        assert "下线" in availability(model, url)
        assert not availability(model, f"https://{host}.example.invalid/api/v1")
    for model in ("qwen-image-2.0-pro-2026-03-03", "qwen-image-2.0-pro", "qwen-image-3.0-pro"):
        assert not availability(model, url)


def test_auto_input_mode_uses_url_only_for_url_models() -> None:
    """自动输入模式必须保持千问 Base64，并为可灵/Vidu 选择 URL。"""

    models = _aliyun_models()
    qwen = models.resolve_aliyun_model_profile("qwen-image-3.0")
    kling = models.resolve_aliyun_model_profile("kling/kling-v3-image-generation")
    vidu = models.resolve_aliyun_model_profile("vidu/vidu-image_reference2image")

    assert models.resolve_aliyun_image_input_mode(qwen, "auto") == "base64"
    assert models.resolve_aliyun_image_input_mode(kling, "auto") == "url"
    assert models.resolve_aliyun_image_input_mode(vidu, "auto") == "url"


def test_forced_unsupported_input_mode_is_rejected() -> None:
    """强制可灵使用 Base64 不能静默回退到未受支持的格式。"""

    models = _aliyun_models()
    kling = models.resolve_aliyun_model_profile("kling/kling-v3-image-generation")

    try:
        models.resolve_aliyun_image_input_mode(kling, "base64")
    except ValueError as exc:
        assert "kling/kling-v3-image-generation" in str(exc)
        assert "Base64" in str(exc)
    else:
        raise AssertionError("可灵 Base64 输入应被拒绝")


def test_family_parameters_do_not_leak_between_models() -> None:
    """族参数串用会让百炼以 InvalidParameter 拒绝请求。"""

    models = _aliyun_models()
    options = _request_options()

    qwen_parameters = models.build_aliyun_parameters(
        "qwen-image-3.0",
        "draw",
        2,
        options,
    )
    kling_parameters = models.build_aliyun_parameters(
        "kling/kling-v3-image-generation",
        "draw",
        2,
        options,
    )
    zimage_parameters = models.build_aliyun_parameters(
        "z-image-turbo",
        "draw",
        5,
        options,
    )
    vidu_parameters = models.build_aliyun_parameters(
        "vidu/viduq3-fast_reference2image",
        "draw",
        5,
        options,
    )

    assert qwen_parameters == {
        "n": 2,
        "watermark": False,
        "negative_prompt": "模糊",
        "prompt_extend": True,
        "prompt_extend_mode": "direct",
        "enable_thinking": True,
        "size": "1024*1024",
        "seed": 42,
    }
    assert kling_parameters == {
        "n": 2,
        "aspect_ratio": "1:1",
        "resolution": "1k",
        "watermark": False,
    }
    assert zimage_parameters == {
        "size": "1024*1024",
        "prompt_extend": False,
        "seed": 42,
    }
    assert vidu_parameters == {
        "size": "1024*1024",
        "n": 1,
        "seed": 42,
        "watermark": False,
    }


def test_kling_omni_series_parameters_replace_single_count() -> None:
    """Omni 组图模式错误携带 n 会导致参数组合不合法。"""

    models = _aliyun_models()
    parameters = models.build_aliyun_parameters(
        "kling/kling-v3-omni-image-generation",
        "draw",
        1,
        _request_options(kling_result_type="series", kling_series_amount=6, kling_resolution="4k"),
    )

    assert parameters == {
        "result_type": "series",
        "series_amount": 6,
        "aspect_ratio": "1:1",
        "resolution": "4k",
        "watermark": False,
    }


def test_qwen_agent_prompt_extension_is_rejected_for_editing() -> None:
    """千问 3.0 图生图不支持 agent 改写模式，必须请求前拒绝。"""

    models = _aliyun_models()

    try:
        models.build_aliyun_parameters(
            "qwen-image-3.0",
            "edit_image",
            1,
            _request_options(qwen_prompt_extend_mode="agent"),
        )
    except ValueError as exc:
        assert "agent" in str(exc)
        assert "图生图" in str(exc)
    else:
        raise AssertionError("千问 3.0 图生图 agent 模式应被拒绝")


def test_legacy_qwen_edit_omits_unsupported_prompt_extension() -> None:
    """早期 qwen-image-edit 不应收到其不支持的改写与尺寸参数。"""

    parameters = _aliyun_models().build_aliyun_parameters(
        "qwen-image-edit",
        "edit_image",
        1,
        _request_options(),
    )

    assert "prompt_extend" not in parameters
    assert "prompt_extend_mode" not in parameters
    assert "size" not in parameters


def test_task_validation_checks_capability_and_image_count() -> None:
    """能力或源图数量错误必须在付费 API 请求前被发现。"""

    models = _aliyun_models()

    try:
        models.validate_aliyun_task("z-image-turbo", "edit_image", 1, "auto")
    except ValueError as exc:
        assert "不支持图生图" in str(exc)
    else:
        raise AssertionError("Z-Image 图生图应被拒绝")

    try:
        models.validate_aliyun_task(
            "kling/kling-v3-image-generation",
            "edit_image",
            2,
            "auto",
        )
    except ValueError as exc:
        assert "最多接收 1 张" in str(exc)
    else:
        raise AssertionError("普通可灵 V3 多参考图应被拒绝")


def test_configured_base_url_builds_all_endpoints() -> None:
    """工作空间 Base URL 必须统一派生同步、异步和任务查询地址。"""

    provider = _provider(base_url="https://workspace.example/api/v1/")

    assert provider._build_url("services/aigc/multimodal-generation/generation") == (
        "https://workspace.example/api/v1/services/aigc/"
        "multimodal-generation/generation"
    )
    assert provider._build_url("tasks/task-1") == (
        "https://workspace.example/api/v1/tasks/task-1"
    )


def test_qwen_edit_uses_base64_in_sync_payload() -> None:
    """千问图生图默认应走同步接口并维持 Base64 输入。"""

    provider_class = _aliyun_provider_class()

    class _RecordingProvider(provider_class):
        def __init__(self) -> None:
            super().__init__(
                api_key="test-key",
                base_url="https://workspace.example/api/v1",
                async_poll_interval_seconds=0,
            )
            self.calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []

        async def _post_json(
            self,
            url: str,
            payload: dict[str, Any],
            extra_headers: dict[str, str] | None = None,
        ) -> dict[str, Any]:
            self.calls.append((url, payload, extra_headers or {}))
            return {
                "output": {
                    "choices": [
                        {
                            "message": {
                                "content": [
                                    {"image": "https://result.example/image.png"}
                                ]
                            }
                        }
                    ]
                }
            }

        async def _download_image(self, url: str) -> bytes:
            assert url == "https://result.example/image.png"
            return b"result"

    provider = _RecordingProvider()
    png_bytes = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+"
        "A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    result = asyncio.run(
        provider.edit_images_with_urls(
            "保持主体",
            "qwen-image-3.0",
            [png_bytes],
            ["https://cdn.example/source.png"],
        )
    )

    assert result == [b"result"]
    url, payload, headers = provider.calls[0]
    assert url.endswith("services/aigc/multimodal-generation/generation")
    assert headers == {}
    image_value = payload["input"]["messages"][0]["content"][0]["image"]
    assert image_value.startswith("data:image/png;base64,")
    assert base64.b64decode(image_value.split(",", maxsplit=1)[1]) == png_bytes


def test_kling_edit_uses_adapter_url_in_async_payload() -> None:
    """可灵图生图必须使用适配器 URL，并经异步任务返回图片。"""

    provider_class = _aliyun_provider_class()

    class _RecordingProvider(provider_class):
        def __init__(self) -> None:
            super().__init__(
                api_key="test-key",
                base_url="https://workspace.example/api/v1",
                async_poll_interval_seconds=0,
            )
            self.submitted_payload: dict[str, Any] = {}
            self.submitted_headers: dict[str, str] = {}
            self.poll_count = 0

        async def _post_json(
            self,
            url: str,
            payload: dict[str, Any],
            extra_headers: dict[str, str] | None = None,
        ) -> dict[str, Any]:
            assert url.endswith("services/aigc/image-generation/generation")
            self.submitted_payload = payload
            self.submitted_headers = extra_headers or {}
            return {
                "output": {"task_id": "task-1", "task_status": "PENDING"},
                "request_id": "submit-request",
            }

        async def _get_json(self, url: str) -> dict[str, Any]:
            assert url.endswith("tasks/task-1")
            self.poll_count += 1
            if self.poll_count == 1:
                return {
                    "output": {"task_id": "task-1", "task_status": "RUNNING"},
                    "request_id": "poll-1",
                }
            return {
                "output": {
                    "task_id": "task-1",
                    "task_status": "SUCCEEDED",
                    "choices": [
                        {
                            "message": {
                                "content": [
                                    {
                                        "image": (
                                            "https://result.example/image.png?"
                                            "signature=private"
                                        )
                                    }
                                ]
                            }
                        }
                    ],
                },
                "request_id": "poll-2",
            }

        async def _download_image(self, url: str) -> bytes:
            assert "signature=private" in url
            return b"result"

    provider = _RecordingProvider()
    result = asyncio.run(
        provider.edit_images_with_urls(
            "保持主体",
            "kling/kling-v3-image-generation",
            [_source_png()],
            ["https://cdn.example/source.png"],
        )
    )

    assert result == [b"result"]
    assert provider.submitted_headers == {"X-DashScope-Async": "enable"}
    assert provider.submitted_payload["input"]["messages"][0]["content"] == [
        {"text": "保持主体"},
        {"image": "https://cdn.example/source.png"},
    ]


def test_url_only_model_without_source_url_fails_before_request() -> None:
    """URL 必填模型缺少适配器 URL 时必须在网络请求前失败。"""

    provider = _provider()

    try:
        asyncio.run(
            provider.edit_images_with_urls(
                "保持主体",
                "vidu/viduq3-fast_reference2image",
                [b"source"],
                [""],
            )
        )
    except ValueError as exc:
        assert "URL" in str(exc)
        assert "vidu/viduq3-fast_reference2image" in str(exc)
    else:
        raise AssertionError("Vidu 缺少适配器 URL 应被拒绝")


def test_async_terminal_states_include_traceable_error() -> None:
    """异步失败终态必须带模型、错误码、消息与 request_id。"""

    provider_class = _aliyun_provider_class()

    for status in ("FAILED", "CANCELED", "UNKNOWN"):
        class _FailedProvider(provider_class):
            async def _get_json(
                self,
                url: str,
                terminal_status: str = status,
            ) -> dict[str, Any]:
                del url
                return {
                    "output": {
                        "task_status": terminal_status,
                        "task_id": "task-1",
                    },
                    "code": "InvalidParameter",
                    "message": "bad request",
                    "request_id": "request-1",
                }

        provider = _FailedProvider(
            api_key="test-key",
            base_url="https://workspace.example/api/v1",
            async_poll_interval_seconds=0,
        )
        try:
            asyncio.run(provider._poll_async_task("task-1", "test-model"))
        except RuntimeError as exc:
            error = str(exc)
            assert status in error
            assert "test-model" in error
            assert "InvalidParameter" in error
            assert "bad request" in error
            assert "request-1" in error
        else:
            raise AssertionError(f"异步终态 {status} 应抛出错误")


def test_log_url_removes_query_and_business_error_keeps_request_id() -> None:
    """日志 URL 不能泄漏签名参数，业务错误仍需保留追踪信息。"""

    provider = _provider()
    assert provider._sanitize_url(
        "https://result.example/image.png?signature=private&token=secret"
    ) == "https://result.example/image.png"

    try:
        provider._raise_for_business_error(
            {
                "code": "InvalidApiKey",
                "message": "invalid credential",
                "request_id": "request-2",
            },
            model="qwen-image-3.0",
            operation="同步生成",
        )
    except RuntimeError as exc:
        error = str(exc)
        assert "qwen-image-3.0" in error
        assert "InvalidApiKey" in error
        assert "invalid credential" in error
        assert "request-2" in error
        assert "test-key" not in error
    else:
        raise AssertionError("业务错误响应应抛出异常")


def test_aliyun_config_defaults_and_labels() -> None:
    """默认模型继承平台分辨率，配置标签明确区分必填和可选字段。"""

    config_module = _config_module()
    config = config_module.AliyunModelConfig()
    schema = config_module.AliyunModelConfig.model_json_schema()["properties"]

    assert config.base_url == "https://dashscope.aliyuncs.com/api/v1"
    assert config.kling_resolution == "auto"
    assert config.models == ["qwen-image-3.0-pro", "qwen-image-3.0"]
    assert config.default_size == "2048*2048"
    assert config.model_size_overrides == []
    assert "必填" in schema["base_url"]["label"]
    assert "必填" in schema["api_key"]["label"]
    assert "可选" in schema["qwen_extra_parameters"]["label"]
    assert "可选" in schema["kling_series_amount"]["label"]


@pytest.mark.parametrize(
    "model,maximum,negative",
    [
        ("qwen-image-2.0-pro", 3, True),
        ("qwen-image-2.1-turbo", 10, False),
        ("qwen-image-3.0-pro", 3, True),
    ],
)
def test_qwen_generation_capabilities_after_parameter_merge(model, maximum, negative) -> None:
    models = _aliyun_models()
    assert models.validate_aliyun_task(model, "edit_image", maximum, "auto") == "base64"
    with pytest.raises(ValueError, match="最多接收"):
        models.validate_aliyun_task(model, "edit_image", maximum + 1, "auto")
    parameters = models.build_aliyun_parameters(
        model, "edit_image", 1,
        _request_options(qwen_extra_parameters={"size": "1536x1024", "negative_prompt": "test", "n": 99}),
    )
    assert parameters["size"] == "1536*1024"
    assert ("negative_prompt" in parameters) is negative
    assert parameters["n"] == 6
    if not model.startswith("qwen-image-2.0"):
        assert parameters["prompt_extend_mode"] == "direct" and parameters["enable_thinking"]
        with pytest.raises(ValueError, match="agent"):
            models.build_aliyun_parameters(
                model, "edit_image", 1, _request_options(qwen_extra_parameters={"prompt_extend_mode": "agent"})
            )
    disabled = _request_options(prompt_extend=False, qwen_extra_parameters={"enable_thinking": True, "prompt_extend_mode": "agent"})
    parameters = models.build_aliyun_parameters(model, "edit_image", 1, disabled)
    assert not {"enable_thinking", "prompt_extend_mode"} & parameters.keys()


@pytest.mark.parametrize("model,overrides", [
    ("z-image-turbo", {"default_size": "128*128"}),
    ("qwen-image-3.0", {"default_size": "8192*128"}),
    ("qwen-image-3.0", {"qwen_extra_parameters": {"seed": 2**31}}),
    ("qwen-image-2.0-pro", {"qwen_extra_parameters": {"response_format": "b64_json"}}),
    ("kling/kling-v3-image-generation", {"kling_resolution": "4k"}),
    ("kling/kling-v4-image-generation", {"kling_resolution": "1k"}),
    ("vidu/vidu-i2.5-solis_reference2image", {"default_size": "2048*2047"}),
    ("vidu/viduq2-fast_reference2image", {"default_size": "2048*2048"}),
    ("vidu/viduq3.1-fast_reference2image", {"default_size": "auto"}),
])
def test_invalid_dashscope_settings_fail_before_submission(model, overrides) -> None:
    with pytest.raises(ValueError):
        _aliyun_models().build_aliyun_parameters(model, "draw", 1, _request_options(**overrides))


def test_async_models_accept_only_their_supported_parameters() -> None:
    models = _aliyun_models()
    kling = "kling/kling-v4-image-generation"
    assert models.resolve_aliyun_model_profile(kling).max_input_images == 10
    assert models.validate_aliyun_task(kling, "draw", 0, "base64") == "auto"
    options = _request_options(kling_resolution="auto", kling_result_type="series", kling_series_amount=10)
    params = models.build_aliyun_parameters(kling, "draw", 1, options)
    assert params["series_amount"] == 10 and params["resolution"] == "2k" and "n" not in params
    vidu = "vidu/vidu-i2.5-fos_reference2image"
    assert models.resolve_aliyun_model_profile(vidu).max_input_images == 16
    assert models.build_aliyun_parameters(vidu, "draw", 9, _request_options(max_images=10))["n"] == 9
    q3 = "vidu/viduq3.1-fast_reference2image"
    params = models.build_aliyun_parameters(
        q3, "draw", 1, _request_options(vidu_extra_parameters={"resolution": "2K", "aspect_ratio": "2:3"})
    )
    assert params["resolution"] == "2K" and not {"size", "seed"} & params.keys()
    params = models.build_aliyun_parameters(
        q3, "draw", 1, _request_options(vidu_extra_parameters={"resolution": "1K", "aspect_ratio": "auto"})
    )
    assert params["aspect_ratio"] == "auto" and "size" not in params


def test_vidu_rejects_known_oversized_batch_before_submission() -> None:
    model = "vidu/vidu-i2.5-fos_reference2image"
    provider = _provider(default_size="3840x2160", max_images=10)
    assert provider._build_payload("风景", model, "draw", [], 8)["parameters"]["n"] == 8
    with pytest.raises(ValueError, match="总像素"):
        provider._build_payload("风景", model, "draw", [], 9)
    auto_size = _provider(default_size="auto", max_images=10)
    assert auto_size._build_payload("风景", model, "draw", [], 10)["parameters"]["n"] == 10


def test_vidu_options_stay_with_their_model_and_task() -> None:
    models = _aliyun_models()
    i25 = "vidu/vidu-i2.5-solis_reference2image"
    q31 = "vidu/viduq3.1-fast_reference2image"
    mask = {"image": "https://example.invalid/mask.png"}
    options = _request_options(vidu_extra_parameters={
        "resolution": "2K", "aspect_ratio": "16:9", "quality": "Prime", "output_format": "webp",
        "background": "transparent", "mask": mask,
    })
    edited = models.build_aliyun_parameters(i25, "edit_image", 1, options)
    assert edited["mask"] == mask and edited["output_format"] == "webp"
    assert edited["quality"] == "prime" and edited["background"] == "transparent"
    assert not {"resolution", "aspect_ratio"} & edited.keys()
    assert "mask" not in models.build_aliyun_parameters(i25, "draw", 1, options)
    q31_edit = models.build_aliyun_parameters(q31, "edit_image", 1, options)
    assert q31_edit["resolution"] == "2K" and q31_edit["aspect_ratio"] == "16:9"
    assert not {"quality", "background", "output_format", "mask", "size", "seed"} & q31_edit.keys()
    for extra in [
        {"quality": "bad"}, {"background": "bad"}, {"output_format": "tiff"}, {"mask": "url"},
        {"background": "transparent", "output_format": "jpeg"}, {"mask": {"image": "file:///invalid"}},
    ]:
        with pytest.raises(ValueError, match="Vidu"):
            models.build_aliyun_parameters(i25, "edit_image", 1, _request_options(vidu_extra_parameters=extra))


def test_aliyun_reference_restrictions() -> None:
    provider = _provider()
    model = "kling/kling-v3-image-generation"
    for png, reason in [(_source_png(mode="RGBA"), "透明"), (_source_png((10, 10)), "300")]:
        with pytest.raises(ValueError, match=reason):
            provider._build_image_values(model, "url", [png], ["https://example.invalid/image"])
    with pytest.raises(ValueError, match="URL"):
        provider._build_image_values(model, "url", [_source_png()], ["https://user:pass@example.invalid/image"])
    with pytest.raises(ValueError, match="10:1"):
        provider._build_image_values("qwen-image-3.0", "base64", [_source_png((11, 1))], [])
    with pytest.raises(ValueError, match="4:1"):
        provider._build_image_values(
            "vidu/viduq3.1-fast_reference2image", "url", [_source_png((5, 1))], ["https://example.invalid/image"]
        )
    with pytest.raises(ValueError, match="2500"):
        provider._build_payload("画" * 2501, model, "draw", [], 1)
    with pytest.raises(ValueError, match="8192"):
        _provider(default_size="1408*11712")._build_payload("风景", "vidu/viduq3.1-fast_reference2image", "draw", [], 1)


def test_dashscope_sync_data_url_and_html_413(unused_tcp_port) -> None:
    from test_model_discovery import server

    source = _source_png()
    value = "data:image/png;base64," + base64.b64encode(source).decode("ascii")
    calls = []

    async def handler(request):
        assert request.path == "/api/v1/services/aigc/multimodal-generation/generation"
        assert request.content_type == "application/json"
        body = await request.json()
        assert body["parameters"]["response_format"] == "b64_json"
        assert body["input"]["messages"][0]["content"][0]["image"] == value
        calls.append(body["model"])
        if len(calls) == 2:
            return web.Response(text="<html>private gateway</html>", status=413)
        return web.json_response({"code": "0", "output": {"choices": [{"message": {"content": [{"image": value}]}}]}})

    async def run():
        async with server(handler, unused_tcp_port) as base:
            provider = _provider(base_url=base + "/api/v1", qwen_extra_parameters={"response_format": "b64_json"})
            assert await provider.edit_images("红色", "qwen-image-3.0", [source]) == [source]
            with pytest.raises(RuntimeError, match="413") as error:
                await provider.edit_images("蓝色", "qwen-image-3.0", [source])
            assert "private" not in str(error.value) and not error.value.retryable
            with pytest.raises(RuntimeError, match="Base64"):
                provider._decode_data_url("data:image/png;base64,not-an-image")
        assert len(calls) == 2

    asyncio.run(run())


def test_kling_uses_requested_watermarked_image_and_keeps_accepted_id_on_download_failure(monkeypatch) -> None:
    provider = _provider(watermark=True)
    calls = []

    async def request(method, url, **kwargs):
        calls.append(method)
        if method == "POST":
            return {"output": {"task_id": "remote-test"}}
        assert url.endswith("/tasks/remote-test")
        item = {"image": "https://example.invalid/plain", "watermark_image": "https://example.invalid/watermarked"}
        return {"output": {"task_status": "SUCCEEDED", "choices": [{"message": {"content": [item]}}]}}

    async def fail_download(url):
        assert url == "https://example.invalid/watermarked"
        raise TimeoutError()

    monkeypatch.setattr(provider, "_request_json", request)
    monkeypatch.setattr(provider, "_download_image", fail_download)
    with pytest.raises(RuntimeError, match="remote-test") as error:
        asyncio.run(provider.generate_images("蓝天", "kling/kling-v4-image-generation"))
    assert calls == ["POST", "GET"]
    assert not error.value.retryable and not error.value.allow_fallback


def test_qwen_3_uses_model_resolution_override_for_both_task_types() -> None:
    config = _config_module().DrawpicConfig()
    config.aliyun.model_size_overrides = ["qwen-image-3.0=1328*1328"]
    provider = _provider_router_class()(config).create_aliyun_provider()
    build_parameters = _aliyun_models().build_aliyun_parameters

    for task_type in ("draw", "edit_image"):
        assert build_parameters("qwen-image-3.0", task_type, 1, provider.request_options)["size"] == "1328*1328"
        assert build_parameters("qwen-image-3.0-pro", task_type, 1, provider.request_options)["size"] == "2048*2048"


def test_router_passes_aliyun_family_configuration() -> None:
    """路由创建适配器时不得漏传 Base URL、输入模式和族专用参数。"""

    config = _config_module().DrawpicConfig()
    config.aliyun.base_url = "https://workspace.example/api/v1"
    config.aliyun.image_input_mode = "url"
    config.aliyun.async_poll_interval_seconds = 0.25
    config.aliyun.qwen_prompt_extend_mode = "agent"
    config.aliyun.qwen_extra_parameters = ["custom_qwen=true"]
    config.aliyun.zimage_extra_parameters = ["custom_z=2"]
    config.aliyun.kling_extra_parameters = ["custom_kling=yes"]
    config.aliyun.vidu_extra_parameters = ["custom_vidu=false"]

    provider = _provider_router_class()(config).create_aliyun_provider()

    assert provider.base_url == "https://workspace.example/api/v1"
    assert provider.image_input_mode == "url"
    assert provider.async_poll_interval_seconds == 0.25
    assert provider.request_options.qwen_prompt_extend_mode == "agent"
    assert provider.request_options.qwen_extra_parameters == {"custom_qwen": True}
    assert provider.request_options.zimage_extra_parameters == {"custom_z": 2}
    assert provider.request_options.kling_extra_parameters == {"custom_kling": "yes"}
    assert provider.request_options.vidu_extra_parameters == {"custom_vidu": False}


def test_router_automatically_recognizes_aliyun_task_capabilities() -> None:
    """阿里云已知模型应在任务提交前自动识别文生图/图生图能力。"""

    config = _config_module().DrawpicConfig()
    config.aliyun.base_url = "https://workspace.example/api/v1"
    config.aliyun.models += [
        "qwen-image-edit",
        "z-image-turbo",
        "kling/kling-v3-image-generation",
        "vidu/viduq3-fast_reference2image",
    ]
    router = _provider_router_class()(config)

    assert router.evaluate_model_task_capability(
        "qwen-image-3.0",
        "draw",
    ).allowed
    assert router.evaluate_model_task_capability(
        "qwen-image-3.0",
        "edit_image",
    ).allowed
    zimage_edit = router.evaluate_model_task_capability(
        "z-image-turbo",
        "edit_image",
    )
    qwen_edit_draw = router.evaluate_model_task_capability(
        "qwen-image-edit",
        "draw",
    )
    assert not zimage_edit.allowed
    assert "不支持图生图" in zimage_edit.reason
    assert zimage_edit.source == "aliyun_registry"
    assert not qwen_edit_draw.allowed
    assert "不支持文生图" in qwen_edit_draw.reason
    assert qwen_edit_draw.source == "aliyun_registry"

    for model in (
        "qwen-image-3.0-pro",
        "kling/kling-v3-image-generation",
        "vidu/viduq3-fast_reference2image",
    ):
        assert router.evaluate_model_task_capability(model, "draw").allowed
        assert router.evaluate_model_task_capability(model, "edit_image").allowed


def test_manual_task_capability_lists_override_automatic_detection() -> None:
    """人工名单优先级最高，冲突配置必须显式失败。"""

    config = _config_module().DrawpicConfig()
    config.aliyun.models = ["qwen-image-3.0", "custom-image-model"]
    config.general.image_edit_unsupported_models = ["qwen-image-3.0"]
    config.general.text_to_image_unsupported_models = ["custom-image-model"]
    router = _provider_router_class()(config)

    manual_t2i = router.evaluate_model_task_capability(
        "qwen-image-3.0",
        "edit_image",
    )
    manual_i2i = router.evaluate_model_task_capability(
        "custom-image-model",
        "draw",
    )
    assert not manual_t2i.allowed and manual_t2i.source == "manual_t2i_only"
    assert not manual_i2i.allowed and manual_i2i.source == "manual_i2i_only"
    assert router.evaluate_model_task_capability("qwen-image-3.0", "draw").allowed
    assert router.evaluate_model_task_capability(
        "custom-image-model",
        "edit_image",
    ).allowed

    config.general.text_to_image_unsupported_models.append("qwen-image-3.0")
    conflict = router.evaluate_model_task_capability("qwen-image-3.0", "draw")
    assert not conflict.allowed
    assert conflict.source == "manual_conflict"
    assert "同时" in conflict.reason and "名单" in conflict.reason


def test_draw_service_passes_source_urls_only_to_aliyun_adapter() -> None:
    """后台链路应向阿里云传 URL，同时保持其他适配器原有签名。"""

    _bootstrap_plugin_package()
    draw_module = import_module(f"{_PKG_NAME}.src.maimai_drawpic.application.drawing")
    provider_class = _aliyun_provider_class()
    png_bytes = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+"
        "A8AAQUBAScY42YAAAAASUVORK5CYII="
    )

    class _Logger:
        def debug(self, *_args: Any) -> None:
            return None

        def info(self, *_args: Any) -> None:
            return None

        def warning(self, *_args: Any) -> None:
            return None

    class _Context:
        logger = _Logger()

    class _AliyunProvider(provider_class):
        def __init__(self) -> None:
            super().__init__(
                api_key="test-key",
                base_url="https://workspace.example/api/v1",
            )
            self.received_urls: list[str] = []

        async def edit_images_with_urls(
            self,
            prompt: str,
            model: str,
            image_bytes_list: list[bytes],
            image_urls: list[str],
            n: int = 1,
        ) -> list[bytes]:
            del prompt, model, image_bytes_list, n
            self.received_urls = image_urls
            return [png_bytes]

        async def edit_images(self, *args: Any, **kwargs: Any) -> list[bytes]:
            del args, kwargs
            raise AssertionError("阿里云不应调用旧 edit_images")

    class _OtherProvider:
        def __init__(self) -> None:
            self.called = False

        async def edit_images(
            self,
            prompt: str,
            model: str,
            image_bytes_list: list[bytes],
            n: int,
        ) -> list[bytes]:
            del prompt, model, image_bytes_list, n
            self.called = True
            return [png_bytes]

    class _Router:
        def __init__(self, provider: Any, provider_name: str) -> None:
            self.provider = provider
            self.provider_name = provider_name

        def validate_source_image_count(self, model: str, image_count: int) -> None:
            del model
            assert image_count == 1

        def supports_separate_negative_prompt(self, *_args: Any) -> bool:
            return False

        def get_negative_prompt_config(self, model: str):
            return types.SimpleNamespace(negative_prompt_enabled=False)

        def resolve_negative_prompt(self, model: str, request_negative_prompt: str, task_type: str) -> str:
            return ""

        def should_rewrite_prompt_to_english(self, *_args: Any) -> bool:
            return False

        def require_platform_for_model(self, *_args: Any, **_kwargs: Any):
            return self.provider, self.provider_name

        def resolve_model_request_timeout_seconds(self, model: str) -> int:
            return 10

    async def _run() -> None:
        source_urls = ["https://cdn.example/source.png"]
        source = _source_png()
        assert png_bytes != source
        aliyun_provider = _AliyunProvider()
        aliyun_service = draw_module.DrawService.__new__(draw_module.DrawService)
        aliyun_service.ctx = _Context()
        aliyun_service.router = _Router(aliyun_provider, "aliyun")
        aliyun_service.resolve_request_timeout_seconds = lambda: 10
        aliyun_attempt = draw_module.ImageRequestAttempt(
            model="kling/kling-v3-image-generation",
            provider_name="aliyun",
            openai_compatibility_mode="auto",
        )
        await aliyun_service._run_image_request_attempt(
            attempt=aliyun_attempt,
            prompt="保持主体",
            task_id="task-1",
            task_type="edit_image",
            source_image_bytes_list=[source],
            source_image_urls=source_urls,
            matched_message_id="msg-1",
        )
        assert aliyun_provider.received_urls == source_urls

        other_provider = _OtherProvider()
        other_service = draw_module.DrawService.__new__(draw_module.DrawService)
        other_service.ctx = _Context()
        other_service.router = _Router(other_provider, "openai")
        other_service.resolve_request_timeout_seconds = lambda: 10
        other_attempt = draw_module.ImageRequestAttempt(
            model="other-image-model",
            provider_name="openai",
            openai_compatibility_mode="auto",
        )
        await other_service._run_image_request_attempt(
            attempt=other_attempt,
            prompt="保持主体",
            task_id="task-2",
            task_type="edit_image",
            source_image_bytes_list=[source],
            source_image_urls=source_urls,
            matched_message_id="msg-1",
        )
        assert other_provider.called

    asyncio.run(_run())


def test_draw_service_rejects_unsupported_draw_during_attempt_build() -> None:
    """中央后台层应在任务创建前拒绝模型不支持的文生图能力。"""

    _bootstrap_plugin_package()
    draw_module = import_module(f"{_PKG_NAME}.src.maimai_drawpic.application.drawing")
    config = _config_module().DrawpicConfig()
    config.aliyun.base_url = "https://workspace.example/api/v1"
    config.aliyun.models = ["qwen-image-edit"]
    service = draw_module.DrawService.__new__(draw_module.DrawService)
    service.router = _provider_router_class()(config)
    service.ctx = types.SimpleNamespace(
        logger=types.SimpleNamespace(
            info=lambda *_args: None,
            warning=lambda *_args: None,
        )
    )

    try:
        service._build_image_request_attempt(
            model="qwen-image-edit",
            task_type="draw",
            openai_compatibility_mode="auto",
        )
    except ValueError as exc:
        assert "不支持文生图" in str(exc)
    else:
        raise AssertionError("纯编辑模型的文生图任务应在构建阶段被拒绝")
