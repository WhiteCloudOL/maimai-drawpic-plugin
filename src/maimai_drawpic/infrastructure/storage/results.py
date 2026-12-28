"""保存审核通过的图片，并提供有界预览与原图读取。"""

from PIL import Image, ImageOps
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from threading import RLock
from typing import Any, Callable, Dict, List, Optional, Set
import base64
import json
import re

from ...domain.errors import ProviderResultError
from ...domain.task_errors import TaskRequestError
from ..media.images import MAX_IMAGE_BYTES, check_image_dimensions, check_output_dimensions, stored_image_format
from ..media.collection import MAX_RESULT_IMAGES, validate_result_images
from .atomic import write_json_atomically
from .retention import ArtifactRetention
from ..concurrency import synchronized


class ImageResultStore:
    def __init__(
        self,
        data_dir: Path,
        protected_tasks: Optional[Callable[[], Set[str]]] = None,
        *,
        runtime_dir: Optional[Path] = None,
    ) -> None:
        self.root = (runtime_dir if runtime_dir is not None else data_dir) / "results"
        self.legacy_root = data_dir / "results"
        self.retention = ArtifactRetention(data_dir, runtime_dir)
        self._lock = RLock()
        self.protected_tasks = protected_tasks

    def _directory(self, task_id: str) -> Path:
        if not isinstance(task_id, str) or not re.fullmatch(r"[a-f0-9]{12}", task_id):
            raise ValueError("任务 ID 格式错误")
        root = self.root
        if not (root / task_id).exists() and (self.legacy_root / task_id).exists():
            root = self.legacy_root
        path = root / task_id
        if (root.is_symlink() or root.is_junction() or path.is_symlink() or path.is_junction()
                or not path.resolve().is_relative_to(root.resolve())):
            raise ValueError("图片目录不安全")
        return path

    @staticmethod
    def _preview(raw: bytes, edge: int, max_bytes: int) -> bytes:
        with Image.open(BytesIO(raw)) as original:
            check_image_dimensions(original)
            original.draft("RGB", (edge, edge))
            has_alpha = "A" in original.getbands() or "transparency" in original.info
            image = ImageOps.exif_transpose(original).convert("RGBA" if has_alpha else "RGB")
            image.thumbnail((edge, edge))
            quality = 85
            while True:
                output = BytesIO()
                image.save(output, format="WEBP", quality=quality, method=4)
                if output.tell() <= max_bytes:
                    return output.getvalue()
                if quality > 45:
                    quality -= 10
                elif image.size == (1, 1):
                    raise ValueError("预览文件大小超出限制")
                else:
                    image.thumbnail((max(1, image.width * 3 // 4), max(1, image.height * 3 // 4)))

    @synchronized
    def save(self, task_id: str, images: List[bytes]) -> int:
        # 先检查目标归属，已有结果不能参与替换或被容量清理。
        directory = self._directory(task_id)
        if directory.exists():
            raise FileExistsError("任务图片目录已存在")
        if not images:
            raise ValueError("任务没有可保存的图片")
        try:
            validate_result_images(images, decode=False)
        except ProviderResultError as exc:
            raise ValueError(str(exc)) from exc
        records = []
        with self.retention.stage_result(directory, self.protected_tasks) as staging:
            for index, raw in enumerate(images):
                extension = stored_image_format(raw)
                filename = f"{index}.{extension}"
                (staging / filename).write_bytes(raw)
                (staging / f"{index}.thumb.webp").write_bytes(self._preview(raw, 320, 15000))
                (staging / f"{index}.preview.webp").write_bytes(self._preview(raw, 1400, 280000))
                with Image.open(BytesIO(raw)) as image:
                    records.append({
                        "file": filename, "width": image.width, "height": image.height,
                        "size": len(raw), "mime": f"image/{extension}",
                    })
            write_json_atomically(staging / "manifest.json", {"images": records})
        return len(records)

    def _records(self, task_id: str) -> List[Dict[str, Any]]:
        """缓存失效不能使整个任务列表失效，单个损坏的清单只报告该任务的读取错误。"""
        try:
            directory = self._directory(task_id)
            path = directory / "manifest.json"
            if path.is_symlink():
                raise ValueError("图片清单路径无效")
            if not path.exists():
                return []
            info = path.stat()
            if info.st_size > 64 * 1024:
                raise ValueError("图片清单过大")
            records = json.loads(path.read_text(encoding="utf-8"))["images"]
            if not isinstance(records, list) or not 1 <= len(records) <= MAX_RESULT_IMAGES:
                raise ValueError("图片清单数量无效")
            expires = datetime.fromtimestamp(info.st_mtime + self.retention.RESULT_MAX_AGE, timezone.utc).isoformat()
            items = []
            for index, entry in enumerate(records):
                if not isinstance(entry, dict) or not isinstance(entry.get("file"), str):
                    raise ValueError("图片清单内容无效")
                filename = entry["file"]
                if not re.fullmatch(rf"{index}\.(?:png|jpg|jpeg|webp)", filename):
                    raise ValueError("图片文件名无效")
                mime = "image/" + filename.split(".")[-1].replace("jpg", "jpeg")
                if entry.get("mime") != mime or any(type(entry.get(key)) is not int for key in ("size", "width", "height")):
                    raise ValueError("图片元数据无效")
                check_output_dimensions(entry["width"], entry["height"])
                source = directory / filename
                if (source.is_symlink() or not source.is_file() or not 0 < entry["size"] <= MAX_IMAGE_BYTES
                        or source.stat().st_size != entry["size"]):
                    raise ValueError("原图不可读或大小不一致")
                items.append({"index": index, "expires_at": expires, "file": filename, "mime": mime,
                              "width": entry["width"], "height": entry["height"], "size": entry["size"]})
            return items
        except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError) as exc:
            raise TaskRequestError("RESULT_UNAVAILABLE", "已保存的图片或清单无法读取，请检查本地缓存") from exc

    @synchronized
    def images(self, task_id: str) -> List[Dict[str, Any]]:
        return [{k: v for k, v in item.items() if k != "file"} for item in self._records(task_id)]

    @synchronized
    def preview(self, task_id: str, index: int = 0, thumbnail: bool = False) -> Dict[str, Any]:
        records = self.images(task_id)
        if not records:
            raise TaskRequestError("RESULT_EXPIRED", "该任务的图片已过期或未保存")
        if type(index) is not int or not 0 <= index < len(records):
            raise ValueError("图片索引无效")
        return self._read_preview(task_id, records[index], thumbnail)

    def task_cards(self, task_ids: List[str]) -> List[Dict[str, Any]]:
        """每个任务只读一次清单，某个缩略图失效时仍返回原图数量。"""
        cards: List[Dict[str, Any]] = []
        for task_id in task_ids:
            card: Dict[str, Any] = {"image_count": 0, "thumbnail": None}
            try:
                with self._lock:
                    images = self.images(task_id)
                    card["image_count"] = len(images)
                    if images:
                        card["thumbnail"] = self._read_preview(task_id, images[0], True)["data_url"]
            except TaskRequestError as exc:
                card["cache_warning"] = str(exc)
            cards.append(card)
        return cards

    def _read_preview(self, task_id: str, original: Dict[str, Any], thumbnail: bool) -> Dict[str, Any]:
        index = original["index"]
        suffix = "thumb" if thumbnail else "preview"
        directory = self._directory(task_id)
        path = directory / f"{index}.{suffix}.webp"
        mime = "image/webp"
        if not path.exists():
            # 历史 JPEG 缓存保留读取能力，后续和 WebP 一起参与容量清理。
            path = directory / f"{index}.{suffix}.jpg"
            mime = "image/jpeg"
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
                raise ValueError("预览文件不可用")
            data = path.read_bytes()
            with Image.open(BytesIO(data)) as image:
                check_image_dimensions(image)
                if Image.MIME.get(image.format) != mime:
                    raise ValueError("预览格式不一致")
                image.load()
                width, height = image.size
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            raise TaskRequestError("RESULT_UNAVAILABLE", "图片预览不可用，请查看原图") from exc
        return {
            "index": index,
            "data_url": f"data:{mime};base64," + base64.b64encode(data).decode("ascii"),
            "width": width, "height": height, "mime": mime, "size": len(data),
            "expires_at": original["expires_at"], "original": original,
        }

    @synchronized
    def original_chunk(self, task_id: str, index: int, offset: int) -> Dict[str, Any]:
        if type(offset) is not int or offset < 0:
            raise ValueError("图片读取偏移无效")
        directory = self._directory(task_id)
        manifest = self._records(task_id)
        if not manifest:
            raise TaskRequestError("RESULT_EXPIRED", "图片结果已清理或不存在")
        if type(index) is not int or not 0 <= index < len(manifest):
            raise ValueError("图片索引无效")
        record = manifest[index]
        filename = record["file"]
        path = directory / filename
        if offset >= record["size"]:
            raise ValueError("图片读取偏移超出文件")
        try:
            with path.open("rb") as handle:
                if offset == 0:
                    with Image.open(handle) as image:
                        if (Image.MIME.get(image.format) != record["mime"]
                                or image.size != (record["width"], record["height"])):
                            raise ValueError("原图与清单不一致")
                handle.seek(offset)
                expected = min(192 * 1024, record["size"] - offset)
                chunk = handle.read(expected)
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            raise TaskRequestError("RESULT_UNAVAILABLE", "原图无法读取或与清单不一致") from exc
        if len(chunk) != expected:
            raise TaskRequestError("RESULT_UNAVAILABLE", "缓存原图分块不完整")
        return {
            "data": base64.b64encode(chunk).decode("ascii"),
            "offset": offset,
            "next_offset": offset + len(chunk),
            "size": record["size"],
            "mime": record["mime"],
            "filename": f"{task_id}-{index + 1}{path.suffix}",
            "done": offset + len(chunk) >= record["size"],
        }

    @synchronized
    def delete_tasks(self, task_ids: Set[str], commit: Callable[[], None]) -> int:
        return self.retention.delete_results(task_ids, commit)

    @synchronized
    def recover_deletions(self, retained: Set[str]) -> int:
        return self.retention.recover_deletions(retained)

    @synchronized
    def cleanup(self, protected: Set[str]) -> Dict[str, int]:
        return self.retention.prune_results(protected)

    @synchronized
    def configure_limits(self, image_max_mb: int, upload_max_mb: int) -> None:
        self.retention.RESULT_MAX_BYTES = image_max_mb * 1024 * 1024
        self.retention.INPUT_MAX_BYTES = upload_max_mb * 1024 * 1024
