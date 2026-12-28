"""用户持久参考资产，独立于生成图片缓存；所有方法在工作线程调用。"""

from contextlib import contextmanager
from copy import deepcopy
from hashlib import file_digest, sha256
from pathlib import Path
from PIL import Image
from threading import RLock
from typing import Any, Callable, Dict, Generator, List, Optional, Tuple
from uuid import uuid4
import base64
import logging
import os
import re
import tempfile

from ...domain.matching import select_tagged
from ...domain.references import ReferenceImage, normalize_tag
from ...domain.task_errors import TaskRequestError
from ..media.images import stored_image_format, validate_image_bytes
from .atomic import write_json_atomically
from .settings import read_json_file


_OWNED_IMAGE = re.compile(r"[a-f0-9]{32}-[a-f0-9]{64}\.image")
_LOGGER = logging.getLogger(__name__)


class ReferenceAssetReader:
    """单次操作共用一份已校验的图库索引。不同文件即使版本相同也必须各自核验。"""

    def __init__(self, snapshot: Dict[str, Any], load: Callable[[Dict[str, Any]], bytes]) -> None:
        self.entries: Dict[str, Dict[str, Any]] = {item["id"]: item for item in snapshot["assets"]}
        self.default_id: str = snapshot["default_reference_id"]
        self._load = load
        self._content: Dict[str, bytes] = {}

    def select_self(self, tags: List[str], text: str = "", *, context: str = "") -> str:
        own = [item for item in self.entries.values() if item["kind"] == "self"]
        if not own:
            raise ValueError("自我参考图库为空，请先上传参考图片")
        index = select_tagged((item["tags"] for item in own), text, explicit=tags, context=context)
        return own[index]["id"] if index is not None else self.default_id

    def read(self, identifier: str, *, kind: str, role: str = "identity", subject: str = "") -> ReferenceImage:
        if not isinstance(identifier, str) or not re.fullmatch(r"[a-f0-9]{32}", identifier):
            raise ValueError("参考图片 ID 无效")
        item = self.entries.get(identifier)
        if item is None:
            raise TaskRequestError("REFERENCE_NOT_FOUND", "参考图片不存在，请重新选择")
        if item["kind"] != kind:
            raise ValueError("参考图片不存在或用途归属错误")
        raw = self._content.setdefault(item["version"], self._load(item))
        return ReferenceImage(raw, kind, role, subject, asset_id=identifier, version=item["version"], note=item["prompt"])


class ReferenceAssetStore:
    MAX_BYTES = 128 * 1024 * 1024
    MAX_ASSETS = 100
    MAX_ASSET_BYTES = 20 * 1024 * 1024

    def __init__(self, data_dir: Path) -> None:
        self.root = data_dir / "reference_assets"
        self.index = self.root / "index.json"
        self.lock = RLock()

    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            if self.root.is_symlink() or self.root.is_junction() or self.index.is_symlink() or self.index.is_junction():
                raise ValueError("参考图库目录或索引路径无效")
            if not self.index.exists():
                if self.root.exists() and any(_OWNED_IMAGE.fullmatch(path.name) for path in self.root.glob("*.image")):
                    raise ValueError("参考图库索引缺失，已保留图片文件，请恢复索引后重试")
                return {"schema_version": 1, "revision": 0, "default_reference_id": "", "assets": []}
            if not self.index.is_file() or self.index.stat().st_size > 4 * 1024 * 1024:
                raise ValueError("参考图库索引文件无效")
            result = read_json_file(self.index)
            if (not isinstance(result, dict) or set(result) != {"schema_version", "revision", "default_reference_id", "assets"}
                    or type(result["schema_version"]) is not int or result["schema_version"] != 1):
                raise ValueError("参考图库索引格式错误，已保留原件")
            if (type(result["revision"]) is not int or result["revision"] < 0 or not isinstance(result["assets"], list)
                    or len(result["assets"]) > self.MAX_ASSETS or not isinstance(result["default_reference_id"], str)):
                raise ValueError("参考图库索引内容错误")
            seen = set()
            for item in result["assets"]:
                fields = {"id", "name", "tags", "kind", "version", "size"}
                if not isinstance(item, dict) or set(item) not in (fields, fields | {"prompt"}):
                    raise ValueError("参考图片索引字段错误")
                self._path(item["id"], item["version"])
                if (item["id"] in seen or item["kind"] not in ("self", "preset")
                        or type(item["size"]) is not int or not 0 < item["size"] <= self.MAX_ASSET_BYTES):
                    raise ValueError("参考图片索引不一致")
                self._metadata(item["name"], item["tags"])
                item["prompt"] = self._prompt(item.get("prompt", ""))
                seen.add(item["id"])
            if sum(item["size"] for item in result["assets"]) > self.MAX_BYTES:
                raise ValueError("参考图库索引总容量超过 128 MiB")
            own = [item["id"] for item in result["assets"] if item["kind"] == "self"]
            if (own and result["default_reference_id"] not in own) or (not own and result["default_reference_id"]):
                raise ValueError("默认自我参考图无效")
            return result

    def _path(self, identifier: str, version: str) -> Path:
        if not isinstance(identifier, str) or not re.fullmatch(r"[a-f0-9]{32}", identifier):
            raise ValueError("参考图片 ID 无效")
        if not isinstance(version, str) or not re.fullmatch(r"[a-f0-9]{64}", version):
            raise ValueError("参考图片版本无效")
        path = self.root / f"{identifier}-{version}.image"
        if (self.root.is_symlink() or self.root.is_junction() or path.is_symlink() or path.is_junction()
                or not path.resolve().is_relative_to(self.root.resolve())):
            raise ValueError("参考图片不属于当前插件")
        return path

    @staticmethod
    def _prompt(prompt: str) -> str:
        if not isinstance(prompt, str) or len(prompt) > 500:
            raise ValueError("参考提示词最多 500 个字符")
        return prompt.strip()

    @staticmethod
    def _metadata(name: str, tags: List[str]) -> List[str]:
        if not isinstance(name, str) or not name.strip() or len(name) > 80:
            raise ValueError("参考图片名称必须是 1～80 个字符")
        if not isinstance(tags, list) or len(tags) > 32 or any(not isinstance(tag, str) or len(tag) > 80 for tag in tags):
            raise ValueError("参考 tag 格式或数量无效")
        unique: Dict[str, str] = {}
        for tag in tags:
            if tag.strip():
                unique.setdefault(normalize_tag(tag), tag.strip())
        return list(unique.values())

    def update(self, *, revision: int, operation: str, asset_id: str = "", name: str = "", tags: Optional[List[str]] = None,
               kind: str = "self", raw: Optional[bytes] = None, referenced_ids: Optional[List[str]] = None,
               position: Optional[int] = None, prompt: Optional[str] = None) -> Dict[str, Any]:
        with self.lock:
            current = self.snapshot()
            if type(revision) is not int or revision != current["revision"]:
                raise ValueError("图库已被修改，请刷新后重试")
            target = next((item for item in current["assets"] if item["id"] == asset_id), None)
            written_path: Optional[Path] = None
            if operation == "save":
                if asset_id and target is None:
                    raise ValueError("参考图片不存在")
                clean_tags = self._metadata(name, tags if tags is not None else [])
                clean_prompt = self._prompt(prompt if prompt is not None else target["prompt"] if target else "")
                if kind not in {"self", "preset"} or target and target["kind"] != kind:
                    raise ValueError("参考图片用途归属不可修改")
                if raw is not None:
                    if len(raw) > self.MAX_ASSET_BYTES:
                        raise ValueError("单张参考图片不能超过 20 MiB")
                    validate_image_bytes(raw, decode=True)
                    stored_image_format(raw)
                    # 为尚未恢复的图片保留原有容量，允许多张文件缺失时逐张替换。
                    total = sum(item["size"] for item in current["assets"] if item is not target) + len(raw)
                    if total > self.MAX_BYTES or target is None and len(current["assets"]) >= self.MAX_ASSETS:
                        raise ValueError("参考图库最多 100 张、总容量 128 MiB")
                    version, size = sha256(raw).hexdigest(), len(raw)
                elif target is not None:
                    version, size = target["version"], target["size"]
                else:
                    raise ValueError("新增参考图片需要上传真实图片")
                identifier = asset_id or uuid4().hex
                item = {"id": identifier, "name": name.strip(), "tags": clean_tags, "kind": kind, "version": version,
                        "size": size, "prompt": clean_prompt}
                if raw is not None:
                    self.root.mkdir(parents=True, exist_ok=True)
                    destination = self._path(identifier, version)
                    if target is None or target["version"] != version:
                        written_path = destination
                    temporary_path = None
                    try:
                        with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as temporary:
                            temporary_path = Path(temporary.name)
                            temporary.write(raw)
                            temporary.flush()
                            os.fsync(temporary.fileno())
                        temporary_path.replace(destination)
                    finally:
                        if temporary_path is not None:
                            temporary_path.unlink(missing_ok=True)
                if target:
                    current["assets"][current["assets"].index(target)] = item
                else:
                    current["assets"].append(item)
                if kind == "self" and not current["default_reference_id"]:
                    current["default_reference_id"] = identifier
            elif operation in {"default", "delete", "move"}:
                if target is None:
                    raise ValueError("参考图片不存在")
                if operation == "default":
                    if target["kind"] != "self":
                        raise ValueError("默认自我参考必须属于自我图库")
                    current["default_reference_id"] = asset_id
                elif operation == "move":
                    if type(position) is not int or not 0 <= position < len(current["assets"]):
                        raise ValueError("参考图片排序位置无效")
                    current["assets"].remove(target)
                    current["assets"].insert(position, target)
                else:
                    if asset_id in (referenced_ids or []):
                        raise ValueError("图片仍被自我配置或图生图预设引用，请先解除引用")
                    current["assets"].remove(target)
                    if current["default_reference_id"] == asset_id:
                        current["default_reference_id"] = next((item["id"] for item in current["assets"] if item["kind"] == "self"), "")
            else:
                raise ValueError("未知图库操作")
            current["revision"] += 1
            try:
                write_json_atomically(self.index, current)
            except BaseException:
                if written_path is not None:
                    written_path.unlink(missing_ok=True)
                raise
            # 索引提交后才清理失去引用的版本；在途任务已持有读取的真实字节。
            keep = {self._path(item["id"], item["version"]).name for item in current["assets"]}
            for path in self.root.glob("*.image"):
                if path.name not in keep and _OWNED_IMAGE.fullmatch(path.name) and not path.is_symlink() and path.is_file():
                    try:
                        path.unlink(missing_ok=True)
                    except OSError as exc:
                        _LOGGER.warning("参考图库已保存，旧图片清理失败: file=%s reason=%s", path.name, type(exc).__name__)
            return deepcopy(current)

    def validate_bindings(self, bindings: Dict[Tuple[str, str], bool]) -> None:
        """在同一图库版本验证 ID 和归属。只读取启用中的原图。"""
        with self.lock:
            entries = {item["id"]: item for item in self.snapshot()["assets"]}
            for (identifier, kind), active in bindings.items():
                item = entries.get(identifier)
                if item is None or item["kind"] != kind:
                    raise ValueError("参考图片不存在或用途归属错误")
                if active:
                    self._read_content(item)

    @contextmanager
    def reader(self) -> Generator[ReferenceAssetReader, None, None]:
        """读锁覆盖选图和原图校验，释放后不再持有临时索引和原图缓存。"""
        with self.lock:
            yield ReferenceAssetReader(self.snapshot(), self._read_content)

    def read(self, identifier: str, *, kind: str, role: str = "identity", subject: str = "") -> ReferenceImage:
        with self.reader() as reader:
            return reader.read(identifier, kind=kind, role=role, subject=subject)

    def _read_content(self, item: Dict[str, Any]) -> bytes:
        try:
            path = self._path(item["id"], item["version"])
            if path.stat().st_size != item["size"]:
                raise TaskRequestError("REFERENCE_UNAVAILABLE", "参考图片大小与索引版本不一致，请替换图片")
            with path.open("rb") as handle:
                raw = handle.read(item["size"] + 1)
        except FileNotFoundError:
            raise TaskRequestError("REFERENCE_NOT_FOUND", "参考图片文件缺失，请替换图片或恢复原文件") from None
        except OSError as exc:
            raise TaskRequestError("REFERENCE_UNAVAILABLE", "参考图片无法读取，请检查文件权限") from exc
        if len(raw) != item["size"] or sha256(raw).hexdigest() != item["version"]:
            raise TaskRequestError("REFERENCE_UNAVAILABLE", "参考图片内容与索引版本不一致，请替换图片")
        return validate_image_bytes(raw)

    def select_self(self, tags: List[str], text: str = "", *, context: str = "") -> str:
        with self.reader() as reader:
            return reader.select_self(tags, text, context=context)

    def original_chunk(self, identifier: str, version: str, offset: int) -> Dict[str, Any]:
        """固定资产版本读取原图；更新、替换后拒绝混合不同版本的分块。"""
        with self.lock:
            path = self._path(identifier, version)
            item = next((item for item in self.snapshot()["assets"] if item["id"] == identifier), None)
            if item is None:
                raise TaskRequestError("REFERENCE_NOT_FOUND", "参考图片不存在")
            if item["version"] != version:
                raise TaskRequestError("REFERENCE_VERSION_CONFLICT", "参考图片已被替换，请重新读取图片信息后再下载")
            if type(offset) is not int or not 0 <= offset < item["size"]:
                raise ValueError("参考图片读取偏移无效")
            try:
                if path.stat().st_size != item["size"]:
                    raise ValueError("大小不一致")
                with path.open("rb") as handle:
                    if offset == 0 and file_digest(handle, "sha256").hexdigest() != version:
                        raise ValueError("版本不一致")
                    handle.seek(0)
                    with Image.open(handle) as image:
                        mime = Image.MIME.get(image.format, "")
                    if mime not in {"image/png", "image/jpeg", "image/webp"}:
                        raise ValueError("格式不支持")
                    handle.seek(offset)
                    expected = min(192 * 1024, item["size"] - offset)
                    chunk = handle.read(expected)
                    if len(chunk) != expected:
                        raise ValueError("分块不完整")
            except FileNotFoundError:
                raise TaskRequestError("REFERENCE_NOT_FOUND", "参考图片文件缺失，请替换图片或恢复原文件") from None
            except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
                raise TaskRequestError("REFERENCE_UNAVAILABLE", "参考图片无法读取，请检查或替换原图") from exc
            extension = "jpg" if mime == "image/jpeg" else mime.split("/", 1)[1]
            return {"asset_id": identifier, "version": version, "data": base64.b64encode(chunk).decode("ascii"),
                    "offset": offset, "next_offset": offset + len(chunk), "size": item["size"], "mime": mime,
                    "filename": f"{identifier}.{extension}", "done": offset + len(chunk) == item["size"]}
