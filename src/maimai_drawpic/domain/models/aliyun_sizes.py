"""百炼图像模型的尺寸格式和各型号约束。"""

from typing import Any, Dict, Tuple
import re


_VIDU_IMAGE = {
    "1024*1024", "720*1440", "1440*720", "1024*768", "768*1024", "1920*1088", "1088*1920",
    "1536*1024", "1024*1536", "1920*816", "816*1920", "2048*2048", "1088*2160", "2160*1088",
    "2736*2048", "2048*2736", "2560*1440", "1440*2560", "3072*2048", "2048*3072", "2560*1104",
    "1104*2560", "2880*2880", "1440*2880", "2880*1440", "3312*2480", "2480*3312", "3840*2160",
    "2160*3840", "3520*2352", "2352*3520", "3840*1648", "1648*3840",
}
_VIDU_Q2_1K = {
    (1024, 1024), (768, 1376), (848, 1264), (896, 1200), (928, 1152),
    (1152, 928), (1200, 896), (1264, 848), (1376, 768), (1584, 672),
}
_VIDU_Q3_1K = _VIDU_Q2_1K | {(512, 2064), (2064, 512), (352, 2928), (2928, 352)}


def _validate_vidu_size(model: str, size: str, dimensions: Tuple[int, int]) -> None:
    width, height = dimensions
    if model.startswith("vidu/vidu-i2.5-"):
        if (
            width % 16 or height % 16 or max(dimensions) > 3840 or max(dimensions) > 3 * min(dimensions)
            or not 655_360 <= width * height <= 8_294_400
        ):
            raise ValueError("Vidu i2.5 尺寸须为 16 的倍数，最长边不超过 3840，宽高比 1:3～3:1，总像素 655360～8294400")
        return
    if model.startswith("vidu/vidu-image"):
        supported = size in _VIDU_IMAGE
    elif model.startswith(("vidu/viduq2-", "vidu/viduq3-", "vidu/viduq3.1-")):
        # Q2/Q3 按标准 1K 尺寸等比放大，Q2 Fast 只有 1K。
        scales = (1,) if model.startswith("vidu/viduq2-fast") else (1, 2, 4)
        base = _VIDU_Q2_1K if model.startswith("vidu/viduq2-") else _VIDU_Q3_1K
        supported = any((w * scale, h * scale) == dimensions for w, h in base for scale in scales)
    else:
        return
    if not supported:
        raise ValueError(f"{model} 不支持 {size}，请按模型覆盖分辨率，例如 1024*1024")


def normalize_aliyun_size(model: str, parameters: Dict[str, Any]) -> None:
    """DashScope 以星号分隔宽高。不指定尺寸时让服务端选择。"""

    name = model.strip().casefold()
    size = str(parameters.get("size", "")).strip()
    if name.startswith("vidu/viduq3.1-fast"):
        if "resolution" in parameters:
            if parameters["resolution"] not in ("1K", "2K", "4K"):
                raise ValueError("Vidu Q3.1 Fast 分辨率档位请使用 1K、2K 或 4K")
            if "aspect_ratio" in parameters and parameters["aspect_ratio"] not in (
                "auto", "1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9",
                "21:9", "1:4", "4:1", "1:8", "8:1",
            ):
                raise ValueError("Vidu Q3.1 Fast 不支持该画幅比例")
            parameters.pop("size", None)
            return
        if not size or "aspect_ratio" in parameters:
            raise ValueError("Vidu Q3.1 Fast 需要尺寸或分辨率档位，指定画幅比例时须使用 resolution")
    if not size:
        parameters.pop("size", None)
        return
    if name.startswith("vidu/vidu-i2.5-") and size.casefold() == "auto":
        parameters["size"] = "auto"
        return
    match = re.fullmatch(r"([1-9]\d{0,4})\s*[*xX×]\s*([1-9]\d{0,4})", size)
    if not match:
        raise ValueError("百炼图片尺寸应为宽*高，例如 2048*2048")
    width, height = map(int, match.groups())
    parameters["size"] = f"{width}*{height}"
    if name.startswith("vidu/"):
        _validate_vidu_size(name, parameters["size"], (width, height))
    elif name.startswith(("qwen-image-2.", "qwen-image-3.0", "z-image-turbo")):
        if not 512 * 512 <= width * height <= 2048 * 2048:
            raise ValueError(f"{model} 输出总像素须在 512×512 至 2048×2048 之间")
        if name.startswith(("qwen-image-2.1", "qwen-image-3.0")) and max(width, height) > 8 * min(width, height):
            raise ValueError(f"{model} 输出宽高比须在 1:8～8:1 之间")
