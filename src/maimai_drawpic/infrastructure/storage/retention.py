"""运行产物的容量与过期策略，只清理本插件拥有的缓存目录。"""

from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from threading import RLock
from typing import Callable, Dict, Generator, List, Optional, Set, Tuple
from uuid import uuid4
import logging
import os
import re
import shutil
import time

from ..concurrency import synchronized
from ..media.images import validate_image_bytes


class CacheCapacityError(ValueError):
    """缓存中受保护的内容或单次结果超过容量，不应触发上游重绘。"""


class ArtifactRetention:
    INPUT_FILE_LIMIT = 20 * 1024 * 1024
    INPUT_MAX_BYTES = 256 * 1024 * 1024
    INPUT_MAX_FILES = 100
    INPUT_MAX_AGE = 24 * 3600
    RESULT_MAX_BYTES = 300 * 1024 * 1024
    RESULT_MAX_TASKS = 500
    RESULT_MAX_AGE = 30 * 24 * 3600

    def __init__(self, data_dir: Path, runtime_dir: Optional[Path] = None) -> None:
        self.data_dir = data_dir.resolve()
        self.runtime_dir = (runtime_dir if runtime_dir is not None else data_dir).resolve()
        self.result_roots = list(dict.fromkeys((self.runtime_dir / "results", self.data_dir / "results")))
        self._lock = RLock()

    def _owned(self, path: Path, root: Path) -> None:
        if root.is_symlink() or root.is_junction() or not any(
            root.resolve().is_relative_to(owner) for owner in (self.data_dir, self.runtime_dir)
        ):
            raise ValueError("缓存根目录不属于当前插件")
        if path.is_symlink() or path.is_junction() or not path.resolve().is_relative_to(root.resolve()) or path.resolve() == root.resolve():
            raise ValueError("拒绝清理不安全的缓存路径")

    def _remove(self, path: Path, root: Path) -> None:
        # Windows 递归清理前，必须验证最终绝对目标在指定的缓存根目录内。
        self._owned(path, root)
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()

    @contextmanager
    def stage_result(
        self, target: Path, protected_tasks: Optional[Callable[[], Set[str]]] = None,
    ) -> Generator[Path, None, None]:
        """同卷写完原图、预览和清单后一次可见，异常时只移除本次创建的暂存目录。"""
        root = self.result_roots[0]
        if target.parent.resolve() != root or not re.fullmatch(r"[a-f0-9]{12}", target.name):
            raise ValueError("图片目录不属于当前插件")
        self._owned(target, root)
        staging = root / f".saving-{target.name}-{uuid4().hex}"
        staging.mkdir(parents=True)
        cleanup = staging
        try:
            yield staging
            with self._lock:
                self._owned(staging, root)
                self._owned(target, root)
                if target.exists() or target.is_symlink():
                    raise FileExistsError("任务图片目录已存在")
                # 压缩完成后按实际字节数检查。重命名成功前不清理已有结果。
                if self._result_bytes(staging) > self.RESULT_MAX_BYTES:
                    raise CacheCapacityError("单个任务的图片结果超过缓存容量")
                protected = protected_tasks() if protected_tasks is not None else set()
                staging.rename(target)
                cleanup = target
                self.prune_results(protected | {target.name}, admitting=True)
        except BaseException:
            try:
                self._remove(cleanup, root)
            except (OSError, ValueError) as exc:
                logging.getLogger(__name__).warning(
                    "图片暂存清理失败: task_id=%s error_type=%s", target.name, type(exc).__name__,
                )
            raise

    @synchronized
    def delete_results(self, task_ids: Set[str], commit: Callable[[], None]) -> int:
        """先在同一目录暂存，记录成功落盘后才移除原图及所有预览。"""
        staged: List[Tuple[Path, Path]] = []
        try:
            for root in self.result_roots:
                for task_id in task_ids:
                    if not re.fullmatch(r"[a-f0-9]{12}", task_id):
                        raise ValueError("任务 ID 格式错误")
                    path = root / task_id
                    self._owned(path, root)
                    if not path.exists():
                        continue
                    target = root / f".deleting-{task_id}"
                    if not path.is_dir() or path.is_junction() or target.exists() or target.is_symlink():
                        raise ValueError("图片目录异常，请检查后重试")
                    path.rename(target)
                    staged.append((path, target))
            commit()
        except Exception:
            for path, target in reversed(staged):
                target.rename(path)
            raise
        pending = 0
        for _, target in staged:
            try:
                self._remove(target, target.parent)
            except OSError:
                pending += 1
        return pending

    @synchronized
    def recover_deletions(self, retained: Set[str]) -> int:
        """中断后以原子写入的任务文件为准，恢复未提交的目录，清理已提交的目录。"""
        pending = 0
        for root in self.result_roots:
            for staged in root.glob(".deleting-*"):
                task_id = staged.name.removeprefix(".deleting-")
                if not re.fullmatch(r"[a-f0-9]{12}", task_id):
                    continue
                self._owned(staged, root)
                if not staged.is_dir() or staged.is_junction():
                    raise ValueError("任务图片暂存路径异常")
                dest = root / task_id
                if task_id in retained:
                    if dest.exists() or dest.is_symlink():
                        raise ValueError("任务图片恢复目录冲突")
                    staged.rename(dest)
                else:
                    try:
                        self._remove(staged, root)
                    except OSError:
                        pending += 1
        return pending

    @synchronized
    def prune_inputs(self, incoming: int = 0, exclude: Optional[Path] = None) -> Dict[str, int]:
        files: List[Path] = []
        for name in ("inputs", "uploads"):
            root = self.data_dir / name
            if root.is_symlink() or root.is_junction():
                raise ValueError("缓存根目录不能为符号链接")
            if root.exists():
                files.extend(
                    path for path in root.iterdir() if path != exclude and path.is_file() and not path.is_symlink()
                )
        now = time.time()
        removed = 0
        remaining = []
        for path in files:
            stat = path.stat()
            if now - stat.st_mtime > self.INPUT_MAX_AGE:
                self._remove(path, path.parent)
                removed += 1
            else:
                remaining.append((stat.st_mtime, path, stat.st_size))
        remaining.sort(key=lambda item: item[0])
        total = sum(item[2] for item in remaining)
        if incoming > self.INPUT_MAX_BYTES:
            raise ValueError("上传图片超过缓存容量")
        while remaining and (
            total + incoming > self.INPUT_MAX_BYTES or len(remaining) + bool(incoming) > self.INPUT_MAX_FILES
        ):
            _, path, size = remaining.pop(0)
            self._remove(path, path.parent)
            total -= size
            removed += 1
        return {"removed": removed, "bytes": total}

    def _read_input_file(self, path: Path, root: Path) -> bytes:
        self._owned(path, root)
        if path.parent.resolve() != root.resolve():
            raise ValueError("上传文件不属于当前插件")
        try:
            with path.open("rb") as handle:
                raw = handle.read(self.INPUT_FILE_LIMIT + 1)
        except FileNotFoundError:
            raise ValueError("源图片已过期或被清理，请重新上传") from None
        if len(raw) > self.INPUT_FILE_LIMIT:
            raise ValueError("单张源图片不能超过 20 MiB")
        return raw

    @synchronized
    def read_input(self, identifier: str) -> bytes:
        """与接管及容量清理共用锁，仅读取当前实例拥有的文件。"""
        if not isinstance(identifier, str) or not re.fullmatch(r"[a-f0-9]{32}", identifier):
            raise ValueError("源图 ID 无效")
        root = self.data_dir / "inputs"
        return self._read_input_file(root / f"{identifier}.image", root)

    @synchronized
    def claim_input(self, path: Path, digest: str) -> Tuple[str, bytes]:
        """校验、清理配额、原子接管上传共用锁，与其他上传和定时清理互斥。"""
        root = self.data_dir / "uploads"
        raw = self._read_input_file(path, root)
        if sha256(raw).hexdigest() != digest:
            raise ValueError("上传图片大小或校验值异常")
        validate_image_bytes(raw, decode=True)
        identifier = uuid4().hex
        directory = self.data_dir / "inputs"
        if directory.is_symlink() or directory.is_junction():
            raise ValueError("输入缓存目录不安全")
        directory.mkdir(parents=True, exist_ok=True)
        self.prune_inputs(len(raw), exclude=path)
        # 同一数据目录内 rename 不复制图片，不存在先写出双份再释放上传的超额窗口。
        path.replace(directory / f"{identifier}.image")
        return identifier, raw

    @staticmethod
    def _result_bytes(path: Path) -> int:
        """统计实际文件大小，旧版子目录也计入。目录链接和文件链接都不跟随。"""
        pending = [str(path)]
        total = 0
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if entry.is_symlink() or entry.is_junction():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
        return total

    def _result_inventory(self, protected: Set[str]) -> Tuple[List[Path], List[Tuple[float, Path, int]]]:
        """扫描两处结果目录。只读取当前条目的元数据，删除前单独校验完整路径。"""
        expired: List[Path] = []
        remaining: List[Tuple[float, Path, int]] = []
        now = time.time()
        # 新结果放入 SDK 临时目录；兼容读取的旧数据目录缓存共用同一个容量。
        for root in self.result_roots:
            if root.is_symlink() or root.is_junction() or root.resolve().parent not in (self.data_dir, self.runtime_dir):
                raise ValueError("图片缓存根目录不属于当前插件")
            if not root.exists():
                continue
            with os.scandir(root) as entries:
                for entry in entries:
                    if not entry.is_dir(follow_symlinks=False) or entry.is_junction():
                        continue
                    name = entry.name
                    modified = entry.stat(follow_symlinks=False).st_mtime
                    if re.fullmatch(r"\.saving-[a-f0-9]{12}-[a-f0-9]{32}", name):
                        if now - modified > self.INPUT_MAX_AGE:
                            expired.append(Path(entry.path))
                        continue
                    if not re.fullmatch(r"[a-f0-9]{12}", name):
                        continue
                    path = Path(entry.path)
                    if now - modified > self.RESULT_MAX_AGE and name not in protected:
                        expired.append(path)
                        continue
                    remaining.append((modified, path, self._result_bytes(path)))
        return expired, remaining

    @synchronized
    def prune_results(
        self, protected: Set[str], incoming: int = 0, *, admitting: bool = False,
    ) -> Dict[str, int]:
        if incoming > self.RESULT_MAX_BYTES:
            raise CacheCapacityError("单个任务的图片结果超过缓存容量")
        expired, remaining = self._result_inventory(protected)
        if incoming or admitting:
            # 新图片写入失败时，不能白白淘汰仍可查看的作品。
            locked = [size for _, path, size in remaining if path.name in protected]
            if (sum(locked) + incoming > self.RESULT_MAX_BYTES
                    or len(locked) + bool(incoming) > self.RESULT_MAX_TASKS):
                raise CacheCapacityError("图片缓存空间不足，正在使用的结果无法清理")
        for path in expired:
            self._remove(path, path.parent)
        removed = len(expired)
        remaining.sort(key=lambda item: item[0])
        total = sum(item[2] for item in remaining)
        count = len(remaining)
        for _, path, size in remaining:
            if total + incoming <= self.RESULT_MAX_BYTES and count + bool(incoming) <= self.RESULT_MAX_TASKS:
                break
            if path.name in protected:
                continue
            self._remove(path, path.parent)
            total -= size
            count -= 1
            removed += 1
        if total + incoming > self.RESULT_MAX_BYTES or count + bool(incoming) > self.RESULT_MAX_TASKS:
            raise CacheCapacityError("图片缓存空间不足，正在使用的结果无法清理")
        return {"removed": removed, "bytes": total}
