from dataclasses import dataclass
from hashlib import sha256
from time import monotonic
from typing import Any, Dict, List
from urllib.parse import urlsplit
import asyncio
import base64
import binascii
import re

from ...infrastructure.media.images import MAX_IMAGE_BYTES, MAX_SOURCE_BYTES, validate_image_bytes


_MAX_CACHED_SOURCE_IMAGES = 80
_MAX_CACHED_SOURCE_BYTES = 256 * 1024 * 1024
_MAX_SOURCE_IMAGES_PER_MESSAGE = 8
_MAX_REPLY_MESSAGES = 8
_MISSING_ATTACHMENT = "本条或引用消息中的图片无法读取，请重新附图"
# 源图缓存存活时长（秒），超过后按惰性过期清理，避免高频聊天下内存持续增长。
_SOURCE_IMAGE_CACHE_TTL_SECONDS = 1800
# 每条消息可能携带多张图片，因此缓存值同时保留 Base64 与适配器原始 URL。
_SOURCE_IMAGE_CACHE: dict[
    tuple[str, str],
    tuple[float, list["SourceImageInput"]],
] = {}
_SOURCE_IMAGE_CACHE_ORDER: list[tuple[str, str]] = []
_SOURCE_IMAGE_CACHE_REVISION = 0


@dataclass(frozen=True, slots=True)
class SourceImageInput:
    """一张经过适配器传入的源图片及其原始下载地址。"""

    base64_data: str
    url: str = ""


def _merge_source_images(
    collected: List[SourceImageInput], indexes: Dict[str, int], sources: List[SourceImageInput],
) -> None:
    """按原图去重，保留顺序和可用 URL，限制整条引用链占用的资源。"""
    for image in sources:
        index = indexes.get(image.base64_data)
        if index is None:
            if len(collected) >= _MAX_SOURCE_IMAGES_PER_MESSAGE:
                raise ValueError("合并后的源图最多 8 张")
            if sum(_decoded_size(item.base64_data) for item in collected) + _decoded_size(image.base64_data) > MAX_SOURCE_BYTES:
                raise ValueError("合并后的源图总大小不能超过 40 MiB")
            indexes[image.base64_data] = len(collected)
            collected.append(image)
        elif not collected[index].url and image.url:
            collected[index] = image


def _decoded_size(value: str) -> int:
    return len(value) * 3 // 4 - (2 if value.endswith("==") else int(value.endswith("=")))


async def decode_source_images(sources: List[SourceImageInput]) -> List[bytes]:
    """在工作线程解码聊天源图，保持图片与适配器 URL 一一对应。"""
    if not sources:
        return []
    if len(sources) > _MAX_SOURCE_IMAGES_PER_MESSAGE or sum(_decoded_size(item.base64_data) for item in sources) > MAX_SOURCE_BYTES:
        raise ValueError("合并后的源图最多 8 张、总计 40 MiB")
    return await asyncio.to_thread(lambda: [decode_image_base64(item.base64_data) for item in sources])


def _normalize_stream_ids(*stream_ids: Any) -> list[str]:
    """整理图片查询用的聊天流候选 ID，保持顺序并去重。"""

    normalized_stream_ids: list[str] = []
    for stream_id in stream_ids:
        if isinstance(stream_id, (list, tuple, set)):
            for nested_stream_id in stream_id:
                normalized_stream_ids.extend(_normalize_stream_ids(nested_stream_id))
            continue
        normalized_stream_id = str(stream_id or "").strip()
        if normalized_stream_id and normalized_stream_id not in normalized_stream_ids:
            normalized_stream_ids.append(normalized_stream_id)
    return normalized_stream_ids


def _normalize_base64_value(value: Any) -> str:
    """将候选值规范化为可用的 Base64 字符串。"""

    if isinstance(value, str) and value.strip():
        return value.strip()
    return ""


def _remove_data_url_prefix(value: str) -> str:
    """移除 data URL 前缀，只保留 Base64 数据。"""

    if value[:5].lower() != "data:":
        return value

    header, separator, payload = value.partition(",")
    if not separator or ";base64" not in header.lower() or not header.lower().startswith("data:image/"):
        raise ValueError("source_image_base64 不是有效的图片 data URL")
    return payload


def normalize_image_base64(value: Any) -> str:
    """规范化图片 Base64，支持 data:image/...;base64 前缀。"""

    normalized_value = _normalize_base64_value(value)
    if not normalized_value:
        return ""

    normalized_value = _remove_data_url_prefix(normalized_value)
    normalized_value = "".join(normalized_value.split())
    if not normalized_value:
        return ""

    padding_remainder = len(normalized_value) % 4
    if padding_remainder == 1:
        raise ValueError("source_image_base64 不是有效的图片 Base64")
    if padding_remainder:
        normalized_value += "=" * (4 - padding_remainder)
    return normalized_value


def decode_image_base64(value: Any, *, decode: bool = True) -> bytes:
    """解码并校验真实图片 Base64。"""

    return _decode_normalized_image(normalize_image_base64(value), decode=decode)


def _decode_normalized_image(normalized_value: str, *, decode: bool = True) -> bytes:
    if not normalized_value:
        raise ValueError("没有可用的真实图片数据")
    estimated_size = _decoded_size(normalized_value)
    if estimated_size > MAX_IMAGE_BYTES:
        raise ValueError(f"source_image_base64 图片大小超过限制：{MAX_IMAGE_BYTES} 字节")

    try:
        image_bytes = base64.b64decode(normalized_value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("source_image_base64 不是有效的图片 Base64") from exc

    try:
        validate_image_bytes(image_bytes, decode=decode)
    except Exception as exc:
        raise ValueError("source_image_base64 不是可识别的真实图片") from exc

    return image_bytes


def validate_image_base64(value: Any) -> str:
    """确认候选 Base64 是真实图片，并返回规范化后的 Base64。"""

    normalized_value = normalize_image_base64(value)
    _decode_normalized_image(normalized_value, decode=False)
    return normalized_value


def _extract_image_base64_from_segment(segment: dict[str, Any]) -> str:
    """从单个消息段中提取图片 Base64。"""

    segment_type = str(segment.get("type") or "").strip()
    if segment_type != "image":
        return ""

    candidate_keys = (
        "binary_data_base64",
        "base64",
        "image_base64",
        "file_base64",
    )
    for key in candidate_keys:
        image_base64 = _normalize_base64_value(segment.get(key))
        if image_base64:
            return image_base64

    nested_data = segment.get("data")
    if isinstance(nested_data, dict):
        for key in candidate_keys:
            image_base64 = _normalize_base64_value(nested_data.get(key))
            if image_base64:
                return image_base64

    return ""


def _normalize_http_url(value: Any) -> str:
    """只接受可直接交给云平台的 HTTP(S) 图片地址。"""

    if isinstance(value, dict):
        for key in ("url", "image_url", "file_url", "download_url"):
            normalized_url = _normalize_http_url(value.get(key))
            if normalized_url:
                return normalized_url
        return ""
    if not isinstance(value, str):
        return ""

    normalized_url = value.strip()
    try:
        parsed_url = urlsplit(normalized_url)
        if (parsed_url.scheme.lower() not in {"http", "https"} or not parsed_url.hostname
                or parsed_url.username is not None or "\\" in normalized_url):
            return ""
        _ = parsed_url.port
    except ValueError:
        return ""
    return normalized_url


def _extract_image_url_from_segment(segment: dict[str, Any]) -> str:
    """从单个图片段中读取适配器保留的原始 URL。"""

    for key in ("url", "image_url", "file_url", "download_url"):
        normalized_url = _normalize_http_url(segment.get(key))
        if normalized_url:
            return normalized_url

    nested_data = segment.get("data")
    if isinstance(nested_data, dict):
        for key in ("url", "image_url", "file_url", "download_url"):
            normalized_url = _normalize_http_url(nested_data.get(key))
            if normalized_url:
                return normalized_url
    return ""


def _extract_source_image_from_segment(
    segment: dict[str, Any],
) -> SourceImageInput | None:
    """从单个图片段中成对提取 Base64 与原始 URL。"""

    image_base64 = _extract_image_base64_from_segment(segment)
    if not image_base64:
        return None
    return SourceImageInput(
        base64_data=image_base64,
        url=_extract_image_url_from_segment(segment),
    )


def _extract_segments_from_message(message: dict[str, Any]) -> list[dict[str, Any]]:
    """兼容不同消息格式，提取统一的消息段列表。"""

    normalized_segments: list[dict[str, Any]] = []
    candidate_segment_lists = (
        message.get("message_segments"),
        message.get("raw_message"),
    )
    for candidate_segments in candidate_segment_lists:
        if not isinstance(candidate_segments, list):
            continue
        for segment in candidate_segments:
            if not isinstance(segment, dict):
                continue
            normalized_segments.append(segment)
    return normalized_segments


def extract_image_base64_from_message(message: dict[str, Any]) -> str:
    """从消息结构中提取第一张图片的 Base64。"""

    for segment in _extract_segments_from_message(message):
        image_base64 = _extract_image_base64_from_segment(segment)
        if image_base64:
            return image_base64
    return ""


def extract_all_image_base64_from_message(message: dict[str, Any]) -> list[str]:
    """从消息结构中按出现顺序提取所有图片的 Base64。

    `_extract_segments_from_message` 会同时读取 message_segments 与 raw_message，
    同一张图片可能在两个列表中重复出现，这里按 Base64 内容去重。
    """

    return [source_image.base64_data for source_image in extract_source_images_from_message(message)]


def extract_source_images_from_message(
    message: dict[str, Any],
) -> list[SourceImageInput]:
    """从消息中按出现顺序提取源图，同时保留适配器原始 URL。

    消息段可能同时出现在 ``message_segments`` 与 ``raw_message``。相同
    Base64 视为同一张图片；若首次记录没有 URL，后续重复段可补充 URL。
    """

    source_images: list[SourceImageInput] = []
    source_image_indexes: dict[str, int] = {}
    for segment in _extract_segments_from_message(message):
        source_image = _extract_source_image_from_segment(segment)
        if source_image is None:
            continue
        existing_index = source_image_indexes.get(source_image.base64_data)
        if existing_index is None:
            source_image_indexes[source_image.base64_data] = len(source_images)
            source_images.append(source_image)
            continue
        existing_image = source_images[existing_index]
        if not existing_image.url and source_image.url:
            source_images[existing_index] = source_image
    return source_images


def _is_message_dict(value: dict[str, Any]) -> bool:
    """判断字典本身是否就是一条序列化消息。"""

    return "message_id" in value and ("raw_message" in value or "message_segments" in value)


def extract_reply_target_message_ids(message: dict[str, Any]) -> list[str]:
    """从消息结构中提取 QQ 回复/引用的目标消息 ID。"""

    target_message_ids: list[str] = []

    def _add_target_message_id(value: Any) -> None:
        target_message_id = str(value or "").strip()
        if target_message_id and target_message_id not in target_message_ids:
            target_message_ids.append(target_message_id)

    for key in (
        "reply_to",
        "reply_message_id",
        "quote_message_id",
        "quoted_message_id",
        "target_message_id",
        "source_message_id",
    ):
        _add_target_message_id(message.get(key))

    for nested_key in ("reply", "quote", "quoted_message"):
        nested_value = message.get(nested_key)
        if isinstance(nested_value, dict):
            for key in (
                "target_message_id",
                "message_id",
                "id",
                "reply_to",
                "source_message_id",
            ):
                _add_target_message_id(nested_value.get(key))
        else:
            _add_target_message_id(nested_value)

    for segment in _extract_segments_from_message(message):
        if str(segment.get("type") or "").strip() not in {"reply", "quote"}:
            continue

        segment_data = segment.get("data")
        if isinstance(segment_data, dict):
            for key in (
                "target_message_id",
                "message_id",
                "id",
                "reply_to",
                "source_message_id",
            ):
                _add_target_message_id(segment_data.get(key))
        else:
            _add_target_message_id(segment_data)

    return target_message_ids


def _remember_source_image(
    stream_id: str | list[str],
    message_id: str,
    source_images: list[SourceImageInput] | list[str],
) -> None:
    """记录最近收到的真实图片列表，供 QQ 引用消息或命令编辑使用。"""

    normalized_source_images = [
        image if isinstance(image, SourceImageInput) else SourceImageInput(base64_data=image)
        for image in source_images
        if (isinstance(image, SourceImageInput) and image.base64_data) or (isinstance(image, str) and image)
    ]
    if not normalized_source_images:
        return

    cached_at = monotonic()
    for normalized_stream_id in _normalize_stream_ids(stream_id):
        cache_key = (normalized_stream_id, message_id)
        if cache_key not in _SOURCE_IMAGE_CACHE:
            _SOURCE_IMAGE_CACHE_ORDER.append(cache_key)
        _SOURCE_IMAGE_CACHE[cache_key] = (cached_at, list(normalized_source_images))

    # 同时限制条目与编码字节数；别名重复计数以保守控制内存。
    total_bytes = sum(len(image.base64_data) for _, images in _SOURCE_IMAGE_CACHE.values() for image in images)
    while _SOURCE_IMAGE_CACHE_ORDER and total_bytes > _MAX_CACHED_SOURCE_BYTES:
        key = _SOURCE_IMAGE_CACHE_ORDER.pop(0)
        removed = _SOURCE_IMAGE_CACHE.pop(key, None)
        if removed is not None:
            total_bytes -= sum(len(image.base64_data) for image in removed[1])

    # 双重驱逐：数量上限 + 惰性 TTL 过期
    while len(_SOURCE_IMAGE_CACHE_ORDER) > _MAX_CACHED_SOURCE_IMAGES * 2:
        expired_key = _SOURCE_IMAGE_CACHE_ORDER.pop(0)
        _SOURCE_IMAGE_CACHE.pop(expired_key, None)


def _evict_expired_source_image_cache() -> None:
    """惰性清理已过 TTL 的源图缓存条目。"""

    now = monotonic()
    # 别名条目刷新后不再保证队首最旧，因此逐项检查 TTL，避免新条目挡住后面的过期项。
    expired = {
        key for key, (cached_at, _) in _SOURCE_IMAGE_CACHE.items() if now - cached_at > _SOURCE_IMAGE_CACHE_TTL_SECONDS
    }
    for key in expired:
        _SOURCE_IMAGE_CACHE.pop(key, None)
    _SOURCE_IMAGE_CACHE_ORDER[:] = [key for key in _SOURCE_IMAGE_CACHE_ORDER if key in _SOURCE_IMAGE_CACHE]


def clear_source_image_cache() -> None:
    """权限变更或卸载前已开始解析的图片，不得再次写入当前缓存。"""
    global _SOURCE_IMAGE_CACHE_REVISION
    _SOURCE_IMAGE_CACHE_REVISION += 1
    _SOURCE_IMAGE_CACHE.clear()
    _SOURCE_IMAGE_CACHE_ORDER.clear()


def _index_message_images(
    message: Dict[str, Any], available: List[SourceImageInput],
) -> tuple[Dict[str, Any], Dict[str, List[Dict[str, Any]]], List[SourceImageInput]]:
    """在工作线程核对图片段，返回规范化消息、待恢复段和已核验的原图。"""
    hydrated = dict(message)
    known: Dict[str, SourceImageInput] = {}
    by_content: Dict[str, str] = {}
    pending: Dict[str, List[Dict[str, Any]]] = {}
    groups: List[List[Dict[str, Any]]] = []
    hashes: List[List[str]] = []

    def index(source: SourceImageInput) -> str:
        digest = by_content.get(source.base64_data)
        if digest is None:
            data = normalize_image_base64(source.base64_data)
            digest = sha256(decode_image_base64(data, decode=False)).hexdigest()
            by_content[source.base64_data] = digest
        else:
            data = known[digest].base64_data
        if digest not in known or not known[digest].url:
            known[digest] = SourceImageInput(data, source.url)
        return digest

    for key in ("message_segments", "raw_message"):
        if not isinstance(message.get(key), list):
            continue
        # 两种表示可能共享对象，不能原地修改宿主消息或用另一个段覆盖其 URL。
        group: List[Dict[str, Any]] = []
        hydrated[key] = []
        for segment in message[key]:
            if isinstance(segment, dict) and str(segment.get("type") or "").strip() == "image":
                segment = {**segment, "type": "image"}
                group.append(segment)
            hydrated[key].append(segment)
        if not group:
            continue
        groups.append(group)
        ids: List[str] = []
        for segment in group:
            source = _extract_source_image_from_segment(segment)
            digest = str(segment.get("hash") or "").lower()
            if source is not None:
                actual = index(source)
                if re.fullmatch(r"[a-f0-9]{64}", digest) and digest != actual:
                    raise ValueError("本条消息的原图与图片记录不一致，请重新附图")
                digest = actual
                if sum(_decoded_size(image.base64_data) for image in known.values()) > MAX_SOURCE_BYTES:
                    raise ValueError("合并后的源图总大小不能超过 40 MiB")
            if digest and digest not in pending:
                if len(pending) >= _MAX_SOURCE_IMAGES_PER_MESSAGE:
                    raise ValueError("一条消息最多使用 8 张图片")
                pending[digest] = []
            ids.append(digest)
        hashes.append(ids)

    cached_ids = [index(source) for source in available] if groups else []
    for group, ids in zip(groups, hashes):
        if "" in ids:
            # 无哈希的旧消息只能按整组顺序对应到同一条消息的完整图片列表。
            for other in [*hashes, cached_ids]:
                if len(other) == len(ids) and all(b and (not a or a == b) for a, b in zip(ids, other)):
                    ids = other
                    break
        for segment, digest in zip(group, ids):
            if source := known.get(digest):
                segment["binary_data_base64"] = source.base64_data
                if source.url and not _extract_image_url_from_segment(segment):
                    segment["url"] = source.url
            else:
                pending.setdefault(digest, []).append(segment)
    ready = extract_source_images_from_message(hydrated)
    remaining = {key: items for key, items in pending.items() if items}
    if len(ready) + len(remaining) > _MAX_SOURCE_IMAGES_PER_MESSAGE:
        raise ValueError("一条消息最多使用 8 张图片")
    total = sum(_decoded_size(image.base64_data) for image in ready)
    if total > MAX_SOURCE_BYTES:
        raise ValueError("合并后的源图总大小不能超过 40 MiB")
    return hydrated, remaining, ready


async def cache_source_image_from_message(stream_id: str, message: dict[str, Any]) -> tuple[str, int] | None:
    """从入站消息中缓存真实图片，返回消息 ID 与缓存到的图片数量。"""

    message_id = str(message.get("message_id") or "").strip()
    if not message_id:
        return None

    if not any(segment.get("type") == "image" for segment in _extract_segments_from_message(message)):
        return None

    if message.get("session_id") and message["session_id"] != stream_id.strip():
        raise ValueError("引用图片与当前会话不一致")
    revision = _SOURCE_IMAGE_CACHE_REVISION
    _, missing, normalized_images = await asyncio.to_thread(_index_message_images, message, [])
    # 没有原文的图片不能被同条消息中另一张可用图片掩盖。
    if missing or not normalized_images or revision != _SOURCE_IMAGE_CACHE_REVISION:
        return None

    _remember_source_image(stream_id.strip(), message_id, normalized_images)
    return message_id, len(normalized_images)


def find_cached_source_image(stream_id: str | list[str], message_id: str) -> tuple[str, str] | None:
    """按消息 ID 从插件缓存中查找第一张真实图片。"""

    found = find_all_cached_source_images(stream_id, message_id)
    if found is None:
        return None
    image_base64_list, matched_message_id = found
    return image_base64_list[0], matched_message_id


def find_all_cached_source_images(stream_id: str | list[str], message_id: str) -> tuple[list[str], str] | None:
    """按消息 ID 从插件缓存中查找全部真实图片。"""

    found = find_all_cached_source_image_inputs(stream_id, message_id)
    if found is None:
        return None
    source_images, matched_message_id = found
    return [image.base64_data for image in source_images], matched_message_id


def find_all_cached_source_image_inputs(
    stream_id: str | list[str],
    message_id: str,
) -> tuple[list[SourceImageInput], str] | None:
    """按消息 ID 从插件缓存中查找全部结构化源图。"""

    normalized_message_id = message_id.strip()
    if not normalized_message_id:
        return None

    _evict_expired_source_image_cache()
    for normalized_stream_id in _normalize_stream_ids(stream_id):
        cache_key = (normalized_stream_id, normalized_message_id)
        entry = _SOURCE_IMAGE_CACHE.get(cache_key)
        if entry is not None:
            _, source_images = entry
            if source_images:
                return list(source_images), normalized_message_id
    return None


@dataclass(frozen=True, slots=True, repr=False)
class DecodedMessageImage:
    """原图、校验结果和消息描述，供引用和接续改图复用。"""

    source: SourceImageInput
    raw: bytes
    digest: bytes
    description: str


def _image_description(value: Any) -> str:
    # 地址、编码数据和识别占位词不是画面描述，不随核对请求交给模型。
    if not isinstance(value, str) or not 0 < len(value) <= 2000:
        return ""
    if re.search(
        r"识别中|(?:https?|file)://|data:image/|[A-Za-z0-9+/=_-]{80,}|"
        r"\b(?:bearer|basic)\s+|\b(?:authorization|api[_-]?key|token|password)\s*[:=]|\bsk-[\w-]{12,}",
        value, re.I,
    ):
        return ""
    return value.strip()


def _decode_message_image(
    segment: Dict[str, Any], source: SourceImageInput, stored_description: str,
) -> DecodedMessageImage:
    encoded = normalize_image_base64(source.base64_data)
    raw = _decode_normalized_image(encoded)
    digest = sha256(raw).digest()
    claimed = segment.get("hash")
    if isinstance(claimed, str) and len(claimed) == 64 and digest.hex() != claimed.lower():
        raise ValueError("宿主返回的原图与消息记录不一致")
    description = _image_description(segment.get("data")) or _image_description(stored_description)
    return DecodedMessageImage(SourceImageInput(encoded, source.url), raw, digest, description)


async def resolve_stored_image(ctx: Any, segment: Dict[str, Any]) -> DecodedMessageImage | None:
    """仅接收宿主在指定会话中返回的图片段，缺少二进制内容时按该段的哈希读取。"""
    if segment.get("type") != "image":
        return None
    source = _extract_source_image_from_segment(segment)
    description = ""
    if source is None:
        digest = segment.get("hash")
        if not isinstance(digest, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", digest):
            return None
        result = await ctx.call_capability("image.get_by_hash", hash=digest.lower())
        if not isinstance(result, dict) or result.get("success") is not True or "image" not in result:
            raise ValueError("宿主读取图片失败")
        image = result["image"]
        if image is None:
            return None
        if (not isinstance(image, dict) or image.get("hash") != digest.lower()
                or not isinstance(image.get("base64"), str) or not image["base64"]):
            raise ValueError("宿主返回的原图信息无效")
        source = SourceImageInput(image["base64"], _extract_image_url_from_segment(segment))
        description = image.get("description", "")
    return await asyncio.to_thread(_decode_message_image, segment, source, description)


async def get_message_by_id_for_image_lookup(
    ctx: Any,
    stream_id: str | list[str],
    message_id: str,
    *,
    available: List[SourceImageInput] | None = None,
) -> dict[str, Any] | None:
    """通过运行时能力在候选聊天流内读取消息。"""

    normalized_message_id = message_id.strip()
    if not normalized_message_id:
        return None

    for chat_id in _normalize_stream_ids(stream_id):
        result = await ctx.call_capability(
            "message.get_by_id",
            message_id=normalized_message_id,
            chat_id=chat_id,
            include_binary_data=False,
        )
        message = _unwrap_message_result(result)
        if not isinstance(message, dict):
            continue
        if (message.get("session_id") and message["session_id"] != chat_id
                or message.get("message_id") and str(message["message_id"]) != normalized_message_id):
            continue
        # 只从上述会话查询结果恢复图片，不接受绘图工具指定任意媒体哈希。
        hydrated, missing, ready = await asyncio.to_thread(_index_message_images, message, available or [])
        total = sum(_decoded_size(image.base64_data) for image in ready)
        if any(not re.fullmatch(r"[0-9a-f]{64}", digest) for digest in missing):
            raise ValueError(_MISSING_ATTACHMENT)
        for segments in missing.values():
            resolved = await resolve_stored_image(ctx, segments[0])
            if resolved is None:
                raise ValueError(_MISSING_ATTACHMENT)
            data = resolved.source.base64_data
            total += len(resolved.raw)
            if total > MAX_SOURCE_BYTES:
                raise ValueError("合并后的源图总大小不能超过 40 MiB")
            for segment in segments:
                segment["binary_data_base64"] = data
        return hydrated
    return None


async def find_image_from_message_by_id(
    ctx: Any,
    stream_id: str | list[str],
    message_id: str,
    visited_message_ids: set[str] | None = None,
) -> tuple[str, str] | None:
    """按消息 ID 查找并缓存完整源图，单图查找只返回第一张。"""
    found = await find_all_image_inputs_from_message_by_id(ctx, stream_id, message_id, visited_message_ids)
    if found is None:
        return None
    sources, matched_message_id = found
    return sources[0].base64_data, matched_message_id


async def find_all_images_from_message_by_id(
    ctx: Any,
    stream_id: str | list[str],
    message_id: str,
    visited_message_ids: set[str] | None = None,
) -> tuple[list[str], str] | None:
    """按消息 ID 查找该消息（或其引用消息）中的全部真实图片。"""

    found = await find_all_image_inputs_from_message_by_id(
        ctx,
        stream_id,
        message_id,
        visited_message_ids,
    )
    if found is None:
        return None
    source_images, matched_message_id = found
    return [image.base64_data for image in source_images], matched_message_id


async def find_all_image_inputs_from_message_by_id(
    ctx: Any,
    stream_id: str | list[str],
    message_id: str,
    visited_message_ids: set[str] | None = None,
) -> tuple[list[SourceImageInput], str] | None:
    """按消息 ID 查找结构化源图，只有纯文本消息才继续追溯其引用。"""

    normalized_message_id = message_id.strip()
    if not normalized_message_id:
        return None
    if visited_message_ids is None:
        visited_message_ids = set()
    if normalized_message_id in visited_message_ids:
        return None
    if len(visited_message_ids) >= _MAX_REPLY_MESSAGES:
        raise ValueError(f"一次最多查找 {_MAX_REPLY_MESSAGES} 条消息，请直接回复目标图片或重新附图")
    visited_message_ids.add(normalized_message_id)

    collected: list[SourceImageInput] = []
    source_image_indexes: dict[str, int] = {}
    matched_message_id = ""

    def _add(source_images: List[SourceImageInput]) -> None:
        _merge_source_images(collected, source_image_indexes, source_images)

    revision = _SOURCE_IMAGE_CACHE_REVISION
    cached = find_all_cached_source_image_inputs(stream_id, normalized_message_id)
    message = await get_message_by_id_for_image_lookup(
        ctx, stream_id, normalized_message_id, available=cached[0] if cached else [],
    )
    if revision != _SOURCE_IMAGE_CACHE_REVISION:
        raise ValueError("绘图访问权限已变更，请重新发起请求")
    source_images = extract_source_images_from_message(message) if message else []
    if source_images:
        _add(source_images)
        _remember_source_image(stream_id, normalized_message_id, collected)
        return collected, normalized_message_id
    if cached:
        _add(cached[0])
        return collected, normalized_message_id
    if not message:
        return None

    for target_message_id in extract_reply_target_message_ids(message):
        found = await find_all_image_inputs_from_message_by_id(
            ctx,
            stream_id,
            target_message_id,
            visited_message_ids,
        )
        if found is not None:
            found_source_images, found_message_id = found
            _add(found_source_images)
            if not matched_message_id:
                matched_message_id = found_message_id

    if collected:
        return collected, matched_message_id or normalized_message_id
    return None


async def extract_image_from_reply_message(
    ctx: Any,
    stream_id: str | list[str],
    message: dict[str, Any],
) -> tuple[str, str] | None:
    """从一条回复/引用消息中提取被引用的真实图片。"""

    for target_message_id in extract_reply_target_message_ids(message):
        found = await find_image_from_message_by_id(ctx, stream_id, target_message_id)
        if found is not None:
            return found
    return None


def _unwrap_message_result(result: Any) -> dict[str, Any] | None:
    """兼容运行时包装层，提取单条消息对象。"""

    if isinstance(result, list):
        for item in result:
            if isinstance(item, dict):
                return item
        return None

    if not isinstance(result, dict):
        return None

    if result.get("success", True) is not True:
        return None
    if _is_message_dict(result):
        return result

    direct_message = result.get("message")
    if isinstance(direct_message, dict):
        return direct_message

    nested_result = result.get("result")
    if isinstance(nested_result, dict) and nested_result.get("success", True) is True:
        nested_message = nested_result.get("message")
        if isinstance(nested_message, dict):
            return nested_message

    return None



async def find_source_image(
    ctx: Any,
    stream_id: str | list[str],
    source_message_id: str = "",
    source_image_base64: str = "",
) -> tuple[str, str]:
    """查找待编辑的源图片。"""

    image_base64_list, matched_message_id = await find_source_images(
        ctx,
        stream_id,
        source_message_id=source_message_id,
        source_image_base64=source_image_base64,
    )
    return image_base64_list[0], matched_message_id


async def find_source_images(
    ctx: Any,
    stream_id: str | list[str],
    source_message_id: str = "",
    source_image_base64: str = "",
    current_message: dict[str, Any] | None = None,
) -> tuple[list[str], str]:
    """查找待编辑的源图片列表，合并当前消息与回复/引用消息中的图片。"""

    source_images, matched_message_id = await find_source_image_inputs(
        ctx,
        stream_id,
        source_message_id=source_message_id,
        source_image_base64=source_image_base64,
        current_message=current_message,
    )
    return [image.base64_data for image in source_images], matched_message_id


async def find_source_image_inputs(
    ctx: Any,
    stream_id: str | list[str],
    source_message_id: str = "",
    source_image_base64: str = "",
    current_message: dict[str, Any] | None = None,
) -> tuple[list[SourceImageInput], str]:
    """查找结构化源图，合并当前消息与回复/引用消息中的图片。"""

    normalized_image_base64 = source_image_base64.strip()
    if normalized_image_base64:
        validated = await asyncio.to_thread(validate_image_base64, normalized_image_base64)
        return [SourceImageInput(base64_data=validated)], source_message_id.strip()

    normalized_message_id = source_message_id.strip()
    # 明确指定的消息不可被本条消息中不相关的附图替代。
    current_id = str(current_message.get("message_id") or "").strip() if isinstance(current_message, dict) else ""
    if normalized_message_id and normalized_message_id != current_id:
        found = await find_all_image_inputs_from_message_by_id(ctx, stream_id, normalized_message_id)
        if found is not None:
            return found
        raise ValueError("指定消息中没有可用的参考图片，请核对消息或重新附图")

    if isinstance(current_message, dict):
        current_images = await collect_command_source_image_inputs(
            ctx, stream_id, current_message, explicit_message=bool(normalized_message_id),
        )
        if current_images:
            return current_images, current_id

    raise ValueError("没有找到本条消息或明确引用的图片，请补图或开启聊天取材以继续前图")


async def collect_message_source_images(
    ctx: Any,
    stream_id: str | list[str],
    message: dict[str, Any],
) -> tuple[list[str], str] | None:
    """收集单条消息直接携带及其回复/引用目标中的全部图片。"""

    found = await collect_message_source_image_inputs(ctx, stream_id, message)
    if found is None:
        return None
    source_images, matched_message_id = found
    return [image.base64_data for image in source_images], matched_message_id


async def collect_message_source_image_inputs(
    ctx: Any,
    stream_id: str | list[str],
    message: dict[str, Any],
) -> tuple[list[SourceImageInput], str] | None:
    """收集消息自身及引用目标中的结构化源图。"""

    source_images = await collect_command_source_image_inputs(ctx, stream_id, message)
    if not source_images:
        return None
    return source_images, str(message.get("message_id") or "").strip()


async def collect_command_source_images(
    ctx: Any,
    stream_id: str | list[str],
    message: dict[str, Any],
) -> list[str]:
    """收集 `/绘图 图生图` 命令携带的全部源图片 Base64。

    命令进入插件时消息字典已被主链清理掉二进制，因此本条命令直接附带的（非引用）
    图片需要按 message_id 从入站缓存中取回；引用/回复的图片再额外追加。
    收集顺序为：本条命令直接附带的图片在前，引用消息中的图片在后。
    """

    source_images = await collect_command_source_image_inputs(ctx, stream_id, message)
    return [image.base64_data for image in source_images]


async def collect_command_source_image_inputs(
    ctx: Any,
    stream_id: str | list[str],
    message: dict[str, Any],
    *,
    explicit_message: bool = False,
) -> list[SourceImageInput]:
    """收集 `/绘图 图生图` 命令携带的全部结构化源图。

    命令进入插件时消息字典可能已被主链清理掉二进制，因此优先读取本条消息，
    再从入站缓存或消息查询能力恢复，最后追加引用消息中的图片。
    """

    collected: list[SourceImageInput] = []
    source_image_indexes: dict[str, int] = {}

    def _add(source_images: List[SourceImageInput]) -> None:
        _merge_source_images(collected, source_image_indexes, source_images)

    # 1) 本条命令消息直接附带的图片（非引用）。即使已有一张原图，也要核对其余图片。
    if message.get("session_id") and message["session_id"] not in _normalize_stream_ids(stream_id):
        raise ValueError("引用图片与当前会话不一致")
    message_id = str(message.get("message_id") or "").strip()
    cached = find_all_cached_source_image_inputs(stream_id, message_id)
    hydrated, missing, direct = await asyncio.to_thread(_index_message_images, message, cached[0] if cached else [])
    targets = extract_reply_target_message_ids(message)
    if missing or (message_id and not direct and not cached):
        # 只凭当轮载荷中的哈希不能读取媒体，先核对会话及消息归属。
        stored = await get_message_by_id_for_image_lookup(ctx, stream_id, message_id, available=direct)
        restored = extract_source_images_from_message(stored) if stored else []
        if missing:
            _, missing, direct = await asyncio.to_thread(_index_message_images, hydrated, restored)
            if missing:
                raise ValueError(_MISSING_ATTACHMENT)
        _add(direct)
        _add(restored)
        if stored and not targets:
            targets = extract_reply_target_message_ids(stored)
    else:
        _add(direct or (cached[0] if cached else []))
    if explicit_message and collected:
        return collected

    # 2) 本轮直接回复的图片排在附件之后，不能把这组图片缓存成当前消息的附件。
    visited = {message_id} if message_id else set()
    for target_message_id in targets:
        found = await find_all_image_inputs_from_message_by_id(
            ctx,
            stream_id,
            target_message_id,
            visited,
        )
        if found is not None:
            _add(found[0])

    return collected
