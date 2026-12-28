"""智谱公开文生图模型的请求约束。"""

from typing import Any, Dict
import re


def validate_zhipu_payload(payload: Dict[str, Any]) -> None:
    """只对官方已声明的型号应用对应尺寸限制，不把推荐尺寸当作硬限制。"""

    if type(payload.get("watermark_enabled")) is not bool:
        raise ValueError("智谱水印开关必须填写 true 或 false")
    if "user_id" in payload and (not isinstance(payload["user_id"], str) or not 6 <= len(payload["user_id"]) <= 128):
        raise ValueError("智谱终端用户标识长度须为 6～128 个字符")
    model = payload["model"].strip().casefold()
    if model not in {"glm-image", "cogview-4", "cogview-4-250304", "cogview-3-flash"}:
        return
    glm = model == "glm-image"
    if glm and len(payload["prompt"]) > 1000:
        raise ValueError("智谱 glm-image 的提示词最多 1000 个字符，请缩短后重试")
    if "quality" in payload:
        quality = str(payload["quality"]).strip().casefold()
        if glm and quality != "hd":
            raise ValueError("智谱 glm-image 仅支持 hd 质量，或留空使用默认值")
        if quality not in {"hd", "standard"}:
            raise ValueError("智谱生成质量请填写 hd 或 standard")
        payload["quality"] = quality
    if "size" not in payload:
        return
    match = re.fullmatch(r"([1-9]\d{0,4})\s*[xX×*]\s*([1-9]\d{0,4})", str(payload["size"]).strip())
    if not match:
        raise ValueError("智谱图片尺寸应为宽x高，例如 1280x1280")
    width, height = map(int, match.groups())
    if glm:
        if width % 32 or height % 32 or width * height > 2**22:
            raise ValueError("智谱 glm-image 的宽高均须为 32 的倍数，总像素不能超过 4194304")
    elif not all(512 <= side <= 2048 and side % 16 == 0 for side in (width, height)) or width * height > 2**21:
        raise ValueError("智谱 CogView 的宽高须为 512～2048 内的 16 倍数，总像素不能超过 2097152")
    payload["size"] = f"{width}x{height}"
