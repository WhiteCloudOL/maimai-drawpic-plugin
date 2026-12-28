"""Agnes 图片请求参数；图生图与文生图共用生成端点。"""

from copy import deepcopy
from typing import Any, Dict, List, Optional
import re

from .openai_profiles import image_option_name


DEFAULT_AGNES_BASE_URL = "https://apihub.agnes-ai.com/v1"
_TIERS = {"1K", "2K", "3K", "4K"}
_TIERED_MODELS = {"agnes-image-2.1-flash", "agnes-image-2.5-flash"}


def build_agnes_payload(
    prompt: str,
    model: str,
    *,
    size: str,
    ratio: str,
    response_format: str,
    extra_parameters: Dict[str, Any],
    images: Optional[List[str]] = None,
    n: int = 1,
) -> Dict[str, Any]:
    """保留扩展参数，但禁止其改写任务身份、源图与平台专用输出字段。"""
    if n != 1:
        raise ValueError("Agnes 当前每次请求生成 1 张图片")
    reserved = {
        "model", "prompt", "image", "images", "imageurl", "size", "ratio", "responseformat",
        "returnbase64", "n", "tags", "extrabody",
    }
    if any(key != "extra_body" and image_option_name(key) in reserved for key in extra_parameters):
        raise ValueError("Agnes 额外参数不能覆盖模型、提示词、源图、尺寸或响应格式；请使用对应表单字段")
    payload = deepcopy(extra_parameters)
    body = payload.setdefault("extra_body", {})
    if not isinstance(body, dict):
        raise ValueError("Agnes 的 extra_body 必须是 JSON 对象")
    if any(image_option_name(key) in reserved for key in body):
        raise ValueError("Agnes 的 extra_body 不能覆盖任务、尺寸或响应格式")
    if any(image_option_name(key) == "stream" and value for obj in (payload, body) for key, value in obj.items()):
        raise ValueError("Agnes 图片接口不支持流式结果")
    if response_format not in {"b64_json", "url"}:
        raise ValueError("Agnes 响应格式仅支持 b64_json 或 url")
    # 官方 Base64 文生图使用顶层布尔开关。编辑和 URL 输出使用嵌套字段。
    if images is None and response_format == "b64_json":
        payload["return_base64"] = True
        if not body:
            payload.pop("extra_body")
    else:
        body["response_format"] = response_format
    if images is not None:
        if not images:
            raise ValueError("Agnes 图生图需要至少一张参考图片")
        body["image"] = images
    # 2.0 仅支持像素尺寸。2.1 和 2.5 使用像素尺寸时不再混发可能冲突的比例。
    size = size.strip()
    if model in _TIERED_MODELS or model == "agnes-image-2.0-flash":
        if size.upper() in _TIERS:
            if model == "agnes-image-2.0-flash":
                raise ValueError("Agnes Image 2.0 请填写像素尺寸，例如 1024x1024，或设置该模型的尺寸覆盖")
            size = size.upper()
        else:
            size = re.sub(r"\s*[xX*×]\s*", "x", size)
            if not re.fullmatch(r"[1-9][0-9]*x[1-9][0-9]*", size):
                raise ValueError("Agnes 图片尺寸无效，请填写像素尺寸，例如 1024x1024")
    payload.update(model=model, prompt=prompt, size=size)
    if size in _TIERS or (model not in _TIERED_MODELS and model != "agnes-image-2.0-flash"):
        payload["ratio"] = ratio
    return payload
