"""阿里云百炼图像模型能力注册与请求参数构造。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Literal
from urllib.parse import urlsplit

from .aliyun_sizes import normalize_aliyun_size


AliyunModelFamily = Literal["qwen", "zimage", "kling", "vidu", "legacy"]
AliyunImageInputMode = Literal["auto", "base64", "url"]
AliyunTaskType = Literal["draw", "edit_image"]

DEFAULT_ALIYUN_MODELS: tuple[str, ...] = (
    "qwen-image-3.0-pro",
    "qwen-image-3.0",
)

# 2026-10-10 百炼停服清单。只匹配已公告的完整 ID，不限制私有兼容服务的别名。
_RETIRED_QWEN_IMAGES = frozenset({
    "qwen-image", "qwen-image-edit", "qwen-image-edit-max", "qwen-image-edit-max-2026-01-16",
    "qwen-image-edit-plus", "qwen-image-edit-plus-2025-10-30", "qwen-image-edit-plus-2025-12-15",
    "qwen-image-max", "qwen-image-max-2025-12-30", "qwen-image-plus", "qwen-image-plus-2026-01-09",
})


def aliyun_model_availability_error(model: str, base_url: str) -> str:
    """官方停服后保留已有设置，由用户选择替代型号。"""

    if model.strip().casefold() not in _RETIRED_QWEN_IMAGES:
        return ""
    try:
        hostname = urlsplit(base_url.strip()).hostname
    except ValueError:
        return "请检查百炼的接口地址"
    if hostname and (
        hostname.rstrip(".") in {
            "dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com", "dashscope-us.aliyuncs.com",
            "cn-hongkong.dashscope.aliyuncs.com",
        } or hostname.rstrip(".").endswith(".maas.aliyuncs.com")
    ):
        return f"百炼已下线 {model}，请在绘图平台中选择可用的千问图像模型"
    return ""


@dataclass(frozen=True, slots=True)
class AliyunModelProfile:
    """单个阿里云模型的任务与协议能力。"""

    model: str
    family: AliyunModelFamily
    supports_draw: bool
    supports_edit: bool
    max_input_images: int
    max_output_images: int
    is_async: bool
    supported_input_modes: frozenset[str]


@dataclass(frozen=True, slots=True)
class AliyunRequestOptions:
    """构造阿里云请求参数所需的已校验配置。"""

    default_size: str
    model_size_overrides: dict[str, str]
    negative_prompt: str
    prompt_extend: bool
    qwen_prompt_extend_mode: str
    qwen_enable_thinking: bool
    zimage_prompt_extend: bool
    seed: int
    watermark: bool
    max_images: int
    kling_aspect_ratio: str
    kling_resolution: str
    kling_result_type: str
    kling_series_amount: int
    qwen_extra_parameters: dict[str, Any]
    zimage_extra_parameters: dict[str, Any]
    kling_extra_parameters: dict[str, Any]
    vidu_extra_parameters: dict[str, Any]
    legacy_extra_parameters: dict[str, Any]


def _profile(
    model: str,
    family: AliyunModelFamily,
    supports_draw: bool,
    supports_edit: bool,
    max_input_images: int,
    max_output_images: int,
    is_async: bool,
    supported_input_modes: frozenset[str],
) -> AliyunModelProfile:
    return AliyunModelProfile(
        model=model,
        family=family,
        supports_draw=supports_draw,
        supports_edit=supports_edit,
        max_input_images=max_input_images,
        max_output_images=max_output_images,
        is_async=is_async,
        supported_input_modes=supported_input_modes,
    )


def resolve_aliyun_model_profile(model: str) -> AliyunModelProfile:
    """按模型 ID 识别能力，未知模型保持旧同步协议兼容。"""

    normalized_model = model.strip().lower()
    base64_or_url = frozenset({"base64", "url"})

    if normalized_model.startswith("qwen-image-2.1"):
        return _profile(model, "qwen", True, True, 10, 6, False, base64_or_url)
    if normalized_model.startswith(("qwen-image-3.0", "qwen-image-2.0")):
        return _profile(model, "qwen", True, True, 3, 6, False, base64_or_url)
    if normalized_model.startswith("qwen-image-edit"):
        max_outputs = 1 if normalized_model == "qwen-image-edit" else 6
        return _profile(model, "qwen", False, True, 3, max_outputs, False, base64_or_url)
    if normalized_model == "qwen-image" or normalized_model.startswith(("qwen-image-max", "qwen-image-plus")):
        return _profile(model, "qwen", True, False, 0, 1, False, base64_or_url)
    if normalized_model.startswith("z-image"):
        return _profile(model, "zimage", True, False, 0, 1, False, base64_or_url)
    if normalized_model == "kling/kling-v4-long-image-generation":
        # 长图使用独立的 skill 和图片用途协议，输出长边也可能超过插件预算。
        return _profile(model, "kling", False, False, 0, 0, True, frozenset())
    if normalized_model.startswith("kling/") and "image-generation" in normalized_model:
        supports_multi = "omni" in normalized_model or "kling-v4-" in normalized_model
        return _profile(
            model,
            "kling",
            True,
            True,
            10 if supports_multi else 1,
            9,
            True,
            frozenset({"url"}),
        )
    if normalized_model.startswith("vidu/") and "reference2image" in normalized_model:
        if normalized_model.startswith("vidu/vidu-i2.5-"):
            return _profile(model, "vidu", True, True, 16, 10, True, frozenset({"url"}))
        return _profile(model, "vidu", True, True, 14, 1, True, frozenset({"url"}))
    return _profile(model, "legacy", True, True, 8, 6, False, frozenset({"base64"}))


def supports_aliyun_negative_prompt(model: str) -> bool:
    """反向字段仅用于声明支持它的模型，不向可灵/Vidu/Z-Image 混传。"""

    profile = resolve_aliyun_model_profile(model)
    if profile.family == "legacy":
        return True
    if profile.family != "qwen":
        return False
    return not model.strip().lower().startswith("qwen-image-2.1")


def resolve_aliyun_image_input_mode(
    profile: AliyunModelProfile,
    configured_mode: str,
) -> str:
    """解析源图输入形式，并拒绝模型不支持的显式选择。"""

    normalized_mode = configured_mode.strip().lower()
    if normalized_mode not in {"auto", "base64", "url"}:
        raise ValueError(f"阿里云图片输入模式 {configured_mode!r} 无效，只能使用 auto、base64 或 url")
    if normalized_mode == "auto":
        return "base64" if "base64" in profile.supported_input_modes else "url"
    if normalized_mode not in profile.supported_input_modes:
        display_mode = "Base64" if normalized_mode == "base64" else "URL"
        raise ValueError(f"阿里云模型 {profile.model} 不支持 {display_mode} 图片输入")
    return normalized_mode


def validate_aliyun_task(
    model: str,
    task_type: str,
    image_count: int,
    configured_input_mode: str,
) -> str:
    """在发起付费请求前校验任务能力、图片数量和输入形式。"""

    profile = resolve_aliyun_model_profile(model)
    if task_type not in {"draw", "edit_image"}:
        raise ValueError(f"不支持的阿里云绘图任务类型：{task_type}")
    if task_type == "draw":
        if not profile.supports_draw:
            raise ValueError(f"阿里云模型 {model} 不支持文生图")
        if image_count != 0:
            raise ValueError("文生图任务不应包含源图片")
        # 文生图不传源图。平台的图生图传输选项不限制纯文本任务。
        return "auto"

    if not profile.supports_edit:
        raise ValueError(f"阿里云模型 {model} 不支持图生图")
    if image_count < 1:
        raise ValueError(f"阿里云模型 {model} 的图生图任务至少需要 1 张源图片")
    if image_count > profile.max_input_images:
        raise ValueError(f"阿里云模型 {model} 的图生图任务最多接收 {profile.max_input_images} 张源图片")
    return resolve_aliyun_image_input_mode(profile, configured_input_mode)


def _resolved_size(model: str, options: AliyunRequestOptions) -> str:
    return options.model_size_overrides.get(model, options.default_size)


def validate_aliyun_prompt(profile: AliyunModelProfile, prompt: str) -> None:
    """只检查平台明确规定的字符上限，按 token 计的建议长度交给模型处理。"""

    if not prompt.strip():
        raise ValueError("百炼绘图提示词不能为空")
    model = profile.model.casefold()
    if profile.family == "kling":
        if "kling-v4-" in model:
            ascii_count = sum(char.isascii() for char in prompt)
            if ascii_count * 21 + (len(prompt) - ascii_count) * 50 > 50_000 * 21:
                raise ValueError("可灵 V4 提示词过长，英文最多 50000 字符，其他语言最多 21000 字符，混排按比例计算")
        elif len(prompt) > 2500:
            raise ValueError("可灵 V3 提示词最多 2500 个字符")
    elif profile.family == "vidu":
        limit = 32_000 if model.startswith("vidu/vidu-i2.5-") else 5000
        if len(prompt) > limit:
            raise ValueError(f"Vidu 提示词最多 {limit} 个字符")


def _validated_count(n: int, maximum: int) -> int:
    if type(n) is not int or n < 1:
        raise ValueError("生成图片数量必须大于 0")
    return min(n, maximum)


def _build_qwen_parameters(
    model: str,
    task_type: str,
    n: int,
    options: AliyunRequestOptions,
    profile: AliyunModelProfile,
) -> dict[str, Any]:
    parameters: dict[str, Any] = {
        "n": _validated_count(n, min(options.max_images, profile.max_output_images)),
        "watermark": options.watermark,
    }
    if options.negative_prompt and supports_aliyun_negative_prompt(model):
        parameters["negative_prompt"] = options.negative_prompt
    if model.lower() != "qwen-image-edit":
        parameters["prompt_extend"] = options.prompt_extend
        if model.lower().startswith(("qwen-image-3.0", "qwen-image-2.1")):
            parameters["prompt_extend_mode"] = options.qwen_prompt_extend_mode
            parameters["enable_thinking"] = options.qwen_enable_thinking
        parameters["size"] = _resolved_size(model, options)
    parameters["seed"] = options.seed
    parameters.update(options.qwen_extra_parameters)
    if model.lower() == "qwen-image-edit":
        parameters.pop("prompt_extend", None)
        parameters.pop("size", None)
    if not parameters.get("prompt_extend") or not model.lower().startswith(("qwen-image-3.0", "qwen-image-2.1")):
        parameters.pop("prompt_extend_mode", None)
        parameters.pop("enable_thinking", None)
    elif task_type == "edit_image" and parameters.get("prompt_extend_mode") == "agent":
        raise ValueError("千问图生图不支持 agent 提示词改写模式，请使用 direct")
    elif parameters.get("prompt_extend_mode") not in ("agent", "direct"):
        raise ValueError("千问提示词改写模式须为 direct 或 agent")
    if not supports_aliyun_negative_prompt(model):
        parameters.pop("negative_prompt", None)
    return parameters


def _build_kling_parameters(
    model: str,
    n: int,
    options: AliyunRequestOptions,
    profile: AliyunModelProfile,
) -> dict[str, Any]:
    v4 = "kling-v4-" in model.lower()
    omni = "omni" in model.lower()
    parameters: Dict[str, Any] = {
        "n": _validated_count(n, min(options.max_images, profile.max_output_images)),
        "aspect_ratio": options.kling_aspect_ratio,
        "resolution": options.kling_resolution,
        "watermark": options.watermark,
        **options.kling_extra_parameters,
    }
    resolution = str(parameters["resolution"]).lower()
    if resolution == "auto":
        resolution = "2k" if v4 else "1k"
    valid_resolutions = {"2k", "4k"} if v4 else ({"1k", "2k", "4k"} if omni else {"1k", "2k"})
    if resolution not in valid_resolutions:
        raise ValueError(f"可灵模型 {model} 的分辨率请选择 {'、'.join(sorted(valid_resolutions))}")
    parameters["resolution"] = resolution
    ratios = {"16:9", "9:16", "1:1"}
    if v4:
        ratios.update({"auto", "2:3", "3:4", "4:3", "3:2", "21:9"})
    if str(parameters["aspect_ratio"]) not in ratios:
        raise ValueError(f"可灵模型 {model} 不支持所选宽高比")
    if v4 or omni:
        mode = parameters.setdefault("result_type", options.kling_result_type)
        if mode not in ("single", "series"):
            raise ValueError("可灵 result_type 只能为 single 或 series")
        if mode == "series":
            amount = parameters.setdefault("series_amount", options.kling_series_amount)
            maximum = 10 if v4 else 9
            if v4 and isinstance(amount, str) and amount.isdecimal():
                parameters["series_amount"] = amount = int(amount)
            if not (v4 and amount == "auto") and (type(amount) is not int or not 2 <= amount <= maximum):
                raise ValueError(f"可灵组图数量必须为 2 至 {maximum}")
            parameters.pop("n", None)
        else:
            parameters.pop("series_amount", None)
    else:
        parameters.pop("result_type", None)
        parameters.pop("series_amount", None)
    return parameters


def _build_vidu_parameters(
    model: str, task_type: str, n: int, options: AliyunRequestOptions, profile: AliyunModelProfile,
) -> Dict[str, Any]:
    """Vidu 共用一组扩展参数，档位和输出质量只发送给对应型号。"""

    parameters: Dict[str, Any] = {
        "size": _resolved_size(model, options),
        "n": _validated_count(n, min(options.max_images, profile.max_output_images)),
        "seed": options.seed,
        "watermark": options.watermark,
        **options.vidu_extra_parameters,
    }
    name = model.casefold()
    if name.startswith("vidu/viduq3.1-fast"):
        parameters.pop("seed", None)
    else:
        parameters.pop("resolution", None)
        parameters.pop("aspect_ratio", None)
    if not name.startswith("vidu/vidu-i2.5-"):
        for field in ("quality", "background", "output_format", "mask"):
            parameters.pop(field, None)
        return parameters

    for key, valid in (
        ("quality", ("auto", "lite", "std", "pro", "prime", "ultra")),
        ("background", ("auto", "opaque", "transparent")),
        ("output_format", ("png", "jpeg", "webp")),
    ):
        if key not in parameters:
            continue
        value = str(parameters[key]).strip().casefold()
        if value not in valid:
            raise ValueError(f"Vidu i2.5 的 {key} 请使用 {'、'.join(valid)}")
        parameters[key] = value
    if parameters.get("background") == "transparent" and parameters.get("output_format") == "jpeg":
        raise ValueError("Vidu i2.5 的透明背景请使用 PNG 或 WebP")
    if task_type != "edit_image":
        parameters.pop("mask", None)
    elif "mask" in parameters:
        mask = parameters["mask"]
        image = mask.get("image") if isinstance(mask, dict) else None
        if not isinstance(image, str):
            raise ValueError("Vidu i2.5 遮罩图需要 HTTP(S) 图片地址")
        url = urlsplit(image.strip())
        if url.scheme not in {"http", "https"} or not url.hostname or url.username is not None:
            raise ValueError("Vidu i2.5 遮罩图需要 HTTP(S) 图片地址")
        parameters["mask"] = {"image": image.strip()}
    return parameters


def build_aliyun_parameters(
    model: str,
    task_type: str,
    n: int,
    options: AliyunRequestOptions,
) -> dict[str, Any]:
    """构造仅属于当前模型族的请求参数。"""

    profile = resolve_aliyun_model_profile(model)
    if task_type not in {"draw", "edit_image"}:
        raise ValueError(f"不支持的阿里云绘图任务类型：{task_type}")
    if not profile.supports_draw and not profile.supports_edit:
        raise ValueError(f"当前不支持阿里云长图模型 {model}，请改用普通可灵图像模型")
    if options.max_images < 1:
        raise ValueError("阿里云 max_images 必须大于 0")

    parameters: Dict[str, Any]
    if profile.family == "qwen":
        parameters = _build_qwen_parameters(model, task_type, n, options, profile)
    elif profile.family == "zimage":
        parameters = {
            "size": _resolved_size(model, options),
            "prompt_extend": options.zimage_prompt_extend,
            "seed": options.seed,
            **options.zimage_extra_parameters,
        }
        parameters.pop("n", None)
    elif profile.family == "kling":
        parameters = _build_kling_parameters(model, n, options, profile)
    elif profile.family == "vidu":
        parameters = _build_vidu_parameters(model, task_type, n, options, profile)
    else:
        parameters = {
            "n": _validated_count(n, min(options.max_images, profile.max_output_images)),
            "watermark": options.watermark,
            "negative_prompt": options.negative_prompt,
            "prompt_extend": options.prompt_extend,
            "size": _resolved_size(model, options),
            "seed": options.seed,
            **options.legacy_extra_parameters,
        }
        return parameters

    if profile.family != "kling":
        normalize_aliyun_size(model, parameters)
    for field in ("watermark", "prompt_extend", "enable_thinking"):
        if field in parameters and type(parameters[field]) is not bool:
            raise ValueError(f"百炼 {field} 必须填写 true 或 false")
    if "n" in parameters:
        parameters["n"] = _validated_count(parameters["n"], min(options.max_images, profile.max_output_images))
    if "seed" in parameters and (type(parameters["seed"]) is not int or not 0 <= parameters["seed"] <= 2_147_483_647):
        raise ValueError("百炼随机种子须为 0～2147483647 的整数")
    if "response_format" in parameters:
        if profile.is_async:
            raise ValueError("百炼异步接口不支持 response_format，请移除此扩展参数")
        if parameters["response_format"] not in ("url", "b64_json"):
            raise ValueError("百炼 response_format 仅支持 url 或 b64_json")
    if parameters.get("response_format") == "b64_json" and not model.casefold().startswith(("qwen-image-2.1", "qwen-image-3.0")):
        raise ValueError("百炼 b64_json 返回格式仅支持千问 2.1 和 3.0 同步接口")
    return parameters
