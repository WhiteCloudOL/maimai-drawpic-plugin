"""OpenAI / New API 兼容模式与聊天绘图请求定义。"""

from typing import Any, Dict, List, Literal, Optional
from unicodedata import normalize
from urllib.parse import urlsplit
import re


OpenAICompatibilityMode = Literal["auto", "images_api", "chat_completions", "rinkoai"]
OPENAI_COMPATIBILITY_MODES = {"auto", "images_api", "chat_completions", "rinkoai"}
GPT_IMAGE_EDGE_LIMIT = 3840
GPT_IMAGE_MIN_PIXELS = 655_360
GPT_IMAGE_MAX_PIXELS = 8_294_400
_RETIRED_MODELS = {
    "gpt-image-1", "gpt-image-1-mini", "gpt-image-1.5", "gpt-image-1.5-2025-12-16",
    "chatgpt-image-latest", "dall-e-2", "dall-e-3",
}


def is_openai_host(base_url: str) -> bool:
    """官方服务和按地区隔离的服务共用 Images 协议。"""
    host = urlsplit(base_url.strip()).hostname or ""
    return host == "api.openai.com" or host.endswith(".api.openai.com")


def openai_image_capability_error(model: str, base_url: str) -> str:
    """官方下线的 ID 仍可由第三方网关用于模型路由。"""
    if is_openai_host(base_url) and model.strip().lower() in _RETIRED_MODELS:
        return f"OpenAI 已下线 {model}，请选择 gpt-image-2.6-flare 或其他可用模型"
    return ""


def validate_official_gpt_image_parameters(model: str, payload: Dict[str, Any]) -> None:
    """只对 OpenAI 官方服务执行公开的栅格图像参数限制。"""

    normalized = model.strip().lower()
    if not 1 <= payload["n"] <= 10:
        raise ValueError("OpenAI Images 单次最多生成 10 张图片")
    if not payload["prompt"].strip():
        raise ValueError("OpenAI 图片提示词不能为空")
    if len(payload["prompt"]) > 32_000:
        raise ValueError("OpenAI 图片提示词最长 32000 个字符")
    if payload.get("output_format", "png") not in ("png", "webp", "jpeg"):
        raise ValueError("OpenAI 图片输出仅支持 png、webp 或 jpeg")
    if payload.get("moderation", "auto") not in ("auto", "low"):
        raise ValueError("OpenAI 审核强度仅支持 auto 或 low")
    if payload.get("complexity", "medium") not in ("low", "medium", "high"):
        raise ValueError("OpenAI 图片规划复杂度仅支持 low、medium 或 high")
    if payload.get("output_format") in ("webp", "jpeg") and "output_compression" in payload:
        level = payload["output_compression"]
        if not isinstance(level, int) or isinstance(level, bool) or not 0 <= level <= 100:
            raise ValueError("OpenAI 输出压缩级别须为 0～100 的整数")
    background = payload.get("background", "auto")
    if background not in ("auto", "opaque", "transparent"):
        raise ValueError("OpenAI 背景仅支持 auto、opaque 或 transparent")
    if not normalized.startswith("gpt-image-2"):
        return
    qualities = ("auto", "low", "medium", "high")
    if normalized.startswith(("gpt-image-2.5-", "gpt-image-2.6-")):
        qualities += ("xhigh", "max")
    if payload.get("quality", "auto") not in qualities:
        raise ValueError(f"{model} 图片质量仅支持 {'、'.join(qualities)}")
    size = payload.get("size", "auto")
    if size == "auto":
        return
    match = re.fullmatch(r"([1-9][0-9]{0,3})x([1-9][0-9]{0,3})", str(size))
    if not match:
        raise ValueError("OpenAI 图片尺寸请填写 auto 或宽x高，例如 1024x1024")
    width, height = map(int, match.groups())
    if (
        width % 16 or height % 16 or max(width, height) > GPT_IMAGE_EDGE_LIMIT
        or max(width, height) > 3 * min(width, height)
        or not GPT_IMAGE_MIN_PIXELS <= width * height <= GPT_IMAGE_MAX_PIXELS
    ):
        raise ValueError(
            f"{model} 宽高须为 16 的倍数，长边最多 3840 像素，宽高比 1:3～3:1，总像素 655360～8294400"
        )


def normalize_openai_mode(mode: str) -> str:
    """删除的 NovelAI Images 模式迁移到 RinkoAI，聊天模式独立保留。"""

    normalized = mode.strip().lower()
    if normalized in {"novelai_images_api", "rinkoai兼容", "rinkoai 兼容"}:
        return "rinkoai"
    return normalized


def image_option_name(key: str) -> str:
    """兼容网关会把大小写、下划线和数组写法不同的参数视为同一字段。"""

    return re.sub(r"[\s_\-\[\]]", "", normalize("NFKC", key).casefold())


def openai_extensions(extra: Dict[str, Any], *, chat: bool = False) -> Dict[str, Any]:
    """任务、参考图、返回张数和流式开关由插件设置，保留其他网关扩展。"""

    managed = {"model", "prompt", "messages", "contents", "image", "images", "imageurl", "inputimage", "n", "stream"}
    if not chat:
        managed.update({"responseformat", "partialimages"})

    def keep(key: str, value: Any) -> bool:
        name = image_option_name(key)
        if name == "stream" and value and not chat:
            raise ValueError("插件当前不支持流式图片响应，请移除 stream=true")
        return name not in managed

    result = {}
    for key, value in extra.items():
        if not keep(key, value):
            continue
        if image_option_name(key) == "extrabody" and isinstance(value, dict):
            value = {k: v for k, v in value.items() if keep(k, v)}
            if not value:
                continue
        result[key] = value
    return result


def uses_newapi_image_chat(model: str) -> bool:
    """New API 的 Gemini 图片模型自动走聊天协议，其他模型保持 Images API。"""

    normalized = model.strip().lower()
    family = normalized.rsplit("/", 1)[-1]
    return family.startswith("gemini-") and ("image" in family or "nano-banana" in family)


def select_auto_modes(model: str, endpoint_types: Optional[List[str]]) -> List[str]:
    """优先使用 New API 模型元数据；缺少元数据时按已知模型系列排序。"""

    modes = ["chat_completions", "images_api"] if uses_newapi_image_chat(model) else ["images_api", "chat_completions"]
    if endpoint_types:
        supported = {item.strip().lower() for item in endpoint_types}
        modes = [
            mode for mode in modes if ("openai" if mode == "chat_completions" else "image-generation") in supported
        ]
        if not modes:
            raise ValueError(
                f"模型 {model} 公布的端点不支持 Images API 或 Chat Completion；请切换模型或使用对应原生平台配置"
            )
    return modes


def is_endpoint_unsupported(status: int, code: str, message: str) -> bool:
    """仅确定的路由错误允许切换端点，模型/鉴权/配额错误不能重试。"""

    normalized_code = code.strip().lower()
    if normalized_code in {"unsupported_endpoint", "route_not_found", "method_not_allowed", "not_implemented"}:
        return status in {400, 404, 405, 501}
    if normalized_code:
        return False
    normalized_message = message.strip().lower()
    if "model" in normalized_message or "模型" in normalized_message:
        return False
    if status in {405, 501}:
        return normalized_message in {
            "", "method not allowed", "405 method not allowed", "not implemented", "501 not implemented",
        }
    return status == 404 and (
        normalized_message == "404 page not found"
        or "route not found" in normalized_message
        or "cannot post /" in normalized_message
    )


def build_newapi_chat_payload(
    prompt: str,
    model: str,
    n: int,
    extra_parameters: Dict[str, Any],
    source_image_data_urls: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """使用 New API 的标准 OpenAI 消息协议，不混发 Gemini 原生字段。"""

    content: Any = prompt
    if source_image_data_urls:
        parts: List[Dict[str, Any]] = [{"type": "text", "text": prompt}]
        parts.extend({"type": "image_url", "image_url": {"url": url}} for url in source_image_data_urls)
        content = parts
    payload = openai_extensions(extra_parameters, chat=True)
    payload.update(
        {
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "stream": False,
        }
    )
    if n > 1:
        payload["n"] = n
    return payload
