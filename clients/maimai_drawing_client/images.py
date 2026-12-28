# SPDX-FileCopyrightText: 2026 WhiteCloudOL
# SPDX-License-Identifier: MIT

"""严格校验分块协议，保存路径由调用插件明确提供。"""

from hashlib import sha256
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union
import asyncio
import base64
import binascii
import json
import os
import tempfile

from .models import DrawingError, DrawingTransportError
from .transport import DrawingRPC


# 与 MaiBot 1.5 媒体接口一致，32 MiB 帧内给 RPC 消息头和参数封装预留 64 KiB。
RPC_BODY_BYTES = 32 * 1024 * 1024 - 64 * 1024


def encode_sources(images: Sequence[Union[str, bytes]], fields: Optional[Dict[str, Any]] = None) -> List[str]:
    """只负责有界编码；真实图片内容继续交由服务端统一验证。"""
    if not isinstance(images, (list, tuple)) or len(images) > 8:
        raise ValueError("source_images 应为最多 8 张图片的列表或元组")
    remaining = RPC_BODY_BYTES
    if fields:
        remaining -= len(json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    result = []
    for image in images:
        if isinstance(image, bytes):
            size = 4 * ((len(image) + 2) // 3)
            if not size or size > 8 * 1024 * 1024:
                raise ValueError("单张源图编码后不能超过 8 MiB，图片不能为空")
        elif isinstance(image, str) and image and image.isascii() and len(image) <= 8 * 1024 * 1024:
            size = len(image)
        else:
            raise ValueError("源图应为非空图片 bytes 或不超过 8 MiB 的 Base64 文本")
        remaining -= size
        if remaining < 0:
            raise ValueError("源图和参数合计超出 MaiBot 32 MiB 消息限制，请缩小图片或减少数量")
        result.append(base64.b64encode(image).decode("ascii") if isinstance(image, bytes) else image)
    return result


async def read_image(rpc: DrawingRPC, task_id: str, index: int, max_bytes: int) -> bytes:
    return await read_chunks(rpc, "image", {"task_id": task_id, "index": index, "kind": "original"}, max_bytes, task_id)


async def read_reference_image(rpc: DrawingRPC, asset_id: str, asset_version: str, max_bytes: int) -> bytes:
    raw = await read_chunks(rpc, "reference_image", {"asset_id": asset_id, "asset_version": asset_version, "kind": "original"}, max_bytes)
    if await asyncio.to_thread(lambda: sha256(raw).hexdigest()) != asset_version:
        raise DrawingTransportError("参考图片内容与版本校验值不一致")
    return raw


async def read_chunks(rpc: DrawingRPC, endpoint: str, arguments: Dict[str, Any], max_bytes: int,
                      task_id: Optional[str] = None) -> bytes:
    offset, chunks, expected = 0, [], None
    while True:
        response = None
        for attempt in range(3):
            try:
                response = await rpc.call(endpoint, **arguments, offset=offset)
                break
            except DrawingTransportError:
                if attempt == 2:
                    raise
                await asyncio.sleep(0.5)
        if response is None:
            raise DrawingTransportError("未收到图片分块", task_id=task_id)
        if response.get("error") is not None:
            request_id = response.get("request_id", "")
            if not isinstance(request_id, str):
                raise DrawingTransportError("图片响应请求键格式无效", task_id=task_id)
            raise DrawingError(response["error"], task_id=task_id, request_id=request_id)
        try:
            for field in ("task_id", "index", "asset_id"):
                if field in arguments and field in response and (
                    response[field] != arguments[field] or type(response[field]) is not type(arguments[field])
                ):
                    raise ValueError("图片分块与请求对象不一致")
            if "asset_version" in arguments and response.get("version") != arguments["asset_version"]:
                raise ValueError("参考图片版本改变")
            size = response["size"]
            if type(size) is not int or size <= 0:
                raise ValueError("图片大小无效")
            if size > max_bytes:
                raise DrawingError(
                    {"code": "RESULT_TOO_LARGE", "message": "图片超过客户端单张容量限制；可调高限制后读取原任务"},
                    task_id=task_id,
                )
            # 宿主通常按 192 KiB 返回，允许短块，但不能让异常服务无限细分读取。
            if len(chunks) >= 32 + 2 * ((size + 192 * 1024 - 1) // (192 * 1024)):
                raise ValueError("图片分块数量异常")
            identity = (size, response["mime"], response["filename"])
            if expected is not None and identity != expected:
                raise ValueError("图片分块来源或大小改变")
            expected = identity
            if not isinstance(identity[1], str) or identity[1] not in {"image/png", "image/jpeg", "image/webp"}:
                raise ValueError("图片格式无效")
            if not isinstance(identity[2], str) or not identity[2]:
                raise ValueError("图片来源标记无效")
            encoded = response["data"]
            limit = min(size - offset, 192 * 1024)
            if not isinstance(encoded, str) or len(encoded) > 4 * ((limit + 2) // 3):
                raise ValueError("图片分块编码长度无效")
            raw = base64.b64decode(encoded, validate=True)
            if type(response["offset"]) is not int or response["offset"] != offset or not 0 < len(raw) <= 192 * 1024:
                raise ValueError("图片分块偏移或大小无效")
            offset += len(raw)
            if (
                type(response["next_offset"]) is not int
                or response["next_offset"] != offset
                or offset > size
                or type(response["done"]) is not bool
            ):
                raise ValueError("图片分块进度无效")
            if response["done"] != (offset == size):
                raise ValueError("图片分块终止标记无效")
        except (KeyError, TypeError, ValueError, binascii.Error) as exc:
            raise DrawingTransportError(f"图片分块协议错误：{exc}", task_id=task_id) from exc
        chunks.append(raw)
        if response["done"]:
            return await asyncio.to_thread(b"".join, chunks)


def save_bytes(destination: Path, data: bytes, overwrite: bool) -> Path:
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if overwrite:
            temporary.replace(destination)
        else:
            # 排他创建目标，避免“先 exists 再 replace”覆盖并发写入者。
            os.link(temporary, destination)
        return destination
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
