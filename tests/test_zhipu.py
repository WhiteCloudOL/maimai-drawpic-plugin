"""智谱 GLM-Image 配置与请求参数测试。"""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from typing import Any

import asyncio
import pytest
import sys
import types


_PLUGIN_DIR = Path(__file__).resolve().parent.parent
_PKG_NAME = "maimai_drawpic_pkg"


def _bootstrap_plugin_package() -> None:
    """建立不依赖插件运行时的包导入环境。"""

    if _PKG_NAME not in sys.modules:
        package = types.ModuleType(_PKG_NAME)
        package.__path__ = [str(_PLUGIN_DIR)]
        sys.modules[_PKG_NAME] = package



def _zhipu_provider_class() -> Any:
    _bootstrap_plugin_package()
    return import_module(f"{_PKG_NAME}.src.maimai_drawpic.infrastructure.providers.zhipu").ZhipuImage


def _config_module() -> Any:
    _bootstrap_plugin_package()
    return import_module(f"{_PKG_NAME}.src.maimai_drawpic.domain.configuration.models")


def _provider_router_class() -> Any:
    _bootstrap_plugin_package()
    return import_module(f"{_PKG_NAME}.src.maimai_drawpic.application.routing").ProviderRouter


def test_glm_image_payload_matches_current_zhipu_api() -> None:
    """参数名回退到旧版会导致 GLM-Image 请求被上游拒绝。"""

    provider = _zhipu_provider_class()(
        api_key="test-key",
        quality="hd",
        size="1568x1056",
        watermark_enabled=False,
        user_id="user-123456",
        extra_parameters={"future_option": 42},
    )

    payload = provider._build_payload(prompt="一只猫", model="glm-image")

    assert payload == {
        "model": "glm-image",
        "prompt": "一只猫",
        "quality": "hd",
        "size": "1568x1056",
        "watermark_enabled": False,
        "user_id": "user-123456",
        "future_option": 42,
    }
    assert "response_format" not in payload
    assert "user" not in payload


def test_glm_image_defaults_are_selected() -> None:
    """智谱配置必须默认选中 GLM-Image，并使用官方推荐参数。"""

    config = _config_module().DrawpicConfig()

    assert config.plugin.config_version == "2.59.0"
    assert config.general.default_model == ""
    assert config.zhipu.models == ["glm-image"]
    assert config.zhipu.quality == ""
    assert config.zhipu.size == "1280x1280"
    assert config.zhipu.watermark_enabled is True
    assert config.zhipu.user_id == ""
    assert config.zhipu.extra_parameters == []


def test_blank_zhipu_optional_strings_are_omitted() -> None:
    """空的可选字符串不得覆盖智谱按模型提供的上游默认值。"""

    provider = _zhipu_provider_class()(
        api_key="test-key",
        quality="",
        size="",
        user_id="",
    )

    assert provider._build_payload("风景", "cogview-4") == {
        "model": "cogview-4",
        "prompt": "风景",
        "watermark_enabled": True,
    }


def test_router_forwards_zhipu_parameters() -> None:
    """路由遗漏新字段会让用户配置无法进入智谱请求体。"""

    config = _config_module().DrawpicConfig()
    config.zhipu.quality = "standard"
    config.zhipu.size = "1024x1024"
    config.zhipu.watermark_enabled = False
    config.zhipu.user_id = "user-654321"
    config.zhipu.extra_parameters = ["future_option=true"]

    provider = _provider_router_class()(config).create_zhipu_provider()

    assert provider._build_payload("风景", "cogview-4") == {
        "model": "cogview-4",
        "prompt": "风景",
        "quality": "standard",
        "size": "1024x1024",
        "watermark_enabled": False,
        "user_id": "user-654321",
        "future_option": True,
    }


def test_zhipu_extensions_cannot_bypass_model_or_prompt_and_sizes_are_normalized() -> None:
    provider = _zhipu_provider_class()(
        api_key="fixture", size="960×1728",
        extra_parameters={"model": "other", "prompt": "other", "response_format": "url", "user": "old"},
    )
    assert provider._build_payload("风景", "glm-image") == {
        "model": "glm-image", "prompt": "风景", "size": "960x1728", "watermark_enabled": True,
    }


@pytest.mark.parametrize(("model", "options"), [
    ("glm-image", {"quality": "standard"}),
    ("glm-image", {"size": "1500x1024"}),
    ("glm-image", {"size": "2048x2080"}),
    ("glm-image", {"user_id": "short"}),
    ("glm-image", {"extra_parameters": {"watermark_enabled": "false"}}),
    ("cogview-4", {"size": "2048x2048"}),
    ("cogview-3-flash", {"size": "256x512"}),
    ("cogview-4-250304", {"extra_parameters": {"size": "1K"}}),
])
def test_zhipu_refuses_invalid_parameters_before_http(model: str, options: dict) -> None:
    with pytest.raises(ValueError, match="智谱"):
        _zhipu_provider_class()(api_key="fixture", **options)._build_payload("风景", model)


def test_zhipu_error_codes_separate_safety_limits_and_temporary_busy() -> None:
    provider = _zhipu_provider_class()(api_key="fixture")
    rejected = provider._request_error(400, '{"error":{"code":"1301","message":"fixture"}}')
    assert rejected.rejected and not rejected.retryable and not rejected.allow_fallback
    assert "fixture" not in str(rejected)
    for code in ("1113", "1308", "1321"):
        assert not provider._request_error(429, '{"error":{"code":' + code + '}}').retryable
    assert provider._request_error(429, '{"error":{"code":1302}}').retryable


def test_zhipu_filtered_image_is_not_misreported_as_invalid_response() -> None:
    provider = _zhipu_provider_class()(api_key="test-key")
    with pytest.raises(RuntimeError) as caught:
        asyncio.run(provider._extract_images({"content_filter": [{"role": "assistant", "level": 0}], "data": []}))
    assert caught.value.rejected and not caught.value.retryable and not caught.value.allow_fallback
