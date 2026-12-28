"""maimai-drawpic 插件修复验证测试。

不依赖 MaiBot core，只验证插件内部纯逻辑模块。
运行方式：在插件目录下执行 python tests/test_fixes.py
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import sys
import tempfile
import types
from pathlib import Path
from time import sleep

# 把插件目录加入 sys.path，以便直接 import 插件内部模块
_PLUGIN_DIR = Path(__file__).resolve().parent.parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

_PKG_NAME = "maimai_drawpic_pkg"
if _PKG_NAME not in sys.modules:
    _pkg = types.ModuleType(_PKG_NAME)
    _pkg.__path__ = [str(_PLUGIN_DIR)]
    sys.modules[_PKG_NAME] = _pkg

from maimai_drawpic_pkg.src.maimai_drawpic.domain.configuration.models import DrawpicConfig, GeneralConfig, NovelAIModelConfig, StyleConfig, StylePresetConfig  # noqa: E402
from maimai_drawpic_pkg.src.maimai_drawpic.infrastructure.http import read_response_bytes, read_response_json  # noqa: E402
from maimai_drawpic_pkg.src.maimai_drawpic.infrastructure.media.images import detect_image_dimensions, detect_image_format, detect_mime_type  # noqa: E402
from maimai_drawpic_pkg.src.maimai_drawpic.interfaces.chat.message_images import _SOURCE_IMAGE_CACHE, _SOURCE_IMAGE_CACHE_ORDER, _normalize_stream_ids, _remember_source_image, SourceImageInput, cache_source_image_from_message, collect_command_source_image_inputs, extract_all_image_base64_from_message, extract_source_images_from_message, find_all_cached_source_images, find_all_cached_source_image_inputs, find_source_image_inputs  # noqa: E402
from maimai_drawpic_pkg.src.maimai_drawpic.application.moderation import DrawpicModerationService  # noqa: E402
from maimai_drawpic_pkg.src.maimai_drawpic.application.chat import ChatStreamService, ImageDeliveryUnconfirmedError  # noqa: E402
from maimai_drawpic_pkg.src.maimai_drawpic.domain.styles import StylePromptResolver  # noqa: E402
from maimai_drawpic_pkg.src.maimai_drawpic.infrastructure.storage.tasks import DrawTaskStore  # noqa: E402
from maimai_drawpic_pkg.src.maimai_drawpic.interfaces.chat.texts import build_style_text  # noqa: E402
from maimai_drawpic_pkg.src.maimai_drawpic.infrastructure.storage.quotas import UserQuotaStore  # noqa: E402
from maimai_drawpic_pkg.src.maimai_drawpic.infrastructure.providers.novelai import NovelAIImage  # noqa: E402
from maimai_drawpic_pkg.src.maimai_drawpic.infrastructure.providers.openai import OpenaiImage  # noqa: E402

# 构造一张最小 PNG 字节用于图片工具测试
_MINIMAL_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4"
    b"\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _FakeResponseContent:
    """模拟 aiohttp 流式响应体。"""

    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks

    async def iter_chunked(self, chunk_size: int):
        del chunk_size
        for chunk in self.chunks:
            yield chunk


class _FakeResponse:
    """提供响应大小校验所需的最小接口。"""

    def __init__(self, chunks: list[bytes], content_length: str = "") -> None:
        self.content = _FakeResponseContent(chunks)
        self.headers = {"Content-Length": content_length} if content_length else {}
        self.charset = None


class _FakeLogger:
    """记录日志的简易 logger，便于断言。"""

    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.infos: list[str] = []
        self.errors: list[str] = []
        self.debugs: list[str] = []

    def debug(self, message: str, *args: object) -> None:
        self.debugs.append(message % args if args else message)

    def warning(self, message: str, *args: object) -> None:
        self.warnings.append(message % args if args else message)

    def info(self, message: str, *args: object) -> None:
        self.infos.append(message % args if args else message)

    def error(self, message: str, *args: object) -> None:
        self.errors.append(message % args if args else message)


def test_image_utils_detect_mime_type() -> None:
    assert detect_mime_type(_MINIMAL_PNG) == "image/png"
    assert detect_image_format(_MINIMAL_PNG) == "png"
    dims = detect_image_dimensions(_MINIMAL_PNG)
    assert dims == (1, 1), dims
    print("[OK] image_utils: detect_mime_type / detect_image_format / detect_image_dimensions")


def test_provider_response_size_limit_applies_to_json() -> None:
    """图片服务的 JSON 与二进制响应均受统一大小限制。"""

    async def _run() -> None:
        response_json = await read_response_json(_FakeResponse([b'{"ok": true}']))
        assert response_json == {"ok": True}

        oversized_response = _FakeResponse([b"1234", b"5678"])
        try:
            await read_response_bytes(oversized_response, max_bytes=7)
        except RuntimeError as exc:
            assert "超过大小限制" in str(exc)
        else:
            raise AssertionError("超大响应应被拒绝")

    asyncio.run(_run())
    print("[OK] http_proxy: JSON 与二进制响应大小限制")


def test_openai_base_url_preserves_versioned_api_root() -> None:
    """OpenAI 兼容地址应在完整版本根路径后追加接口，且不重复 /v1。"""

    openai = OpenaiImage(api_key="test-key", base_url="https://api.openai.com/v1/")
    assert openai.base_url == "https://api.openai.com/v1"
    assert openai._build_api_url("images/generations") == (
        "https://api.openai.com/v1/images/generations"
    )

    ark = OpenaiImage(
        api_key="test-key",
        base_url="https://ark.cn-beijing.volces.com/api/v3",
    )
    assert ark._build_api_url("images/generations") == (
        "https://ark.cn-beijing.volces.com/api/v3/images/generations"
    )
    assert ark._build_api_url("chat/completions") == (
        "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
    )

    agent_plan = OpenaiImage(
        api_key="test-key",
        base_url="https://ark.cn-beijing.volces.com/api/plan/v3/",
    )
    assert agent_plan._build_api_url("images/generations") == (
        "https://ark.cn-beijing.volces.com/api/plan/v3/images/generations"
    )

    legacy = OpenaiImage(api_key="test-key", base_url="https://relay.example.com")
    assert legacy.base_url == "https://relay.example.com/v1"
    print("[OK] openai base_url: 保留 /v1、/api/v3 并兼容旧根地址")


def test_novelai_v5_payload_uses_v5_parameters() -> None:
    """NovelAI V5 请求使用结构化提示词和官方推荐噪声调度。"""

    provider = NovelAIImage(
        api_key="test-key",
        noise_schedule="native",
        v4_noise_schedule="exponential",
        negative_prompt="low quality",
        quality_toggle=False,
        sm=True,
        sm_dyn=True,
        extra_parameters={
            "params_version": 3,
            "noise_schedule": "exponential",
            "reference_image_multiple": ["unsupported"],
            "skip_cfg_above_sigma": 19,
        },
    )
    payload = provider._build_payload(
        prompt="1girl",
        model="nai-diffusion-5-full",
        action="generate",
        n=1,
    )
    parameters = payload["parameters"]

    assert parameters["params_version"] == 4
    assert parameters["noise_schedule"] == "karras"
    assert parameters["negative_prompt"] == "low quality"
    assert "uc" not in parameters
    assert parameters["cfg_rescale"] == 0
    assert parameters["dynamic_thresholding"] is False
    assert parameters["deliberate_euler_ancestral_bug"] is False
    assert parameters["prefer_brownian"] is True
    assert parameters["v4_prompt"]["caption"]["base_caption"] == "1girl"
    assert parameters["v4_negative_prompt"]["caption"]["base_caption"] == "low quality"
    assert "qualityToggle" not in parameters
    assert "ucPreset" not in parameters
    assert "sm" not in parameters
    assert "sm_dyn" not in parameters
    assert "reference_image_multiple" not in parameters
    assert "skip_cfg_above_sigma" not in parameters
    print("[OK] NovelAI V5: 使用官方参数并清理不支持字段")


def test_novelai_v4_and_v3_payloads_use_supported_parameters() -> None:
    """NovelAI V4 与 V3 请求使用各自支持的参数格式。"""

    provider = NovelAIImage(
        api_key="test-key",
        noise_schedule="native",
        v4_noise_schedule="exponential",
        negative_prompt="low quality",
        quality_toggle=False,
        sm=True,
        sm_dyn=True,
    )
    for model in (
        "nai-diffusion-4-full",
        "nai-diffusion-4-curated-preview",
        "nai-diffusion-4-5-full",
        "nai-diffusion-4-5-curated",
    ):
        v4_parameters = provider._build_payload(
            prompt="1girl",
            model=model,
            action="generate",
            n=1,
        )["parameters"]
        assert v4_parameters["params_version"] == 4
        assert v4_parameters["noise_schedule"] == "exponential"
        assert v4_parameters["prefer_brownian"] is True
        assert v4_parameters["deliberate_euler_ancestral_bug"] is False
        assert "uc" not in v4_parameters
        assert "sm" not in v4_parameters
        assert "sm_dyn" not in v4_parameters
        assert "qualityToggle" not in v4_parameters
        assert "ucPreset" not in v4_parameters

    for model in ("nai-diffusion-3", "nai-diffusion-furry-3"):
        v3_parameters = provider._build_payload(
            prompt="1girl",
            model=model,
            action="generate",
            n=1,
        )["parameters"]
        assert v3_parameters["noise_schedule"] == "native"
        assert "uc" not in v3_parameters
        assert v3_parameters["negative_prompt"] == "low quality"
        assert v3_parameters["params_version"] == 4
        assert v3_parameters["sm"] is True
        assert v3_parameters["sm_dyn"] is True
        assert "qualityToggle" not in v3_parameters
        assert "ucPreset" not in v3_parameters

    v3_img2img_parameters = provider._build_payload(
        prompt="1girl",
        model="nai-diffusion-3",
        action="img2img",
        n=1,
    )["parameters"]
    assert "sm" not in v3_img2img_parameters
    assert "sm_dyn" not in v3_img2img_parameters
    assert v3_img2img_parameters["add_original_image"] is True
    assert v3_img2img_parameters["extra_noise_seed"] == v3_img2img_parameters["seed"]
    print("[OK] NovelAI V4/V3: 使用模型支持的参数格式")


def test_novelai_quality_tags_follow_model_family() -> None:
    """NovelAI 质量增强按模型追加官方质量标签。"""

    provider = NovelAIImage(api_key="test-key", quality_toggle=True)
    quality_suffixes = {
        "nai-diffusion-5-full": "very aesthetic, masterpiece, no text",
        "nai-diffusion-5-curated": "very aesthetic, masterpiece, no text",
        "nai-diffusion-4-5-full": "location, very aesthetic, masterpiece, no text",
        "nai-diffusion-4-5-curated": (
            "location, masterpiece, no text, -0.8::feet::, rating:general"
        ),
        "nai-diffusion-4-full": "no text, best quality, very aesthetic, absurdres",
        "nai-diffusion-4-curated-preview": "rating:general, amazing quality, very aesthetic, absurdres",
        "nai-diffusion-3": "best quality, amazing quality, very aesthetic, absurdres",
        "nai-diffusion-furry-3": "{best quality}, {amazing quality}",
    }
    for model, suffix in quality_suffixes.items():
        payload = provider._build_payload(
            prompt="1girl",
            model=model,
            action="generate",
            n=1,
        )
        assert payload["input"] == f"1girl, {suffix}"

    v5_payload = provider._build_payload(
        prompt="1girl\nText: HELLO",
        model="nai-diffusion-5-full",
        action="generate",
        n=1,
    )
    assert v5_payload["input"] == "1girl, very aesthetic, masterpiece, no text\nText: HELLO"
    assert v5_payload["parameters"]["v4_prompt"]["caption"]["base_caption"] == v5_payload["input"]

    furry_v3_payload = provider._build_payload(
        prompt="1girl|forest:0.4",
        model="nai-diffusion-furry-3",
        action="generate",
        n=1,
    )
    assert furry_v3_payload["input"] == (
        "1girl, {best quality}, {amazing quality}|forest, {best quality}, {amazing quality}:0.4"
    )
    print("[OK] NovelAI 质量增强：按模型追加标签并保留 Text/混合提示词结构")


def test_novelai_sampler_compatibility_is_model_specific() -> None:
    """NovelAI DDIM 采样器按 V3 与 V4+ 的兼容规则转换。"""

    provider = NovelAIImage(
        api_key="test-key",
        sampler="ddim",
        quality_toggle=False,
    )
    v3_parameters = provider._build_payload(
        prompt="1girl",
        model="nai-diffusion-3",
        action="generate",
        n=1,
    )["parameters"]
    assert v3_parameters["sampler"] == "ddim_v3"
    assert "prefer_brownian" not in v3_parameters
    assert "sm" not in v3_parameters
    assert "sm_dyn" not in v3_parameters

    for model in ("nai-diffusion-4-full", "nai-diffusion-5-full"):
        parameters = provider._build_payload(
            prompt="1girl",
            model=model,
            action="generate",
            n=1,
        )["parameters"]
        assert parameters["sampler"] == "k_euler_ancestral"
        assert parameters["prefer_brownian"] is True
    print("[OK] NovelAI 采样器：V3 与 V4+ 使用对应 DDIM 兼容规则")


def test_novelai_custom_gateway_keeps_legacy_parameters() -> None:
    """NovelAPI 自定义模型继续接收兼容网关所需的旧版字段。"""

    provider = NovelAIImage(
        api_key="test-key",
        uc_preset=2,
        quality_toggle=True,
        sm=True,
        sm_dyn=True,
    )
    parameters = provider._build_payload(
        prompt="1girl",
        model="gateway-custom-model",
        action="generate",
        n=1,
    )["parameters"]
    assert parameters["ucPreset"] == 2
    assert parameters["qualityToggle"] is True
    assert parameters["sm"] is True
    assert parameters["sm_dyn"] is True
    print("[OK] NovelAPI 兼容网关：保留旧版参数")


def test_novelai_defaults_include_v5_models() -> None:
    """NovelAI 新配置只默认添加 V5 Full 与 Curated。"""

    configured_models = NovelAIModelConfig().models
    assert configured_models == ["nai-diffusion-5-full", "nai-diffusion-5-curated"]
    print("[OK] NovelAI 配置：默认模型列表仅提供 V5")


def test_novelai_mode_and_prompt_merging() -> None:
    """NAI mode、默认正向词和独立反向词按官方请求结构组合。"""

    provider = NovelAIImage(
        api_key="test-key",
        artist_tags="artist:example_one, artist:example_two",
        positive_prompt="default positive",
        negative_prompt="default negative, user negative",
        mode="furry",
        quality_toggle=False,
    )
    payload = provider._build_payload(
        prompt="user positive",
        model="nai-diffusion-5-full",
        action="generate",
        n=1,
    )
    assert payload["input"] == (
        "fur dataset, artist:example_one, artist:example_two, default positive, user positive"
    )
    assert payload["parameters"]["negative_prompt"] == "default negative, user negative"
    assert payload["parameters"]["v4_negative_prompt"]["caption"]["base_caption"] == (
        "default negative, user negative"
    )

    background_provider = NovelAIImage(
        api_key="test-key",
        mode="background",
        quality_toggle=False,
    )
    background_payload = background_provider._build_payload(
        prompt="city skyline",
        model="nai-diffusion-4-5-full",
        action="generate",
        n=1,
    )
    assert background_payload["input"] == "background dataset, city skyline"
    try:
        background_provider._build_payload(
            prompt="city skyline",
            model="nai-diffusion-3",
            action="generate",
            n=1,
        )
    except ValueError as exc:
        assert "V4.5 或 V5" in str(exc)
    else:
        raise AssertionError("NovelAI V3 不应接受 background mode")
    print("[OK] NovelAI mode：Furry 数据集标签与正反向提示词独立合并")


def test_negative_prompt_deduplication_preserves_weighted_and_escaped_terms() -> None:
    from maimai_drawpic_pkg.src.maimai_drawpic.domain.styles import deduplicate_negative_prompt

    assert deduplicate_negative_prompt("Blurry，watermark", "blurry; TEXT\nwatermark") == "Blurry, watermark, TEXT"
    weighted = "1.5::one, two, three::, (hands, fingers:1.2), {{bad anatomy}}"
    assert deduplicate_negative_prompt(weighted, "two, TWO", weighted) == weighted + ", two"
    assert deduplicate_negative_prompt(r"tag\,with comma, other", r"tag\,with comma") == r"tag\,with comma, other"
    assert deduplicate_negative_prompt("trailing\\") == "trailing\\"


def test_legacy_inline_options_preserve_json_and_negative_text() -> None:
    from maimai_drawpic_pkg.src.maimai_drawpic.domain.parameters import parse_key_value_options, split_inline_key_value_options

    values = split_inline_key_value_options(
        'negative_prompt=don\'t draw hands, blurry; watermark\n'
        'nested={"text": "a=b,c", "enabled": true}\ncustom_flag=false'
    )
    parsed = parse_key_value_options(values)
    assert parsed["negative_prompt"] == "don't draw hands, blurry; watermark"
    assert parsed["nested"] == {"text": "a=b,c", "enabled": True}
    assert parsed["custom_flag"] is False
    assert split_inline_key_value_options("seed=1, strength=0.5；custom=true") == [
        "seed=1", "strength=0.5", "custom=true",
    ]
    assert split_inline_key_value_options("seed=1，中文参数=值") == ["seed=1", "中文参数=值"]


def test_style_prompt_templates_are_platform_independent() -> None:
    """插件风格只渲染通用提示词，不携带任何 NAI mode。"""

    resolver = StylePromptResolver(
        StyleConfig(
            default_style="水彩",
            presets=[
                StylePresetConfig(
                    name="水彩",
                    positive_prompt_template="watercolor, {prompt}",
                    negative_prompt_template="oil painting, {negative_prompt}",
                )
            ],
        )
    )
    resolved = resolver.resolve(
        style_name="默认",
        user_prompt="a white cat",
        user_negative_prompt="blurry",
    )
    assert resolved.style_name == "水彩"
    assert resolved.positive_prompt == "watercolor, a white cat"
    assert resolved.negative_prompt == "oil painting, blurry"

    automatic = resolver.resolve(style_name="", user_prompt="a white cat", user_negative_prompt="blurry")
    assert automatic == resolved

    plain = resolver.resolve(style_name="none", user_prompt="plain prompt")
    assert plain.style_name == ""
    assert plain.positive_prompt == "plain prompt"
    assert plain.negative_prompt == ""

    image_only = resolver.resolve(style_name="水彩", user_prompt="")
    assert image_only.positive_prompt == "watercolor"
    print("[OK] style_prompts: 全平台风格模板与 NAI mode 相互独立")


def test_style_descriptions_are_structured_and_backward_compatible() -> None:
    """风格描述应保留名称兼容接口，并沿用启用与重名过滤规则。"""

    legacy_preset = StylePresetConfig(name="旧风格")
    assert legacy_preset.description == ""
    assert DrawpicConfig().plugin.config_version == "2.59.0"

    resolver = StylePromptResolver(
        StyleConfig(
            default_style="水彩",
            presets=[
                StylePresetConfig(
                    name="水彩",
                    description="柔和晕染的透明水彩质感，适合风景和插画",
                ),
                StylePresetConfig(name="赛博朋克"),
                StylePresetConfig(
                    name="  水彩  ",
                    description="重复名称不应覆盖首项",
                ),
                StylePresetConfig(
                    enabled=False,
                    name="已禁用",
                    description="不应出现",
                ),
            ],
        )
    )

    assert resolver.get_style_names() == ["水彩", "赛博朋克"]
    assert [
        {"name": detail.name, "description": detail.description}
        for detail in resolver.get_style_details()
    ] == [
        {
            "name": "水彩",
            "description": "柔和晕染的透明水彩质感，适合风景和插画",
        },
        {"name": "赛博朋克", "description": ""},
    ]

    style_text = build_style_text(resolver)
    assert "默认风格：水彩" in style_text
    assert "· 水彩 —— 柔和晕染的透明水彩质感，适合风景和插画" in style_text
    assert "· 赛博朋克\n" in style_text
    assert "赛博朋克 ——" not in style_text


def test_draw_styles_tool_returns_description_details() -> None:
    """draw_styles 应新增结构化明细，同时保持 styles 字符串列表不变。"""

    plugin = _build_context_test_plugin()
    plugin._style_prompt_resolver = StylePromptResolver(
        StyleConfig(
            default_style="水彩",
            presets=[
                StylePresetConfig(
                    name="水彩",
                    description="柔和晕染的透明水彩质感",
                ),
                StylePresetConfig(name="线稿"),
            ],
        )
    )

    result = asyncio.run(plugin.handle_draw_styles())

    assert result["success"] is True
    assert result["styles"] == ["水彩", "线稿"]
    assert result["style_details"] == [
        {"name": "水彩", "description": "柔和晕染的透明水彩质感"},
        {"name": "线稿", "description": ""},
    ]
    assert result["default_style"] == "水彩"


def test_style_description_reply_uses_muted_smaller_text() -> None:
    """图片回复中的风格描述应使用较小字号与灰色，名称保持正文样式。"""

    resolver = StylePromptResolver(
        StyleConfig(
            presets=[
                StylePresetConfig(
                    name="水彩",
                    description="柔和晕染的透明水彩质感",
                ),
                StylePresetConfig(name="线稿"),
            ]
        )
    )
    texts_module = importlib.import_module(f"{_PKG_NAME}.src.maimai_drawpic.interfaces.chat.texts")
    renderer_module = importlib.import_module(f"{_PKG_NAME}.src.maimai_drawpic.interfaces.chat.image_reply")

    rich_lines = texts_module.build_style_reply_lines(resolver)
    style_line = next(
        line for line in rich_lines if line and line[0].text == "· 水彩"
    )
    plain_line = next(
        line for line in rich_lines if line and line[0].text == "· 线稿"
    )

    assert [(span.text, span.style) for span in style_line] == [
        ("· 水彩", "body"),
        (" —— 柔和晕染的透明水彩质感", "muted"),
    ]
    assert [(span.text, span.style) for span in plain_line] == [
        ("· 线稿", "body"),
    ]
    assert renderer_module.PinkImageReplyRenderer.MUTED_FONT_SIZE < (
        renderer_module.PinkImageReplyRenderer.BODY_FONT_SIZE
    )
    assert renderer_module.PinkImageReplyRenderer.MUTED_TEXT_COLOR == "#9B8F93"

    renderer = renderer_module.PinkImageReplyRenderer()
    image_bytes = renderer.render_rich("绘图风格", rich_lines)
    assert image_bytes.startswith(b"\x89PNG\r\n\x1a\n")


def test_novelai_v3_mode_switches_effective_model() -> None:
    """V3 mode 使用两个官方模型，V4+ mode 不改模型 ID。"""

    from maimai_drawpic_pkg.src.maimai_drawpic.domain.configuration.models import DrawpicConfig
    from maimai_drawpic_pkg.src.maimai_drawpic.application.routing import ProviderRouter

    config = DrawpicConfig()
    config.novelai.models += ["nai-diffusion-3", "nai-diffusion-furry-3"]
    router = ProviderRouter(config, logger=_FakeLogger())
    router.config.novelai.default_artist_tags = "artist:default"
    assert router.resolve_novelai_artist_tags() == "artist:default"
    assert router.resolve_novelai_artist_tags("artist:session") == "artist:session"
    assert router.resolve_novelai_model_for_mode("nai-diffusion-3", "furry") == (
        "nai-diffusion-furry-3"
    )
    assert router.resolve_novelai_model_for_mode("nai-diffusion-furry-3", "anime") == (
        "nai-diffusion-3"
    )
    assert router.resolve_novelai_model_for_mode("nai-diffusion-5-full", "furry") == (
        "nai-diffusion-5-full"
    )
    print("[OK] NovelAI mode：V3 切换模型，V4+ 保持模型并使用数据集标签")


def test_regular_novelai_route_uses_session_settings_and_prompts() -> None:
    """普通绘图选中 NAI 后应与 NAI 专属入口使用同一套请求参数。"""

    from maimai_drawpic_pkg.src.maimai_drawpic.domain.configuration.models import DrawpicConfig
    from maimai_drawpic_pkg.src.maimai_drawpic.application.drawing import DrawService
    from maimai_drawpic_pkg.src.maimai_drawpic.application.routing import ProviderRouter

    config = DrawpicConfig()
    config.novelai.models += ["nai-diffusion-3", "nai-diffusion-furry-3"]
    config.novelai.positive_prompt = "default positive"
    config.novelai.negative_prompt = "default negative"
    config.novelai.default_artist_tags = "artist:default"
    config.novelai.img2img_strength = 0.72
    config.novelai.img2img_noise = 0.18
    config.novelai.quality_toggle = False
    router = ProviderRouter(config, logger=_FakeLogger())
    service = DrawService(
        ctx=types.SimpleNamespace(logger=_FakeLogger()),
        router=router,
        stream_service=None,
        moderation_service=None,
        task_store=None,
    )

    attempt = service._build_image_request_attempt(
        model="nai-diffusion-3",
        task_type="draw",
        openai_compatibility_mode="",
        novelai_mode="furry",
        novelai_artist_tags="artist:session",
    )
    assert attempt.model == "nai-diffusion-furry-3"
    assert attempt.novelai_mode == "furry"
    assert attempt.novelai_artist_tags == "artist:session"

    provider, provider_name = router.require_platform_for_model(
        attempt.model,
        attempt.openai_compatibility_mode,
        request_negative_prompt="user negative",
        novelai_mode=attempt.novelai_mode,
        novelai_artist_tags=attempt.novelai_artist_tags,
    )
    assert provider_name == "novelai"
    assert isinstance(provider, NovelAIImage)
    payload = provider._build_payload(
        prompt="user positive",
        model=attempt.model,
        action="generate",
        n=1,
    )
    assert payload["input"] == "artist:session, default positive, user positive"
    assert payload["parameters"]["negative_prompt"] == "user negative, default negative"
    assert provider.img2img_strength == 0.72
    assert provider.img2img_noise == 0.18
    print("[OK] 普通 NAI 路由：mode、画师标签、平台参数和正反向提示词保持一致")


def test_novelai_mode_is_persisted_per_session() -> None:
    """NAI mode 按平台和聊天目标持久化，不与其他会话混用。"""

    from maimai_drawpic_pkg.src.maimai_drawpic.domain.configuration.models import DrawpicConfig
    from maimai_drawpic_pkg.src.maimai_drawpic.application.routing import ProviderRouter
    from maimai_drawpic_pkg.src.maimai_drawpic.infrastructure.storage.preferences import SessionPreferenceStore

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "preferences.json"
        router = ProviderRouter(DrawpicConfig(), logger=_FakeLogger())
        store = SessionPreferenceStore(path=path, router=router, logger=_FakeLogger())
        stored = store.set_preference(
            "stream-1",
            group_id="10000",
            platform="qq",
            novelai_mode="furry",
            novelai_artist_tags="artist:session_artist",
        )
        assert stored["novelai_mode"] == "furry"
        assert stored["novelai_artist_tags"] == "artist:session_artist"

        reloaded = SessionPreferenceStore(path=path, router=router, logger=_FakeLogger())
        reloaded.load()
        assert reloaded.get_preference("stream-1", group_id="10000")["novelai_mode"] == "furry"
        assert reloaded.get_preference("stream-1", group_id="10000")["novelai_artist_tags"] == (
            "artist:session_artist"
        )
        assert reloaded.get_preference("stream-2", group_id="20000")["novelai_mode"] == ""
        assert reloaded.get_preference("stream-2", group_id="20000")["novelai_artist_tags"] == ""
    print("[OK] session_preferences: NovelAI mode 会话级持久化与隔离")


def test_task_store_update_missing_task_returns_none() -> None:
    """P0-1: update_task 对不存在的 task_id 返回 None 而非抛 KeyError。"""
    with tempfile.TemporaryDirectory() as tmp:
        store = DrawTaskStore(path=Path(tmp) / "tasks.json", logger=_FakeLogger())
        store.load()
        # 直接调用 update_task，task_id 不存在
        result = store.update_task("nonexistent-id", status="failed", message="test")
        assert result is None, f"期望 None，得到 {result!r}"
        # mark_status_queried 同理
        result2 = store.mark_status_queried("nonexistent-id")
        assert result2 is None, f"期望 None，得到 {result2!r}"
        print("[OK] task_store: update_task / mark_status_queried 对缺失 task 返回 None")


def test_task_store_normal_flow_still_works() -> None:
    """确保正常任务流程未被破坏。"""
    with tempfile.TemporaryDirectory() as tmp:
        logger = _FakeLogger()
        store = DrawTaskStore(path=Path(tmp) / "tasks.json", logger=logger)
        store.load()
        record = store.create_task(
            session_key="qq:group:1",
            stream_id="s1",
            task_type="draw",
            prompt="hello",
            model="m1",
            provider="aliyun",
            message="pending",
        )
        updated = store.update_task(record.task_id, status="running", message="running")
        assert updated is not None and updated.status == "running"
        queried = store.mark_status_queried(record.task_id)
        assert queried is not None and queried.last_status_query_at is not None
        print("[OK] task_store: 正常任务流程仍然工作")


def test_background_tasks_are_concurrent_and_user_isolated() -> None:
    """多个用户的绘图请求应独立并发，且任务状态不可相互覆盖或查询。"""

    from maimai_drawpic_pkg.src.maimai_drawpic.application.drawing import DrawService

    class _ConcurrentProvider:
        def __init__(self) -> None:
            self.started_prompts: list[str] = []
            self.all_started = asyncio.Event()
            self.release = asyncio.Event()

        async def generate_images(self, prompt: str, model: str, n: int = 1) -> list[bytes]:
            del model, n
            self.started_prompts.append(prompt)
            if len(self.started_prompts) == 2:
                self.all_started.set()
            await self.release.wait()
            return [_MINIMAL_PNG]

    class _ConcurrentRouter:
        def __init__(self, provider: _ConcurrentProvider) -> None:
            self.provider = provider
            self.config = types.SimpleNamespace(
                general=types.SimpleNamespace(
                    fallback_model="", fallback_models=[], request_retry_count=0,
                    sync_generated_images_to_history=False,
                )
            )

        @staticmethod
        def validate_source_image_count(model: str, image_count: int) -> None:
            del model
            assert image_count == 0

        @staticmethod
        def get_model_provider(model: str) -> str:
            return "openai" if model == "model" else ""

        @staticmethod
        def resolve_openai_compatibility_mode(mode: str, model: str) -> str:
            del mode, model
            return "images_api"

        @staticmethod
        def get_image_edit_unsupported_reason(model: str) -> str:
            del model
            return ""

        @staticmethod
        def evaluate_model_task_capability(model: str, task_type: str):
            del model, task_type
            return types.SimpleNamespace(allowed=True, reason="", source="test")

        @staticmethod
        def resolve_fallback_models(primary_model: str = "") -> list[str]:
            return []

        @staticmethod
        def resolve_fallback_model(primary_model: str = "") -> str:
            del primary_model
            return ""

        @staticmethod
        def get_fallback_model_unavailable_reason(primary_model: str = "") -> str:
            del primary_model
            return ""

        @staticmethod
        def resolve_request_timeout_seconds() -> int:
            return 10

        @staticmethod
        def resolve_model_request_timeout_seconds(model: str) -> int:
            return 10

        @staticmethod
        def get_negative_prompt_config(model: str):
            return types.SimpleNamespace(negative_prompt_enabled=True)

        @staticmethod
        def resolve_negative_prompt(model: str, request_negative_prompt: str, task_type: str) -> str:
            return request_negative_prompt

        @staticmethod
        def supports_separate_negative_prompt(model: str, task_type: str) -> bool:
            del model, task_type
            return False

        @staticmethod
        def should_rewrite_prompt_to_english(provider_name: str, model: str) -> bool:
            del provider_name, model
            return False

        def require_platform_for_model(self, model: str, mode: str, **kwargs):
            del model, mode, kwargs
            return self.provider, "openai"

    class _NoModeration:
        @staticmethod
        def is_image_review_enabled() -> bool:
            return False

    class _ConcurrentStream:
        async def send_generated_images_with_fallback(self, **kwargs) -> int:
            del kwargs
            return 1

    async def _run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            provider = _ConcurrentProvider()
            task_store = DrawTaskStore(
                path=Path(tmp) / "tasks.json",
                logger=_FakeLogger(),
            )
            service = DrawService(
                ctx=types.SimpleNamespace(logger=_FakeLogger()),
                router=_ConcurrentRouter(provider),
                stream_service=_ConcurrentStream(),
                moderation_service=_NoModeration(),
                task_store=task_store,
            )
            first = await service.start_background_image_request(
                prompt="first",
                stream_id="group-stream",
                resolved_model="model",
                resolved_openai_mode="images_api",
                provider_name="openai",
                user_id="user-1",
                group_id="group-1",
            )
            second = await service.start_background_image_request(
                prompt="second",
                stream_id="group-stream",
                resolved_model="model",
                resolved_openai_mode="images_api",
                provider_name="openai",
                user_id="user-2",
                group_id="group-1",
            )

            await asyncio.wait_for(provider.all_started.wait(), timeout=1)
            assert set(provider.started_prompts) == {"first", "second"}
            assert len(service.background_tasks) == 2
            assert first["task_id"] != second["task_id"]

            first_status = service.get_task_status_payload(
                "group-stream",
                first["task_id"],
                user_id="user-1",
                group_id="group-1",
            )
            cross_user_status = service.get_task_status_payload(
                "group-stream",
                first["task_id"],
                user_id="user-2",
                group_id="group-1",
            )
            assert first_status["success"] is True
            assert cross_user_status["success"] is False

            provider.release.set()
            running_tasks = list(service.background_tasks)
            await asyncio.gather(*running_tasks)
            assert task_store.get_task(first["task_id"]).status == "completed"
            assert task_store.get_task(second["task_id"]).status == "completed"

    asyncio.run(_run())
    print("[OK] draw_service: 多用户绘图任务独立并发且状态按用户隔离")


def test_moderation_parse_review_response_robust() -> None:
    """P1-3: 审核结论解析增强鲁棒性。"""
    # 标准格式
    r = DrawpicModerationService._parse_review_response("结论：PASS\n原因：安全")
    assert r.passed is True and r.reason == "安全"
    r = DrawpicModerationService._parse_review_response("结论：REJECT\n原因：违规")
    assert r.passed is False and r.reason == "违规"
    # 半角冒号
    r = DrawpicModerationService._parse_review_response("结论: PASS")
    assert r.passed is True
    # 多行前置说明 + 独立结论行
    r = DrawpicModerationService._parse_review_response("好的，我来审核。\n结论：PASS\n原因：ok")
    assert r.passed is True, "多行前置说明后应识别 PASS"
    r = DrawpicModerationService._parse_review_response("分析完毕。\n结论：REJECT\n原因：不安全")
    assert r.passed is False, "多行前置说明后应识别 REJECT"
    # 否定句和非结构化关键词不能作为审核结论
    for invalid_response in (
        "NOT PASS",
        "This content cannot pass moderation",
        "应当 REJECT 该内容",
        "结论：PASS\n结论：REJECT",
    ):
        try:
            DrawpicModerationService._parse_review_response(invalid_response)
            raise AssertionError("非结构化审核结果应抛 RuntimeError")
        except RuntimeError:
            pass
    # 空结果
    try:
        DrawpicModerationService._parse_review_response("")
        raise AssertionError("空响应应抛 RuntimeError")
    except RuntimeError:
        pass
    # 无法识别
    try:
        DrawpicModerationService._parse_review_response("今天天气不错")
        raise AssertionError("无法识别的内容应抛 RuntimeError")
    except RuntimeError:
        pass
    print("[OK] moderation: _parse_review_response 分层匹配鲁棒性")


def test_source_image_cache_ttl() -> None:
    """P2-7: 源图缓存 TTL 过期。"""
    # 清空缓存确保干净环境
    _SOURCE_IMAGE_CACHE.clear()
    _SOURCE_IMAGE_CACHE_ORDER.clear()
    # 临时把 TTL 调到极小以便测试
    import maimai_drawpic_pkg.src.maimai_drawpic.interfaces.chat.message_images as mu

    original_ttl = mu._SOURCE_IMAGE_CACHE_TTL_SECONDS
    mu._SOURCE_IMAGE_CACHE_TTL_SECONDS = 0.2
    try:
        _remember_source_image("stream-1", "msg-1", ["base64data"])
        # 立即查找应命中
        found = find_all_cached_source_images("stream-1", "msg-1")
        assert found is not None, "刚写入的缓存应命中"
        assert found[0] == ["base64data"]
        # 等待 TTL 过期
        sleep(0.3)
        found_after = find_all_cached_source_images("stream-1", "msg-1")
        assert found_after is None, "TTL 过期后应返回 None"
    finally:
        mu._SOURCE_IMAGE_CACHE_TTL_SECONDS = original_ttl
        _SOURCE_IMAGE_CACHE.clear()
        _SOURCE_IMAGE_CACHE_ORDER.clear()
    print("[OK] message_utils: 源图缓存 TTL 过期生效")


def test_extract_source_images_preserves_adapter_url() -> None:
    """图片段的真实数据与适配器原始 URL 应成对保留。"""

    image_base64 = base64.b64encode(_MINIMAL_PNG).decode("ascii")
    message = {
        "message_segments": [
            {
                "type": "image",
                "binary_data_base64": image_base64,
                "url": "https://cdn.example/source.png?signature=secret",
            }
        ]
    }

    assert extract_source_images_from_message(message) == [
        SourceImageInput(
            base64_data=image_base64,
            url="https://cdn.example/source.png?signature=secret",
        )
    ]
    assert extract_all_image_base64_from_message(message) == [image_base64]


def test_extract_source_images_supports_url_shapes_and_deduplicates() -> None:
    """常见适配器 URL 字段均应识别，重复消息结构不能重复计数。"""

    image_base64 = base64.b64encode(_MINIMAL_PNG).decode("ascii")
    segments = [
        {
            "type": "image",
            "base64": image_base64,
            "data": {"url": "https://cdn.example/nested.png"},
        },
        {
            "type": "image",
            "image_base64": image_base64,
            "image_url": {"url": "https://cdn.example/object.png"},
        },
        {
            "type": "image",
            "file_base64": image_base64,
            "file_url": "file:///tmp/private.png",
            "download_url": "https://cdn.example/download.png",
        },
    ]
    message = {"message_segments": segments, "raw_message": list(segments)}

    assert extract_source_images_from_message(message) == [
        SourceImageInput(image_base64, "https://cdn.example/nested.png")
    ]


def test_source_image_cache_preserves_url_and_compatibility_view() -> None:
    """缓存必须保留 URL，旧接口仍只返回 Base64 列表。"""

    _SOURCE_IMAGE_CACHE.clear()
    _SOURCE_IMAGE_CACHE_ORDER.clear()
    image_base64 = base64.b64encode(_MINIMAL_PNG).decode("ascii")
    message = {
        "message_id": "msg-with-url",
        "message_segments": [
            {
                "type": "image",
                "binary_data_base64": image_base64,
                "image_url": "https://cdn.example/source.png",
            }
        ],
    }

    try:
        assert asyncio.run(cache_source_image_from_message("stream-1", message)) == (
            "msg-with-url",
            1,
        )
        assert find_all_cached_source_image_inputs("stream-1", "msg-with-url") == (
            [SourceImageInput(image_base64, "https://cdn.example/source.png")],
            "msg-with-url",
        )
        assert find_all_cached_source_images("stream-1", "msg-with-url") == (
            [image_base64],
            "msg-with-url",
        )
    finally:
        _SOURCE_IMAGE_CACHE.clear()
        _SOURCE_IMAGE_CACHE_ORDER.clear()


def test_command_source_image_inputs_keep_url() -> None:
    """命令和通用查找新接口应把 URL 一直传到调用端。"""

    class _NoCapabilityCalls:
        async def call_capability(self, *_args, **_kwargs):
            raise AssertionError("直接图片不应触发消息查询")

    image_base64 = base64.b64encode(_MINIMAL_PNG).decode("ascii")
    message = {
        "message_segments": [
            {
                "type": "image",
                "binary_data_base64": image_base64,
                "url": "https://cdn.example/command.png",
            }
        ]
    }

    async def _run() -> None:
        expected = [
            SourceImageInput(
                base64_data=image_base64,
                url="https://cdn.example/command.png",
            )
        ]
        collected = await collect_command_source_image_inputs(
            _NoCapabilityCalls(),
            "stream-1",
            message,
        )
        assert collected == expected
        found, matched_message_id = await find_source_image_inputs(
            _NoCapabilityCalls(),
            "stream-1",
            current_message=message,
        )
        assert found == expected
        assert matched_message_id == ""

    asyncio.run(_run())


def test_image_lookup_candidates_stay_in_current_streams() -> None:
    """消息图片查询仅使用明确提供的聊天流。"""

    assert _normalize_stream_ids("stream-1") == ["stream-1"]
    assert _normalize_stream_ids(["stream-1", "stream-2", ""]) == ["stream-1", "stream-2"]
    print("[OK] message_utils: 图片查询候选聊天流保持隔离")


def test_image_delivery_exception_preserves_partial_without_resend() -> None:
    """多图部分发送异常时保留已确认数量，不切换聊天流重复发送。"""

    class _FakeSend:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        async def image(self, image_base64: str, stream_id: str) -> bool:
            self.calls.append((stream_id, image_base64))
            if stream_id == "stream-1" and len(self.calls) == 2:
                raise RuntimeError("第二张发送失败")
            return True

    class _DeliveryService(ChatStreamService):
        def __init__(self, ctx) -> None:
            super().__init__(ctx)
            self.stream_ids = iter(("stream-1", "stream-2"))

        async def resolve_live_stream_id(self, **kwargs) -> str:
            del kwargs
            return next(self.stream_ids)

    sender = _FakeSend()
    ctx = types.SimpleNamespace(send=sender, logger=_FakeLogger())
    try:
        asyncio.run(
            _DeliveryService(ctx).send_generated_images_with_fallback(
                "original-stream", [b"first", b"second"],
            )
        )
        raise AssertionError("发送异常应保留未确认结果")
    except ImageDeliveryUnconfirmedError as exc:
        assert exc.sent_count == 1
    assert [stream_id for stream_id, _ in sender.calls] == ["stream-1", "stream-1"]
    print("[OK] stream_service: 多图发送异常不会切换会话或重复发送")


def test_unconfirmed_image_delivery_is_not_retried() -> None:
    """投递结果未知时停止自动重试。"""

    class _FakeSend:
        def __init__(self) -> None:
            self.calls = 0

        async def image(self, image_base64: str, stream_id: str) -> bool:
            del image_base64, stream_id
            self.calls += 1
            return False

    class _DeliveryService(ChatStreamService):
        async def resolve_live_stream_id(self, **kwargs) -> str:
            del kwargs
            return "stream-1"

    sender = _FakeSend()
    ctx = types.SimpleNamespace(send=sender, logger=_FakeLogger())
    try:
        asyncio.run(_DeliveryService(ctx).send_generated_images_with_fallback("original-stream", [b"image"]))
        raise AssertionError("投递结果未知时应抛出 ImageDeliveryUnconfirmedError")
    except ImageDeliveryUnconfirmedError:
        pass
    assert sender.calls == 1
    print("[OK] stream_service: 投递结果未知时停止自动重试")


def test_provider_router_openai_routes_cache() -> None:
    """P2-8: OpenAI 路由列表缓存。"""
    # 通过包上下文导入，使 provider_router 的相对导入可用
    from maimai_drawpic_pkg.src.maimai_drawpic.application.routing import ProviderRouter

    class _StubConfig:
        class openai:
            enabled = True
            models = ["gpt-image-2"]
            api_key = "k"
            base_url = "https://api.openai.com"
            default_openai_compatibility_mode = "auto"
            default_size = "1024x1024"
            model_size_overrides: list[str] = []
            quality = ""
            response_format = ""
            output_format = ""
            background = ""
            moderation = ""
            max_images = 1
            extra_parameters: list[str] = []
            rewrite_prompt_to_english = False
            instances: list = []

        class aliyun:
            enabled = False
            models: list[str] = []

        class google:
            enabled = False
            models: list[str] = []

        class zhipu:
            enabled = False
            models: list[str] = []

        class minimax:
            enabled = False
            models: list[str] = []

        class volcengine:
            enabled = False
            models: list[str] = []

        class siliconflow:
            enabled = False
            models: list[str] = []

        class novelai:
            enabled = False
            models: list[str] = []

        class comfyui:
            enabled = False

        class general:
            default_model = "gpt-image-2"
            fallback_model = ""
            fallback_models = []
            request_retry_count = 0
            request_timeout_seconds = 60
            image_edit_unsupported_models: list[str] = []
            text_to_image_unsupported_models: list[str] = []

    router = ProviderRouter(_StubConfig(), logger=_FakeLogger())
    routes1 = router._iter_openai_routes()
    routes2 = router._iter_openai_routes()
    assert routes1 is routes2, "二次调用应返回同一缓存列表对象"
    assert router._openai_routes_cache is not None
    assert [r.display_model for r in routes1] == ["gpt-image-2"]
    print("[OK] provider_router: OpenAI 路由列表缓存生效")


def test_provider_router_fallback_model_resolution() -> None:
    """生图备选模型解析。"""
    from maimai_drawpic_pkg.src.maimai_drawpic.application.routing import ProviderRouter

    class _StubConfig:
        class agnes:
            enabled = False
            models = []

        class openai:
            enabled = True
            models = ["gpt-image-2", "gpt-image-fallback"]
            api_key = "k"
            base_url = "https://api.openai.com"
            default_openai_compatibility_mode = "auto"
            default_size = "1024x1024"
            model_size_overrides: list[str] = []
            quality = ""
            response_format = ""
            output_format = ""
            background = ""
            moderation = ""
            max_images = 1
            extra_parameters: list[str] = []
            rewrite_prompt_to_english = False
            instances: list = []

        class aliyun:
            enabled = False
            models: list[str] = []

        class google:
            enabled = False
            models: list[str] = []

        class zhipu:
            enabled = False
            models: list[str] = []

        class minimax:
            enabled = False
            models: list[str] = []

        class volcengine:
            enabled = False
            models: list[str] = []

        class siliconflow:
            enabled = False
            models: list[str] = []

        class novelai:
            enabled = False
            models: list[str] = []

        class comfyui:
            enabled = False

        class general:
            default_model = "gpt-image-2"
            fallback_model = "gpt-image-fallback"
            fallback_models = []
            request_retry_count = 0
            request_timeout_seconds = 60
            image_edit_unsupported_models: list[str] = []
            text_to_image_unsupported_models: list[str] = []

    router = ProviderRouter(_StubConfig(), logger=_FakeLogger())
    assert router.resolve_fallback_model("gpt-image-2") == "gpt-image-fallback"
    assert router.get_fallback_model_unavailable_reason("gpt-image-2") == ""

    router.config.general.fallback_model = "gpt-image-2"
    assert router.resolve_fallback_model("gpt-image-2") == ""
    assert "相同" in router.get_fallback_model_unavailable_reason("gpt-image-2")

    router.config.general.fallback_model = "missing-model"
    assert router.resolve_fallback_model("gpt-image-2") == ""
    assert "未归属于" in router.get_fallback_model_unavailable_reason("gpt-image-2")
    print("[OK] provider_router: 生图备选模型解析与不可用原因")


def test_style_negative_prompt_routing() -> None:
    """支持独立反向词的平台单独传递，其他平台合并到提示词。"""

    from maimai_drawpic_pkg.src.maimai_drawpic.application.drawing import DrawService, ImageRequestAttempt

    class _Provider:
        def __init__(self) -> None:
            self.prompts: list[str] = []

        async def generate_images(self, prompt: str, model: str, n: int = 1) -> list[bytes]:
            del model, n
            self.prompts.append(prompt)
            return [_MINIMAL_PNG]

    class _Router:
        def __init__(self, supports_negative: bool) -> None:
            self.supports_negative = supports_negative
            self.provider = _Provider()
            self.received_negative = ""

        @staticmethod
        def get_negative_prompt_config(model: str):
            return types.SimpleNamespace(negative_prompt_enabled=True)

        @staticmethod
        def resolve_negative_prompt(model: str, request_negative_prompt: str, task_type: str) -> str:
            return request_negative_prompt

        def supports_separate_negative_prompt(self, model: str, task_type: str) -> bool:
            del model, task_type
            return self.supports_negative

        @staticmethod
        def merge_prompt_parts(*parts: str) -> str:
            return ", ".join(part for part in parts if part)

        @staticmethod
        def should_rewrite_prompt_to_english(provider_name: str, model: str) -> bool:
            del provider_name, model
            return False

        def require_platform_for_model(self, model: str, mode: str, **kwargs):
            del model, mode
            self.received_negative = kwargs["request_negative_prompt"]
            return self.provider, "openai"

        @staticmethod
        def resolve_request_timeout_seconds() -> int:
            return 10

        @staticmethod
        def resolve_model_request_timeout_seconds(model: str) -> int:
            return 10

    async def _run_case(supports_negative: bool) -> tuple[_Router, str]:
        router = _Router(supports_negative)
        service = DrawService(
            ctx=types.SimpleNamespace(logger=_FakeLogger()),
            router=router,
            stream_service=None,
            moderation_service=None,
            task_store=None,
        )
        await service._run_image_request_attempt(
            attempt=ImageRequestAttempt(
                model="model",
                provider_name="openai",
                openai_compatibility_mode="auto",
            ),
            prompt="positive",
            task_id="task",
            task_type="draw",
            source_image_bytes_list=[],
            source_image_urls=[],
            matched_message_id="",
            request_negative_prompt="blurry",
        )
        return router, router.provider.prompts[-1]

    separate_router, separate_prompt = asyncio.run(_run_case(True))
    assert separate_router.received_negative == "blurry"
    assert separate_prompt == "positive"

    merged_router, merged_prompt = asyncio.run(_run_case(False))
    assert merged_router.received_negative == ""
    assert merged_prompt == "positive, Negative prompt: blurry"
    print("[OK] draw_service: 风格反向词按平台能力独立传递或合并")


def _load_drawpic_plugin_class():
    """使用轻量 SDK 桩导入插件入口，避免测试依赖完整 MaiBot 运行时。"""

    if "maibot_sdk" not in sys.modules:
        sdk_module = types.ModuleType("maibot_sdk")

        def _component_decorator(*args, **kwargs):
            del args, kwargs

            def _wrap(func):
                return func

            return _wrap

        class _MaiBotPlugin:
            pass

        sdk_module.CONFIG_RELOAD_SCOPE_SELF = "self"
        sdk_module.ON_BOT_CONFIG_RELOAD = "bot"
        sdk_module.ON_MODEL_CONFIG_RELOAD = "model"
        sdk_module.Command = _component_decorator
        sdk_module.HookHandler = _component_decorator
        sdk_module.MaiBotPlugin = _MaiBotPlugin
        sdk_module.Tool = _component_decorator
        sys.modules["maibot_sdk"] = sdk_module

        sdk_types_module = types.ModuleType("maibot_sdk.types")

        class _HookMode:
            OBSERVE = "observe"

        sdk_types_module.HookMode = _HookMode
        sys.modules["maibot_sdk.types"] = sdk_types_module

    import importlib

    return importlib.import_module(f"{_PKG_NAME}.plugin").DrawpicPlugin


def _build_context_test_plugin():
    """构造只覆盖 ctx 属性的测试插件实例。"""

    plugin_cls = _load_drawpic_plugin_class()

    class _ContextTestPlugin(plugin_cls):
        @property
        def ctx(self):
            return self._test_ctx

        @property
        def config(self):
            return self._test_config

    plugin = object.__new__(_ContextTestPlugin)
    plugin._closing = False
    plugin._test_ctx = types.SimpleNamespace(logger=_FakeLogger())
    plugin._test_config = types.SimpleNamespace(
        plugin=types.SimpleNamespace(enabled=True),
        general=GeneralConfig(
            failure_reason_enabled=True,
            permission_enabled=False,
            group_quota_enabled=False,
            group_quota_period="daily",
            group_default_quota=1,
            private_quota_enabled=False,
            private_quota_period="daily",
            private_default_quota=1,
            admin_user_ids=[],
        )
    )
    return plugin


def test_tool_runtime_context_prefers_host_user_id() -> None:
    """工具调用应优先使用主程序注入的 user_id，而不是 LLM 参数。"""

    plugin = _build_context_test_plugin()

    context = plugin._extract_invocation_context(
        kwargs={"stream_id": "stream-1", "group_id": "10000", "user_id": "12345", "platform": "qq"},
        llm_user_id="99999",
    )
    assert context["user_id"] == "12345", context
    assert context["group_id"] == "10000", context
    print("[OK] plugin: 工具上下文优先使用主程序注入 user_id")


def test_regular_draw_tool_forwards_negative_prompt() -> None:
    """普通 draw 工具应把本次反向提示词传入统一后台任务链路。"""

    plugin = _build_context_test_plugin()
    captured: dict[str, object] = {}

    async def _start_background_image_request(self, **kwargs):
        del self
        captured.update(kwargs)
        return {"success": True, "task_id": "task-1"}

    plugin._start_background_image_request = types.MethodType(
        _start_background_image_request,
        plugin,
    )
    result = asyncio.run(
        plugin.handle_draw(
            prompt="a cat",
            negative_prompt="blurry",
            user_id="12345",
            stream_id="stream-1",
            group_id="10000",
            platform="qq",
        )
    )
    assert result["success"] is True
    assert captured["prompt"] == "a cat"
    assert captured["request_negative_prompt"] == "blurry"
    print("[OK] plugin: 普通 draw 工具向统一后台任务传递反向提示词")


def test_failure_notice_is_direct_brief_and_configurable() -> None:
    """失败通知开启时直接发送并脱敏，关闭时仅保留内部结果。"""

    class _DirectStream:
        def __init__(self) -> None:
            self.messages: list[str] = []

        async def send_text_with_fallback(self, *, text: str, **kwargs) -> bool:
            del kwargs
            self.messages.append(text)
            return True

    plugin = _build_context_test_plugin()
    stream_service = _DirectStream()
    plugin._stream_service = stream_service
    asyncio.run(
        plugin._send_draw_failure_notice(
            reason="上游失败 Authorization: Bearer secret-token",
            stream_id="stream-1",
            task_id="task-1",
        )
    )
    assert stream_service.messages
    assert "绘图失败" in stream_service.messages[-1]
    assert "task-1" in stream_service.messages[-1]
    assert "原因：" in stream_service.messages[-1]
    assert "secret-token" not in stream_service.messages[-1]

    plugin._test_config.general.failure_reason_enabled = False
    previous_message_count = len(stream_service.messages)
    send_result = asyncio.run(
        plugin._send_draw_failure_notice(
            reason="不应显示的错误",
            stream_id="stream-1",
        )
    )
    assert send_result is False
    assert len(stream_service.messages) == previous_message_count
    print("[OK] plugin: 失败通知开启时脱敏发送，关闭时不主动发送")


def test_novelai_artist_command_sets_session_preference() -> None:
    """NAI 画师子命令应保存完整标签串，并直接返回生效值。"""

    class _ArtistRouter:
        config = types.SimpleNamespace(
            novelai=types.SimpleNamespace(default_artist_tags="artist:default")
        )

        def resolve_novelai_artist_tags(self, artist_tags: str = "") -> str:
            return artist_tags.strip() or self.config.novelai.default_artist_tags

    plugin = _build_context_test_plugin()
    router = _ArtistRouter()
    stored_tags: list[str] = []
    replies: list[str] = []

    def _require_router(self):
        del self
        return router

    def _set_session_preference(self, *args, **kwargs):
        del self, args
        artist_tags = kwargs["novelai_artist_tags"]
        stored_tags.append(artist_tags)
        return {"novelai_artist_tags": artist_tags}

    async def _send_command_reply(self, **kwargs):
        del self
        replies.append(kwargs["body"])
        return True

    plugin._require_router = types.MethodType(_require_router, plugin)
    plugin._set_session_preference = types.MethodType(_set_session_preference, plugin)
    plugin._send_command_reply = types.MethodType(_send_command_reply, plugin)
    result = asyncio.run(
        plugin._handle_novelai_command(
            rest_payload="画师 artist:example_one, artist:example_two",
            message={},
            session_preference={
                "model": "",
                "openai_compatibility_mode": "",
                "novelai_mode": "",
                "novelai_artist_tags": "",
            },
            stream_id="stream-1",
            user_id="user-1",
            group_id="group-1",
            platform="qq",
        )
    )
    assert result[0] is True
    assert stored_tags == ["artist:example_one, artist:example_two"]
    assert "artist:example_one, artist:example_two" in replies[-1]
    print("[OK] plugin: /绘图 nai 画师 保存会话级画师标签")


def test_tool_runtime_context_reads_generic_message_info() -> None:
    """工具调用可从通用 message_info.user_info 读取发起用户。"""

    plugin = _build_context_test_plugin()

    message = {
        "session_id": "stream-2",
        "platform": "qq",
        "message_info": {
            "user_info": {"user_id": "23456"},
            "group_info": {"group_id": "10000"},
        },
    }
    context = plugin._extract_invocation_context(kwargs={"message": message}, llm_user_id="99999")
    assert context["stream_id"] == "stream-2", context
    assert context["user_id"] == "23456", context
    assert context["group_id"] == "10000", context
    print("[OK] plugin: 工具上下文可读取通用 message_info.user_info")


def test_tool_runtime_context_accepts_qq_official_openids() -> None:
    """QQ 官方 member_openid 与 group_openid 应作为合法运行时身份保留。"""

    plugin = _build_context_test_plugin()
    user_openid = "41B8E83007B26E6011F3243A5D8ECB3A"
    group_openid = "FAE50782C3464EBBCC519DF38F294422"

    context = plugin._extract_invocation_context(
        kwargs={
            "stream_id": "official-stream",
            "group_id": group_openid,
            "user_id": user_openid,
            "platform": "qq",
        }
    )

    assert context["user_id"] == user_openid
    assert context["group_id"] == group_openid
    assert plugin.ctx.logger.warnings == []
    assert ChatStreamService._is_usable_private_target_id(user_openid, "qq") is True
    print("[OK] plugin: 兼容 QQ 官方 OpenID 运行上下文")


def test_tool_runtime_context_uses_llm_user_id_only_as_compat_fallback() -> None:
    """缺少主程序 user_id 时，旧版 LLM 参数仍可作为兼容兜底。"""

    plugin = _build_context_test_plugin()
    logger = plugin.ctx.logger

    context = plugin._extract_invocation_context(
        kwargs={"stream_id": "stream-3", "group_id": "10000", "platform": "qq"},
        llm_user_id="34567",
    )
    assert context["user_id"] == "34567", context
    assert logger.warnings, "使用 LLM user_id 兜底时应记录 warning"

    invalid_context = plugin._extract_invocation_context(
        kwargs={"stream_id": "stream-4", "group_id": "10000", "platform": "qq"},
        llm_user_id="10000",
    )
    assert invalid_context["user_id"] == "", invalid_context
    print("[OK] plugin: LLM user_id 仅作兼容兜底且保持 QQ 校验")


def test_quota_disabled_does_not_require_user_id() -> None:
    """额度关闭时，绘图工具不应强制要求 user_id。"""

    plugin = _build_context_test_plugin()
    plugin._test_config = types.SimpleNamespace(
        general=types.SimpleNamespace(
            group_quota_enabled=False,
            group_quota_period="daily",
            group_default_quota=1,
            private_quota_enabled=False,
            private_quota_period="daily",
            private_default_quota=1,
            admin_user_ids=[],
        )
    )
    plugin._usage_store = UserQuotaStore(path=Path("unused"), logger=plugin.ctx.logger)

    success, message, quota_key = plugin._check_draw_quota("", "10000", "stream-1")
    assert success is True
    assert "未启用" in message
    assert quota_key == ""
    context = plugin._extract_runtime_context(
        kwargs={
            "stream_id": "stream-1",
            "user_id": "不是有效用户身份",
            "group_id": "10000",
            "platform": "qq",
        }
    )
    assert context["user_id"] == ""
    assert plugin.ctx.logger.warnings == []
    print("[OK] plugin: 额度关闭时不强制要求 user_id")


def test_quota_reservation_is_atomic_and_refundable() -> None:
    """绘图额度在任务受理时预留，失败时可退回。"""

    with tempfile.TemporaryDirectory() as tmp:
        plugin = _build_context_test_plugin()
        plugin._test_config = types.SimpleNamespace(
            general=types.SimpleNamespace(
                group_quota_enabled=True,
                group_quota_period="daily",
                group_default_quota=1,
                private_quota_enabled=True,
                private_quota_period="daily",
                private_default_quota=1,
                admin_user_ids=[],
            )
        )
        plugin._usage_store = UserQuotaStore(path=Path(tmp) / "quotas.json", logger=plugin.ctx.logger)

        # group_id 非空 → 群聊，额度键为 qq:group:10000
        success, message, quota_key = plugin._reserve_draw_quota("12345", "10000", "stream-1")
        assert success is True, message
        assert quota_key == "qq:group:10000"
        assert plugin._usage_store.get_remaining("qq:group:10000", period="daily", default_quota=1) == 0

        # 第二个并发任务无法穿透最后一次额度
        second_success, _, second_quota_key = plugin._reserve_draw_quota("12345", "10000", "stream-2")
        assert second_success is False
        assert second_quota_key == ""

        # 失败任务退回预留额度
        plugin._refund_draw_quota(quota_key, "10000", "stream-1", "task-1")
        assert plugin._usage_store.get_remaining("qq:group:10000", period="daily", default_quota=1) == 1
    print("[OK] plugin: 绘图额度预留与失败返还")


def test_task_store_update_task_model_provider() -> None:
    """任务状态可记录实际成功的模型与平台。"""
    with tempfile.TemporaryDirectory() as tmp:
        store = DrawTaskStore(path=Path(tmp) / "tasks.json", logger=_FakeLogger())
        store.load()
        record = store.create_task(
            session_key="qq:group:1",
            stream_id="s1",
            task_type="draw",
            prompt="hello",
            model="primary-model",
            provider="openai",
            message="pending",
        )
        updated = store.update_task(
            record.task_id,
            status="completed",
            message="ok",
            sent_count=1,
            model="fallback-model",
            provider="aliyun",
        )
        assert updated is not None
        assert updated.model == "fallback-model"
        assert updated.provider == "aliyun"
        assert updated.sent_count == 1
    print("[OK] task_store: update_task 可更新实际模型与平台")


def test_task_store_limits_history_and_omits_prompt() -> None:
    """任务存储限制历史数量且不持久化用户提示词。"""

    with tempfile.TemporaryDirectory() as tmp:
        store = DrawTaskStore(path=Path(tmp) / "tasks.json", logger=_FakeLogger())
        store.MAX_TASK_RECORDS = 3
        task_ids = []
        for index in range(4):
            record = store.create_task(
                session_key=f"qq:group:{index}",
                stream_id=f"stream-{index}",
                task_type="draw",
                prompt=f"private prompt {index}",
                model="model",
                provider="openai",
                message="pending",
            )
            task_ids.append(record.task_id)
            assert record.prompt == ""
            # 历史淘汰只针对已结束记录，活动任务不能被新提交挤掉。
            store.update_task(record.task_id, status="completed", message="done")
        assert store.get_task_count() == 3
        assert store.get_task(task_ids[0]) is None
    print("[OK] task_store: 历史数量和提示词持久化受限")


def main() -> None:
    test_image_utils_detect_mime_type()
    test_provider_response_size_limit_applies_to_json()
    test_openai_base_url_preserves_versioned_api_root()
    test_novelai_v5_payload_uses_v5_parameters()
    test_novelai_v4_and_v3_payloads_use_supported_parameters()
    test_novelai_quality_tags_follow_model_family()
    test_novelai_sampler_compatibility_is_model_specific()
    test_novelai_custom_gateway_keeps_legacy_parameters()
    test_novelai_defaults_include_v5_models()
    test_novelai_mode_and_prompt_merging()
    test_style_prompt_templates_are_platform_independent()
    test_style_descriptions_are_structured_and_backward_compatible()
    test_draw_styles_tool_returns_description_details()
    test_style_description_reply_uses_muted_smaller_text()
    test_novelai_v3_mode_switches_effective_model()
    test_regular_novelai_route_uses_session_settings_and_prompts()
    test_novelai_mode_is_persisted_per_session()
    test_task_store_update_missing_task_returns_none()
    test_task_store_normal_flow_still_works()
    test_background_tasks_are_concurrent_and_user_isolated()
    test_moderation_parse_review_response_robust()
    test_source_image_cache_ttl()
    test_extract_source_images_preserves_adapter_url()
    test_extract_source_images_supports_url_shapes_and_deduplicates()
    test_source_image_cache_preserves_url_and_compatibility_view()
    test_command_source_image_inputs_keep_url()
    test_image_lookup_candidates_stay_in_current_streams()
    test_image_delivery_exception_preserves_partial_without_resend()
    test_unconfirmed_image_delivery_is_not_retried()
    test_provider_router_openai_routes_cache()
    test_provider_router_fallback_model_resolution()
    test_style_negative_prompt_routing()
    test_tool_runtime_context_prefers_host_user_id()
    test_regular_draw_tool_forwards_negative_prompt()
    test_failure_notice_is_direct_brief_and_configurable()
    test_novelai_artist_command_sets_session_preference()
    test_tool_runtime_context_reads_generic_message_info()
    test_tool_runtime_context_accepts_qq_official_openids()
    test_tool_runtime_context_uses_llm_user_id_only_as_compat_fallback()
    test_quota_disabled_does_not_require_user_id()
    test_quota_reservation_is_atomic_and_refundable()
    test_task_store_update_task_model_provider()
    test_task_store_limits_history_and_omits_prompt()
    print("\n[ALL PASS] 所有测试通过")


if __name__ == "__main__":
    main()
