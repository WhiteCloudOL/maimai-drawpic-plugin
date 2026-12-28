from __future__ import annotations

from io import BytesIO
from PIL import Image as PILImage
import re

MAX_IMAGE_BYTES = 25 * 1024 * 1024
MAX_SOURCE_BYTES = 40 * 1024 * 1024
# MiniMax H3 permits 20 MP, including 4K ratios slightly above a square 4096 raster.
MAX_IMAGE_PIXELS = 20_000_000
MAX_IMAGE_DIMENSION = 8192
# MaiBot 1.5 使用 32 MiB 的 MsgPack 帧，和宿主媒体接口一样为 RPC 封装预留 64 KiB。
RPC_BODY_BYTES = 32 * 1024 * 1024 - 64 * 1024


def rpc_image_fits(image_bytes: bytes, text: str = "") -> bool:
    """审核和发送都将整张图片编码为 Base64，与绘图平台和文件缓存的限制独立。"""
    return 4 * ((len(image_bytes) + 2) // 3) + len(text.encode("utf-8")) <= RPC_BODY_BYTES


def check_image_dimensions(image: PILImage.Image) -> int:
    return check_output_dimensions(*image.size)


def check_requested_size(size: object) -> None:
    """检查明确指定的像素尺寸，模型自有的分辨率档位交给相应适配器校验。"""
    if isinstance(size, str) and (match := re.fullmatch(r"\s*(\d+)\s*[xX*×]\s*(\d+)\s*", size)):
        check_output_dimensions(int(match[1]), int(match[2]))


def check_output_dimensions(width: int, height: int) -> int:
    """请求前和收到结果后使用相同的尺寸预算。"""
    if (width <= 0 or height <= 0 or max(width, height) > MAX_IMAGE_DIMENSION
            or width * height > MAX_IMAGE_PIXELS):
        raise ValueError("图片像素超过限制：最长边 8192，单张最多 20000000 像素")
    return width * height


STORED_IMAGE_FORMATS = frozenset({"PNG", "JPEG", "WEBP"})


def is_static_image(image: PILImage.Image) -> bool:
    """Pillow 仅在支持多帧的解码器中定义 is_animated。"""
    return image.format in STORED_IMAGE_FORMATS and not getattr(image, "is_animated", False)


_MIME_TYPE_MAP = {
    "AVIF": "image/avif",
    "BMP": "image/bmp",
    "GIF": "image/gif",
    "JPEG": "image/jpeg",
    "JPG": "image/jpeg",
    "PNG": "image/png",
    "TIFF": "image/tiff",
    "WEBP": "image/webp",
}


def check_image_header(image: PILImage.Image) -> None:
    """在解码像素之前只接受已知栅格格式及预算内的宽高。"""
    if image.format not in _MIME_TYPE_MAP:
        raise ValueError("不支持此图片编码，请使用 PNG、JPEG 或 WebP")
    check_image_dimensions(image)


def validate_image_bytes(image_bytes: bytes, *, decode: bool = False) -> bytes:
    """校验图片大小与内容，并返回原始字节。"""

    if not image_bytes:
        raise ValueError("图片数据为空")
    if len(image_bytes) > MAX_IMAGE_BYTES:
        raise ValueError(f"图片大小超过限制：{MAX_IMAGE_BYTES} 字节")
    try:
        with PILImage.open(BytesIO(image_bytes)) as image:
            check_image_header(image)
            image.verify()
        if decode:
            # JPEG.verify() 只校验文件头。跨过平台提交、审核或持久化边界前确认像素能解码。
            with PILImage.open(BytesIO(image_bytes)) as image:
                image.load()
    except (OSError, SyntaxError, PILImage.DecompressionBombError) as exc:
        raise ValueError("图片损坏或无法解码") from exc
    return image_bytes


def detect_mime_type(image_bytes: bytes) -> str:
    """只标注可确认的实际编码，不能给未知格式套用 PNG 类型。"""

    with PILImage.open(BytesIO(image_bytes)) as image:
        format_name = str(image.format or "").upper()
    if format_name not in _MIME_TYPE_MAP:
        raise ValueError("不支持此图片编码，请使用 PNG、JPEG 或 WebP")
    return _MIME_TYPE_MAP[format_name]


def detect_image_dimensions(image_bytes: bytes) -> tuple[int, int] | None:
    """读取图片像素尺寸，异常或非正尺寸返回 None。"""

    with PILImage.open(BytesIO(image_bytes)) as image:
        width, height = image.size
    if width <= 0 or height <= 0:
        return None
    return width, height


def detect_image_format(image_bytes: bytes) -> str:
    """根据图片实际编码返回传给视觉模型的小写格式名。"""

    return detect_mime_type(image_bytes).split("/", 1)[1]


def stored_image_format(image_bytes: bytes) -> str:
    """原图按实际格式保存，文件后缀和分块接口的 MIME 必须一致。"""
    with PILImage.open(BytesIO(image_bytes)) as image:
        if image.format not in STORED_IMAGE_FORMATS:
            raise ValueError("只支持保存 PNG、JPEG 或 WebP 原图")
        return image.format.lower()
