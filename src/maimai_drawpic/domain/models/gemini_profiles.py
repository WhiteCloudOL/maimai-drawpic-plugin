"""Gemini 图片模型的公开输入及输出限制，网关可继续使用自己的别名。"""

from typing import Optional
from urllib.parse import urlsplit


GOOGLE_API_HOST = "generativelanguage.googleapis.com"
DEFAULT_GOOGLE_BASE_URL = f"https://{GOOGLE_API_HOST}"
DEFAULT_GOOGLE_MODELS = ("gemini-nano-banana-2.1", "gemini-3-pro-image", "gemini-nano-banana-3")
_STANDARD_RATIOS = {"1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9"}
_PANORAMIC_RATIOS = _STANDARD_RATIOS | {"1:4", "4:1", "1:8", "8:1"}
_STANDARD_SIZES = {"1K", "2K", "4K"}
_IMAGE_OPTIONS = {
    "gemini-2.5-flash-image": (set(), _STANDARD_RATIOS),
    "gemini-3-pro-image": (_STANDARD_SIZES, _STANDARD_RATIOS),
    "gemini-3.1-flash-image": (_STANDARD_SIZES | {"512"}, _PANORAMIC_RATIOS),
    "gemini-3.1-flash-lite-image": ({"1K"}, _PANORAMIC_RATIOS),
    "gemini-nano-banana-2.1": (_STANDARD_SIZES, _PANORAMIC_RATIOS),
    "gemini-nano-banana-3": (_STANDARD_SIZES, _PANORAMIC_RATIOS),
}
_RETIRED_MODELS = {
    "gemini-2.0-flash-preview-image-generation": "gemini-nano-banana-3",
    "gemini-2.5-flash-image-preview": "gemini-nano-banana-3",
    "gemini-3.1-flash-image-preview": "gemini-nano-banana-3",
    "gemini-3-pro-image-preview": "gemini-3-pro-image",
}


def google_image_capability_error(model: str, base_url: str = "") -> str:
    """兼容网关可能将预览名绑定到其他模型，官方下线日期只对直连服务生效。"""

    model_id = model.strip().lower().removeprefix("models/")
    if model_id.startswith("imagen-"):
        return "Google Gemini API 已下线 Imagen，请选择 Gemini 图片模型"
    if urlsplit(base_url.strip() or DEFAULT_GOOGLE_BASE_URL).hostname == GOOGLE_API_HOST:
        if model_id in _RETIRED_MODELS:
            return f"Google 已下线 {model_id}，请选择 {_RETIRED_MODELS[model_id]} 或其他可用模型"
    return ""


def validate_google_image_options(model: str, size: Optional[str], ratio: Optional[str]) -> None:
    """只校验可核实的模型参数，不提交插件无法接收的超大结果。"""

    model_id = model.strip().lower().removeprefix("models/")
    if model_id.startswith("gemini-2.5-") and size:
        raise ValueError("Gemini 2.5 图片模型不支持分辨率档位，请将 image_size 留空")
    if size == "8K" or (size == "4K" and ratio in {"1:8", "8:1"}):
        raise ValueError("该分辨率超出插件单图限制，请降低图片分辨率或调整宽高比")
    if model_id in _IMAGE_OPTIONS:
        sizes, ratios = _IMAGE_OPTIONS[model_id]
        if size and size not in sizes:
            raise ValueError(f"当前模型不支持 {size} 分辨率档位")
        if ratio and ratio not in ratios:
            raise ValueError(f"当前模型不支持 {ratio} 宽高比")
