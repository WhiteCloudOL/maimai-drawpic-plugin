"""硅基流动公开图片模型的输入能力和尺寸限制。"""

from typing import Any, Dict
import re


_SENSENOVA = "sensenova/sensenova-u1.6-8b-mot"
_MOSS = "openmoss-team/moss-image"
_RETIRED_IMAGES = frozenset({
    "black-forest-labs/flux.1-schnell", "pro/black-forest-labs/flux.1-schnell",
    "black-forest-labs/flux.1-dev", "black-forest-labs/flux.1-pro",
    "stabilityai/stable-diffusion-xl-base-1.0", "stabilityai/stable-diffusion-3-5-large",
    "stabilityai/stable-diffusion-3-5-large-turbo", "stabilityai/stable-diffusion-2-1",
    "deepseek-ai/janus-pro-7b",
})
_SIZES = {
    _SENSENOVA: {"2720x1536", "1536x2720", "2496x1664", "1664x2496", "2336x1760", "1760x2336", "2048x2048"},
    _MOSS: {"1024x1024", "832x1216", "1216x832", "896x1152", "1152x896", "768x1344", "1344x768", "1568x672"},
}


def siliconflow_capability_error(model: str, task_type: str) -> str:
    """仅限制已确认的型号，保留新模型按平台配置接入的能力。"""

    name = model.strip().casefold()
    if name in _RETIRED_IMAGES:
        return f"硅基流动已下线 {model}，请切换模型"
    if task_type == "draw" and name.startswith("qwen/qwen-image-edit"):
        return f"当前硅基流动模型 {model} 需要参考图片，请使用图生图"
    if task_type == "edit_image" and name in {"qwen/qwen-image", _MOSS}:
        return f"当前硅基流动模型 {model} 仅支持文生图，请切换到支持参考图片的模型"
    return ""


def max_reference_images(model: str) -> int:
    """官方图片输入上限，其他已接入模型按单图处理。"""

    name = model.strip().casefold()
    if name == _SENSENOVA:
        return 4
    return 3 if name == "qwen/qwen-image-edit-2509" else 1


def validate_siliconflow_payload(payload: Dict[str, Any]) -> None:
    """在真正提交前校验合并扩展参数后的有效值。"""

    model = payload["model"]
    name = model.strip().casefold()
    sizes = _SIZES.get(name)
    if sizes or name in {"kwai-kolors/kolors", "qwen/qwen-image"}:
        match = re.fullmatch(r"([1-9]\d{0,4})\s*[xX×*]\s*([1-9]\d{0,4})", str(payload.get("image_size", "")).strip())
        if not match:
            raise ValueError(f"硅基流动 {model} 需要指定宽x高格式的图片尺寸")
        payload["image_size"] = f"{match[1]}x{match[2]}"
    if sizes and str(payload.get("image_size")) not in sizes:
        raise ValueError(f"硅基流动 {model} 图片尺寸请使用 {'、'.join(sorted(sizes))}")
    seed = payload.get("seed")
    if seed is not None and (type(seed) is not int or not 0 <= seed <= 9_999_999_999):
        raise ValueError("硅基流动随机种子应为 0～9999999999 的整数")
    steps = payload.get("num_inference_steps")
    if steps is not None and (type(steps) is not int or not 1 <= steps <= 100):
        raise ValueError("硅基流动采样步数应为 1～100 的整数")
