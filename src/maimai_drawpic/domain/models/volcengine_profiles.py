"""火山方舟 Seedream 公共型号、分辨率和编辑能力。"""

from typing import Any, Dict, Literal
from urllib.parse import urlsplit
import re


VolcengineModelFamily = Literal[
    "seedream_5_5", "seedream_5_pro", "seedream_5_flash", "seedream_5_lite",
    "seedream_4_5", "seedream_4_0", "legacy_3", "unknown",
]
EDIT_FAMILIES = frozenset({"seedream_5_5", "seedream_5_pro", "seedream_5_flash"})
_PIXEL_LIMITS = {
    "seedream_5_5": 2880 * 2880,
    "seedream_5_pro": 4_624_220,
    "seedream_5_flash": 4_624_220,
    "seedream_4_0": 4096 * 4096,
}
_RETIRED_MODELS = frozenset({
    "doubao-seedream-5-0-lite-260128", "doubao-seedream-5-0-260128", "doubao-seedream-4-5-251128",
    "doubao-seededit-3-0-i2i-250628", "doubao-seedream-5.0-lite",
})


def volcengine_model_availability_error(model: str, base_url: str, endpoint_override: str = "") -> str:
    """仅拦截北京方舟明确关停的标准模型，保留私有地址和自动迁移的版本。"""

    if model.strip().casefold() not in _RETIRED_MODELS:
        return ""
    try:
        override = urlsplit(endpoint_override.strip())
        hostname = override.hostname if override.scheme else urlsplit(base_url.strip()).hostname
    except ValueError:
        return "请检查火山引擎的接口地址"
    if hostname and hostname.rstrip(".") == "ark.cn-beijing.volces.com":
        return f"火山方舟已下线 {model}，请在绘图平台中选择可用的 Seedream 模型"
    return ""


def resolve_model_family(model: str) -> VolcengineModelFamily:
    """按官方模型 ID 识别参数能力；Endpoint ID 保持可配置透传。"""

    # Agent Plan 使用 5.0-pro、5.0-flash 和 5.5，按量服务使用带日期的 5-0、5-5。
    # 仅在识别能力时归一化版本号，提交时仍发送用户配置的原始模型名。
    name = re.sub(r"seedream-([45])\.([05])(?=-|$)", r"seedream-\1-\2", model.strip().casefold())
    if "seedream-5-5" in name:
        return "seedream_5_5"
    if "seedream-5-0-pro" in name:
        return "seedream_5_pro"
    if "seedream-5-0-flash" in name:
        return "seedream_5_flash"
    if "seedream-5-0" in name:
        return "seedream_5_lite"
    if "seedream-4-5" in name:
        return "seedream_4_5"
    if "seedream-4-0" in name:
        return "seedream_4_0"
    if "seedream-3-0-t2i" in name or "seededit-3-0-i2i" in name:
        return "legacy_3"
    return "unknown"


def max_reference_images(family: VolcengineModelFamily) -> int | None:
    if family == "legacy_3":
        return 1
    if family in EDIT_FAMILIES:
        return 10
    if family in {"seedream_5_lite", "seedream_4_5", "seedream_4_0"}:
        return 14
    return None


def validate_size(payload: Dict[str, Any], family: VolcengineModelFamily) -> None:
    """分辨率档位与自定义总像素是两套独立规则。拆层时只接受档位或 auto。"""

    if family not in _PIXEL_LIMITS or "size" not in payload:
        return
    size = str(payload["size"]).strip()
    levels = ("1K", "2K", "4K") if family == "seedream_4_0" else ("1K", "1.5K", "2K")
    if size.upper() in levels:
        payload["size"] = size.upper()
        return
    if payload.get("layer_decomposition"):
        if size.casefold() == "auto":
            payload["size"] = "auto"
            return
        raise ValueError("火山引擎图层拆分的分辨率仅支持 auto、1K、1.5K 或 2K")
    match = re.fullmatch(r"([1-9]\d{0,4})\s*[xX*×]\s*([1-9]\d{0,4})", size)
    if not match:
        raise ValueError(f"当前火山引擎模型的分辨率请填写 {'、'.join(levels)} 或宽x高")
    width, height = map(int, match.groups())
    limit = _PIXEL_LIMITS[family]
    if not 921_600 <= width * height <= limit or max(width, height) > 16 * min(width, height):
        raise ValueError(f"当前火山引擎模型输出总像素须在 921600～{limit} 之间，宽高比为 1:16～16:1")
    payload["size"] = f"{width}x{height}"


def validate_advanced_edit(
    payload: Dict[str, Any], family: VolcengineModelFamily, source_count: int, *, result_limit: int
) -> None:
    """图层拆分和透明通道不可同时使用。5.5 可指定包含底图的最大输出数。"""

    if "layer_decomposition" in payload and type(payload["layer_decomposition"]) is not bool:
        raise ValueError("火山引擎图层拆分开关必须填写 true 或 false")
    if payload.get("layer_decomposition"):
        if source_count != 1:
            raise ValueError("火山引擎图层拆分仅支持输入一张图片")
        if "background" in payload:
            raise ValueError("火山引擎图层拆分不能同时设置背景模式，请将背景模式留空")
        if family == "seedream_5_5":
            options = payload.get("layer_decomposition_options", {})
            if not isinstance(options, dict):
                raise ValueError("火山引擎图层拆分参数必须是 JSON 对象")
            count = options.get("max_images", result_limit)
            if type(count) is not int or not 2 <= count <= result_limit:
                raise ValueError(f"火山引擎图层拆分最多输出 {result_limit} 张，含底图至少 2 张")
            payload["layer_decomposition_options"] = {**options, "max_images": count}
        elif family != "unknown":
            payload.pop("layer_decomposition_options", None)
    else:
        payload.pop("layer_decomposition_options", None)

    background = payload.get("background")
    if background == "transparent":
        if payload.get("output_format") == "jpeg":
            raise ValueError("火山引擎透明背景模式不能与 jpeg 输出格式同时使用")
        if family != "seedream_5_5" and source_count != 1:
            raise ValueError("火山引擎透明背景模式仅支持输入一张图片")
        # 5.0 默认输出 jpeg，不指定格式会与透明背景冲突。
        payload.setdefault("output_format", "png")
    elif background not in (None, "opaque") and family in EDIT_FAMILIES:
        if family != "seedream_5_5" or background != "auto":
            raise ValueError("当前火山引擎模型不支持此背景模式")


def validate_output_options(payload: Dict[str, Any], family: VolcengineModelFamily) -> None:
    """检查扩展参数覆盖后的协议字段，不限制自定义 Endpoint 的独立参数。"""

    if family == "unknown":
        return
    if payload.get("response_format", "url") not in ("url", "b64_json"):
        raise ValueError("火山引擎响应格式仅支持 url 或 b64_json")
    if "output_format" in payload and payload["output_format"] not in ("png", "jpeg"):
        raise ValueError("火山引擎图片格式仅支持 png 或 jpeg")
    if type(payload.get("watermark", True)) is not bool:
        raise ValueError("火山引擎水印开关必须填写 true 或 false")
    if payload.get("sequential_image_generation", "disabled") not in ("auto", "disabled"):
        raise ValueError("火山引擎组图模式仅支持 auto 或 disabled")
    optimize = payload.get("optimize_prompt_options", {})
    if not isinstance(optimize, dict) or optimize.get("mode", "standard") not in ("standard", "fast"):
        raise ValueError("火山引擎提示词优化模式仅支持 standard 或 fast")
    identifier = payload.get("safety_identifier")
    if identifier is not None and (not isinstance(identifier, str) or not identifier.isascii() or len(identifier) > 64):
        raise ValueError("火山引擎终端用户标识应为不超过 64 个字符的英文字符串")
