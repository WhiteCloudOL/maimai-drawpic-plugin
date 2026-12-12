"""当前真实会话的有界图片读取，复用既有消息图片解析。"""

from hashlib import sha256
from io import BytesIO
from PIL import Image
from typing import Any, Dict, List
import asyncio

from ...domain.references import ReferenceImage
from ...domain.task_errors import TaskRequestError
from ...infrastructure.media.images import check_image_dimensions
from ...interfaces.chat.message_images import SourceImageInput, decode_image_base64, extract_source_images_from_message


async def read_chat_materials(ctx: Any, stream_id: str, *, message_limit: int) -> List[ReferenceImage]:
    response = await ctx.call_capability(
        "message.get_recent", chat_id=stream_id, limit=message_limit, hours=24,
        limit_mode="latest", include_binary_data=True,
    )
    if not isinstance(response, list) or any(not isinstance(message, dict) for message in response):
        raise TaskRequestError("CHAT_MATERIAL_UNAVAILABLE", "聊天素材响应格式无效")
    if len(response) > message_limit:
        raise TaskRequestError("CHAT_MATERIAL_UNAVAILABLE", "聊天素材响应超过配置的搜索上限")

    def collect() -> List[ReferenceImage]:
        result: List[ReferenceImage] = []
        seen = set()
        total = 0
        invalid = 0
        for message in reversed(response):
            if message.get("session_id") and message["session_id"] != stream_id:
                continue
            segments: Dict[str, SourceImageInput] = {}
            descriptions: Dict[str, str] = {}
            for key in ("message_segments", "raw_message"):
                items = message.get(key)
                if not isinstance(items, list):
                    continue
                for segment in items:
                    if not isinstance(segment, dict) or segment.get("type") != "image":
                        continue
                    try:
                        sources = extract_source_images_from_message({"message_segments": [segment]})
                    except ValueError:
                        invalid += 1
                        continue
                    for source in sources:
                        data = source.base64_data
                        if data not in segments or source.url:
                            segments[data] = source
                        description = segment.get("data")
                        if isinstance(description, str) and description.strip() and "识别中" not in description:
                            descriptions[data] = description.strip()[:2000]
            for data, source in segments.items():
                try:
                    raw = decode_image_base64(data)
                    digest = sha256(raw).digest()
                    if digest in seen or total + len(raw) > 40 * 1024 * 1024:
                        continue
                    with Image.open(BytesIO(raw)) as image:
                        check_image_dimensions(image)
                        image.load()
                except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
                    invalid += 1
                    continue
                seen.add(digest)
                total += len(raw)
                result.append(ReferenceImage(raw, "chat", url=source.url, description=descriptions.get(data, "")))
                if len(result) == 6:
                    return result
        if invalid and not result:
            raise TaskRequestError("CHAT_MATERIAL_UNAVAILABLE", "聊天中的候选图片无法读取，请重新发送原图")
        return result

    return await asyncio.to_thread(collect)
