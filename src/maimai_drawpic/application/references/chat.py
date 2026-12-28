"""在当前真实会话中先筛选消息，再按哈希读取有限数量的候选原图。"""

from hashlib import sha256
from PIL import Image
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
import asyncio

from ...domain.references import ReferenceImage
from ...domain.task_errors import TaskRequestError
from ...infrastructure.media.images import MAX_SOURCE_BYTES
from ...interfaces.chat.context import message_sender_id
from ...interfaces.chat.message_images import (
    extract_source_images_from_message,
    find_all_cached_source_image_inputs,
    resolve_stored_image,
)
from .intent import previous_author, repeat_only


MAX_CHAT_CANDIDATES = 6


def _from_bot(message: Dict[str, Any]) -> bool:
    author = message_sender_id(message)
    info = message.get("message_info")
    extra = info.get("additional_config") if isinstance(info, dict) else None
    bot_id = extra.get("self_id") if isinstance(extra, dict) else None
    return message.get("is_self") is True or bool(
        author and author in (str(message.get("account_id") or "").strip(), str(bot_id or "").strip())
    )


def _candidates(messages: List[Dict[str, Any]], stream_id: str) -> Iterator[Tuple[Dict[str, Any], Dict[str, Any]]]:
    seen = set()
    for message in reversed(messages):
        if message.get("session_id") and message["session_id"] != stream_id:
            continue
        if message.get("is_emoji") and not message.get("is_picture"):
            continue
        for key in ("message_segments", "raw_message"):
            items = message.get(key)
            if not isinstance(items, list):
                continue
            for segment in items:
                if not isinstance(segment, dict) or segment.get("type") != "image":
                    continue
                digest = segment.get("hash")
                if isinstance(digest, str) and digest:
                    if digest in seen:
                        continue
                    seen.add(digest)
                yield message, segment


async def read_chat_materials(
    ctx: Any, stream_id: str, *, message_limit: int, check_access: Optional[Callable[[], None]] = None,
    previous_for: str = "", supplied: Optional[List[ReferenceImage]] = None, requester_id: str = "",
) -> List[ReferenceImage]:
    if not stream_id.strip() or not 1 <= message_limit <= 200:
        raise TaskRequestError("CHAT_MATERIAL_UNAVAILABLE", "需要有效的会话和聊天记录搜索上限")
    author = previous_author(previous_for)
    if author == "ambiguous" or author == "requester" and not requester_id:
        raise TaskRequestError("MATERIAL_MISSING", "无法确认要修改哪位发件人的图片，请直接回复那张图片或重新上传")
    # 含图消息的 Base64 可能超过一帧 RPC 的容量。先在当前会话中定位，按需取回原图。
    if check_access:
        check_access()
    response = await ctx.call_capability(
        "message.get_recent", chat_id=stream_id, limit=message_limit, hours=24,
        limit_mode="latest", include_binary_data=False,
    )
    if not isinstance(response, list) or any(not isinstance(message, dict) for message in response):
        raise TaskRequestError("CHAT_MATERIAL_UNAVAILABLE", "聊天素材响应格式无效")
    if len(response) > message_limit:
        raise TaskRequestError("CHAT_MATERIAL_UNAVAILABLE", "聊天素材响应超过配置的搜索上限")
    # 先按消息作者选取，再读取原图。群友后发的图片不占用“你画的那张”的六个候选名额。
    if author == "bot":
        response = [message for message in response if _from_bot(message)]
    elif author == "requester":
        response = [message for message in response
                    if message_sender_id(message) == requester_id and not _from_bot(message)]
    elif repeat_only(previous_for):
        # 宿主按时间正序返回，候选从末尾开始读取，同一作者类别内仍按最近优先。
        response = sorted(response, key=_from_bot)
    seen = await asyncio.to_thread(lambda: {sha256(item.raw).digest() for item in supplied}) if supplied else set()
    supplied_hashes = {digest.hex() for digest in seen}
    fetched = set()
    result: List[ReferenceImage] = []
    total = invalid = attempted = 0
    target: Optional[Dict[str, Any]] = None
    for message, segment in _candidates(response, stream_id):
        # 指向上一张的编辑只接受该条消息的原图，无法恢复时不能悄悄改动更早的图片。
        if previous_for and invalid and message is not target:
            break
        if attempted >= MAX_CHAT_CANDIDATES:
            break
        digest_text = segment.get("hash")
        if isinstance(digest_text, str) and digest_text.casefold() in supplied_hashes:
            continue
        target = message
        identifier = str(message.get("message_id") or "").strip()
        parts = [segment]
        if not digest_text and identifier and identifier not in fetched:
            if not extract_source_images_from_message({"message_segments": parts}):
                fetched.add(identifier)
                cached = find_all_cached_source_image_inputs(stream_id, identifier)
                if cached:
                    parts = [{"type": "image", "base64": image.base64_data, "url": image.url} for image in cached[0]]
                # 1.5 无哈希且未缓存的消息无法再取回原图，不重复调用消息 API。
        for part in parts[:MAX_CHAT_CANDIDATES - attempted]:
            attempted += 1
            if check_access:
                check_access()
            try:
                resolved = await resolve_stored_image(ctx, part)
                if resolved is None:
                    invalid += 1
                    continue
            except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
                invalid += 1
                continue
            image = ReferenceImage(resolved.raw, "chat", url=resolved.source.url,
                                   description=resolved.description, from_bot=_from_bot(message))
            digest = resolved.digest
            if digest in seen or total + len(image.raw) > MAX_SOURCE_BYTES:
                continue
            seen.add(digest)
            total += len(image.raw)
            result.append(image)
            if previous_for or len(result) == MAX_CHAT_CANDIDATES:
                return result
    if invalid and not result:
        raise TaskRequestError("CHAT_MATERIAL_UNAVAILABLE", "聊天中的候选图片无法读取，请重新发送原图")
    return result
