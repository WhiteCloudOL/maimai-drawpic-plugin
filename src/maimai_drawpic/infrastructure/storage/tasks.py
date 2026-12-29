from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import wraps
from pathlib import Path
from threading import RLock
from typing import Any, Callable, Dict, List, Literal, Optional, Set
from uuid import uuid4
import re

from .atomic import write_json_atomically
from .quotas import QuotaSettlement
from .settings import read_json_file
from ..http import sanitize_provider_text
from ...domain.task_errors import TaskRequestError, delivery_status, delivery_unconfirmed_message, task_error


DrawTaskStatus = Literal["pending", "running", "completed", "failed", "rejected"]
DrawTaskType = Literal["draw", "edit_image"]


def _local_timestamp(raw: str) -> datetime:
    """历史记录按本地时间比较，带时区的时间戳先换算为同一时区。"""
    value = datetime.fromisoformat(raw)
    return value.astimezone().replace(tzinfo=None) if value.tzinfo is not None else value


def _synchronized(method):
    """允许事件循环与存储工作线程共享同一份任务状态。"""

    @wraps(method)
    def locked(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return locked


@dataclass(slots=True)
class DrawTaskRecord:
    """绘图后台任务记录。"""

    task_id: str
    session_key: str
    stream_id: str
    task_type: DrawTaskType
    prompt: str
    model: str
    provider: str
    status: DrawTaskStatus = "pending"
    message: str = ""
    sent_count: int = 0
    result_count: int = 0
    generated_count: int = 0
    expected_delivery_count: int = 0
    delivery_unconfirmed: bool = False
    persistence_pending: bool = False
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)
    last_status_query_at: datetime | None = None
    submission: Dict[str, Any] = field(default_factory=dict)
    error: Optional[Dict[str, Any]] = None
    quota_reservation_id: str = field(default="", repr=False)

    @property
    def delivery(self) -> str:
        return delivery_status(
            requested=bool(self.stream_id), status=self.status, sent_count=self.sent_count,
            expected_count=self.expected_delivery_count, unconfirmed=self.delivery_unconfirmed, error=self.error,
        )


class DrawTaskStore:
    """管理插件内部后台绘图任务状态。"""

    MAX_TASK_RECORDS = 500

    def __init__(
        self, path: Path, logger: Any | None = None, *, sanitize: Callable[[str], str] = sanitize_provider_text,
        flush_quota: Optional[Callable[[], None]] = None,
    ) -> None:
        self._lock = RLock()
        self.path = path
        self.logger = logger
        self.sanitize_message = sanitize
        self._flush_quota = flush_quota
        self._tasks: dict[str, DrawTaskRecord] = {}
        self._load_failed = False
        self._latest_task_id_by_session: dict[str, str] = {}

    def bind_logger(self, logger: Any | None) -> None:
        """绑定运行期 logger。"""

        self.logger = logger

    @staticmethod
    def resolve_session_key(
        stream_id: str,
        user_id: str = "",
        group_id: str = "",
        platform: str = "qq",
    ) -> str:
        """生成任务归属的稳定会话键。"""

        normalized_platform = platform.strip() or "qq"
        normalized_group_id = group_id.strip()
        normalized_user_id = user_id.strip()
        normalized_stream_id = stream_id.strip()

        if normalized_group_id:
            if normalized_user_id:
                return f"{normalized_platform}:group:{normalized_group_id}:user:{normalized_user_id}"
            return f"{normalized_platform}:group:{normalized_group_id}"
        if normalized_user_id:
            return f"{normalized_platform}:user:{normalized_user_id}"
        return f"{normalized_platform}:stream:{normalized_stream_id}"

    @_synchronized
    def load(self) -> None:
        """从本地文件加载后台绘图任务。"""

        if not self.path.exists():
            self._load_failed = False
            self._tasks = {}
            self._latest_task_id_by_session = {}
            return

        # Refuse every subsequent write until a complete valid load succeeds.
        # Unload cleanup must not replace the malformed file with empty state.
        self._load_failed = True
        try:
            raw_data = read_json_file(self.path)
        except (OSError, ValueError) as exc:
            raise ValueError("绘图任务文件无法读取，请从备份恢复；未清空幂等记录") from exc

        if not isinstance(raw_data, dict):
            raise ValueError("绘图任务文件格式错误；未清空幂等记录")

        normalized_tasks: dict[str, DrawTaskRecord] = {}
        raw_tasks = raw_data.get("tasks")
        if not isinstance(raw_tasks, dict):
            raise ValueError("绘图任务集合格式错误；未清空幂等记录")
        request_ids: set[str] = set()
        quota_reservations: set[str] = set()
        for task_id, task_payload in raw_tasks.items():
            record = self._deserialize_record(task_id, task_payload)
            if record is None:
                raise ValueError("绘图任务记录无效；未清空幂等记录")
            request_id = record.submission.get("request_id")
            if request_id:
                if request_id in request_ids:
                    raise ValueError("绘图任务请求键重复；未清空幂等记录")
                request_ids.add(request_id)
            if record.quota_reservation_id:
                if record.quota_reservation_id in quota_reservations:
                    raise ValueError("绘图任务额度凭据重复，已保留原件")
                quota_reservations.add(record.quota_reservation_id)
            normalized_tasks[task_id] = record
        if not isinstance(raw_data.get("latest_task_id_by_session", {}), dict):
            raise ValueError("绘图任务索引格式错误；未清空幂等记录")

        self._tasks = normalized_tasks
        changed = False
        for record in self._tasks.values():
            safe_message = self.sanitize_message(record.message)
            changed = changed or safe_message != record.message
            record.message = safe_message
            if record.error is not None:
                safe_error = self.sanitize_message(record.error["message"])
                changed = changed or safe_error != record.error["message"]
                record.error["message"] = safe_error
        self._prune_tasks()
        self._load_failed = False
        if changed:
            self.save()

    @_synchronized
    def save(self) -> None:
        """保存后台绘图任务到本地文件。"""

        if self._load_failed:
            raise ValueError("绘图任务文件尚未恢复，拒绝覆盖原件或接受新任务；未清空幂等记录")
        serialized_tasks = {
            task_id: self._serialize_record(record, for_storage=True)
            for task_id, record in self._tasks.items()
        }
        payload = {
            "tasks": serialized_tasks,
            "latest_task_id_by_session": self._latest_task_id_by_session,
        }
        write_json_atomically(self.path, payload, None)
        for task_id, record in tuple(self._tasks.items()):
            if record.persistence_pending:
                self._tasks[task_id] = replace(record, persistence_pending=False)

    @_synchronized
    def defer_terminal(self, task_id: str, **changes: Any) -> None:
        """Keep the known outcome queryable when disk is unavailable.

        A later save persists this exact outcome. A process crash before recovery
        still leaves the old durable state; restart must never replay that task.
        """
        record = self._tasks.get(task_id)
        if record is None:
            return
        if changes.get("status") not in {"completed", "failed", "rejected"}:
            raise ValueError("只能保留待落盘的终态")
        changes = dict(changes)
        changes["message"] = self.sanitize_message(changes["message"])
        if changes.get("error") is not None:
            changes["error"] = {**changes["error"], "message": self.sanitize_message(changes["error"]["message"])}
        self._tasks[task_id] = replace(record, **changes, persistence_pending=True, updated_at=datetime.now())

    @_synchronized
    def has_pending_terminal(self) -> bool:
        return any(record.persistence_pending for record in self._tasks.values())

    @_synchronized
    def retry_pending_terminal(self) -> None:
        if not self.has_pending_terminal():
            return
        try:
            self.save()
        except OSError:
            # The original failure was logged. Polling must remain useful even
            # during a prolonged outage and must not flood the log.
            pass

    def get_task_count(self) -> int:
        """返回当前缓存中的任务数量。"""

        return len(self._tasks)

    @staticmethod
    def new_task_id() -> str:
        return uuid4().hex[:12]

    @_synchronized
    def create_task(
        self,
        *,
        session_key: str,
        stream_id: str,
        task_type: DrawTaskType,
        prompt: str,
        model: str,
        provider: str,
        message: str,
        submission: Optional[Dict[str, Any]] = None,
        active_limit: int = 0,
        task_id: str = "",
        quota_reservation_id: str = "",
    ) -> DrawTaskRecord:
        """创建任务记录。"""

        # 同一个插件实例的所有入口及重载前后服务在同一把锁下申请执行名额。
        active = sum(item.status in {"pending", "running"} for item in self._tasks.values())
        if active_limit and active >= active_limit:
            raise TaskRequestError(
                "CONCURRENCY_LIMIT", f"已有 {active_limit} 个绘图任务正在执行，请等待完成后再提交", retry_submit=True,
            )
        if active + sum(item.persistence_pending for item in self._tasks.values()) >= self.MAX_TASK_RECORDS:
            raise ValueError("活动任务记录已满，请等待现有任务结束")
        task_id = task_id or self.new_task_id()
        if not re.fullmatch(r"[a-f0-9]{12}", task_id) or task_id in self._tasks:
            raise ValueError("绘图任务编号无效或重复")
        if quota_reservation_id and (
            not re.fullmatch(r"[a-f0-9]{32}", quota_reservation_id)
            or any(item.quota_reservation_id == quota_reservation_id for item in self._tasks.values())
        ):
            raise ValueError("绘图任务额度凭据无效或重复")
        record = DrawTaskRecord(
            task_id=task_id,
            session_key=session_key.strip(),
            stream_id=stream_id.strip(),
            task_type=task_type,
            prompt="",
            model=model,
            provider=provider,
            message=self.sanitize_message(message),
            submission=dict(submission or {}),
            quota_reservation_id=quota_reservation_id,
        )
        previous_tasks = dict(self._tasks)
        previous_latest = dict(self._latest_task_id_by_session)
        self._tasks[task_id] = record
        self._latest_task_id_by_session[record.session_key] = task_id
        try:
            self._prune_tasks()
            self.save()
        except Exception:
            # 持久化未成功不能留下可被幂等查询误认成已受理的内存记录。
            self._tasks = previous_tasks
            self._latest_task_id_by_session = previous_latest
            raise
        return record

    @_synchronized
    def quota_settlements(self) -> Dict[str, QuotaSettlement]:
        """提取已落盘的额度结论。重启中断、无明确投递结论的历史任务不补退。"""

        outcomes: Dict[str, QuotaSettlement] = {}
        for record in self._tasks.values():
            token = record.quota_reservation_id
            if not token or record.persistence_pending or record.status in {"pending", "running"}:
                continue
            code = record.error.get("code") if record.error else ""
            if record.sent_count > 0:
                outcomes[token] = "charge"
            elif code != "RESTART_UNCONFIRMED" and (
                record.status in {"failed", "rejected"}
                or record.status == "completed" and record.delivery_unconfirmed
            ):
                outcomes[token] = "refund"
        return outcomes

    @_synchronized
    def mark_interrupted(self) -> int:
        """一次性标记重启前未终结的任务，避免逐条重写整个历史。"""
        previous = self._tasks
        interrupted = {
            key: replace(
                record, status="failed", message="插件已重启，旧任务结果待确认，请先核对提供商记录",
                error=task_error("RESTART_UNCONFIRMED", "插件重启中断本地等待，未自动重新提交"),
                updated_at=datetime.now(),
            )
            for key, record in previous.items() if record.status in {"pending", "running"}
        }
        if interrupted:
            self._tasks = {**previous, **interrupted}
            try:
                self.save()
            except Exception:
                self._tasks = previous
                raise
        return len(interrupted)

    @_synchronized
    def validate_deletion(self, task_ids: Set[str]) -> None:
        for task_id in task_ids:
            record = self._tasks.get(task_id)
            if record is None:
                raise ValueError("任务列表已变化，请刷新后重试")
            if record.status not in {"completed", "failed", "rejected"} or record.persistence_pending:
                raise ValueError("只能删除已结束且保存完成的任务")

    @_synchronized
    def delete_finished(self, task_ids: Set[str]) -> None:
        """在同一次落盘中移除任务、请求键并重建最近任务索引。"""
        self.validate_deletion(task_ids)
        self._settle_before_removal(task_ids)
        previous_tasks, previous_latest = self._tasks, self._latest_task_id_by_session
        self._tasks = {key: value for key, value in previous_tasks.items() if key not in task_ids}
        self._prune_tasks()
        try:
            self.save()
        except Exception:
            self._tasks, self._latest_task_id_by_session = previous_tasks, previous_latest
            raise

    @_synchronized
    def find_request(self, request_id: str) -> Optional[Dict[str, Any]]:
        """映射与任务在同一原子文件中，保留期与任务记录一致。"""
        return next(
            (
                self._serialize_record(item)
                for item in self._tasks.values()
                if item.submission.get("request_id") == request_id
            ),
            None,
        )

    @_synchronized
    def retained_task_ids(self) -> Set[str]:
        return set(self._tasks)

    def get_task(self, task_id: str) -> DrawTaskRecord | None:
        """根据任务 ID 获取任务。"""

        return self._tasks.get(task_id.strip())

    def get_latest_task(self, session_key: str, *, stream_id: Optional[str] = None) -> DrawTaskRecord | None:
        """群号和用户相同但宿主会话不同的任务必须分开查询。"""
        key = session_key.strip()
        latest = self._tasks.get(self._latest_task_id_by_session.get(key, ""))
        if stream_id is None or latest is not None and latest.stream_id == stream_id:
            return latest
        return max(
            (task for task in reversed(self._tasks.copy().values())
             if task.session_key == key and task.stream_id == stream_id),
            key=lambda task: task.created_at, default=None,
        )

    @_synchronized
    def task_snapshot(self, task_id: str) -> Optional[Dict[str, Any]]:
        """只复制正在查询的任务，避免每次轮询遍历全部记录。"""
        task = self._tasks.get(task_id)
        return self._serialize_record(task) if task is not None else None

    @_synchronized
    def update_task(
        self,
        task_id: str,
        *,
        status: DrawTaskStatus,
        message: str,
        sent_count: int | None = None,
        model: str | None = None,
        provider: str | None = None,
        result_count: int | None = None,
        error: Optional[Dict[str, Any]] = None,
        generated_count: Optional[int] = None,
        expected_delivery_count: Optional[int] = None,
        delivery_unconfirmed: Optional[bool] = None,
        task_type: Optional[str] = None,
        prepared_references: Optional[Dict[str, Any]] = None,
    ) -> DrawTaskRecord | None:
        """更新任务状态；任务不存在时返回 None 而非抛出 KeyError。"""

        record = self._tasks.get(task_id)
        if record is None:
            self._log_warning("更新任务状态时未找到 task_id=%s，可能已被配置重载清理", task_id)
            return None
        if record.status in {"completed", "failed", "rejected"} and status in {"pending", "running"}:
            self._log_warning("忽略迟到的任务进度更新: task_id=%s status=%s", task_id, status)
            return record
        previous = record
        record = replace(record)
        record.status = status
        record.message = self.sanitize_message(message)
        if task_type is not None:
            if task_type not in {"draw", "edit_image"} or record.generated_count and task_type != record.task_type:
                raise ValueError("任务模式只能在生成前确定")
            record.task_type = task_type
        if prepared_references is not None and record.submission:
            # 任务详情展示实际准备的输入，保留原始请求及其幂等签名。
            record.submission = {**record.submission, "prepared_references": prepared_references}
        if error is not None:
            record.error = {**error, "message": self.sanitize_message(error["message"])}
        if result_count is not None:
            record.result_count = result_count
        if generated_count is not None:
            record.generated_count = generated_count
        if expected_delivery_count is not None:
            record.expected_delivery_count = expected_delivery_count
        if delivery_unconfirmed is not None:
            record.delivery_unconfirmed = delivery_unconfirmed
        if sent_count is not None:
            record.sent_count = sent_count
        if model is not None:
            record.model = model.strip()
        if provider is not None:
            record.provider = provider.strip()
        record.updated_at = datetime.now()
        self._tasks[task_id] = record
        try:
            self.save()
        except Exception:
            self._tasks[task_id] = previous
            raise
        return record

    @_synchronized
    def mark_status_queried(self, task_id: str) -> DrawTaskRecord | None:
        """记录一次状态查询；任务不存在时返回 None 而非抛出 KeyError。"""

        record = self._tasks.get(task_id)
        if record is None:
            self._log_warning("记录状态查询时未找到 task_id=%s，可能已被配置重载清理", task_id)
            return None
        # 查询时间随下一次任务写入保存，轮询不单独重写整份任务和幂等记录。
        record = replace(record, last_status_query_at=datetime.now())
        self._tasks[task_id] = record
        return record

    @staticmethod
    def _summary(record: DrawTaskRecord) -> Dict[str, Any]:
        """列表查询使用独立的公开字段，不遍历每条任务的提示词和内部提交参数。"""
        return {
            "task_id": record.task_id, "task_type": record.task_type, "status": record.status,
            "provider": record.provider, "model": record.model, "message": record.message,
            "sent_count": record.sent_count, "result_count": record.result_count,
            "generated_count": record.generated_count, "expected_delivery_count": record.expected_delivery_count,
            "delivery_unconfirmed": record.delivery_unconfirmed, "persistence_pending": record.persistence_pending,
            "created_at": record.created_at.isoformat(), "updated_at": record.updated_at.isoformat(),
            "last_status_query_at": record.last_status_query_at.isoformat() if record.last_status_query_at else None,
            "error": dict(record.error) if record.error is not None else None,
        }

    @classmethod
    def _serialize_record(cls, record: DrawTaskRecord, *, for_storage: bool = False) -> Dict[str, Any]:
        """持锁写盘期间可直接引用提交参数，返回给调用方的快照须独立。"""
        payload = cls._summary(record)
        payload.update(
            session_key=record.session_key, stream_id=record.stream_id, prompt=record.prompt,
            submission=record.submission if for_storage else deepcopy(record.submission),
        )
        if for_storage:
            payload["persistence_pending"] = False
            if record.quota_reservation_id:
                payload["quota_reservation_id"] = record.quota_reservation_id
        return payload

    @_synchronized
    def summaries(self) -> List[Dict[str, Any]]:
        return [
            {**self._summary(record), "origin": record.submission.get("origin", "")}
            for record in self._tasks.values()
        ]

    @_synchronized
    def snapshot(self) -> list[dict[str, Any]]:
        """返回独立快照，查询过程中不修改任务或触发磁盘写入。"""
        return [self._serialize_record(record) for record in self._tasks.values()]

    @staticmethod
    def _deserialize_record(task_id: str, payload: Any) -> DrawTaskRecord | None:
        """反序列化任务记录。"""

        if not isinstance(payload, dict):
            return None
        if not re.fullmatch(r"[a-f0-9]{12}", task_id) or payload.get("task_id", task_id) != task_id:
            return None
        quota_reservation_id = payload.get("quota_reservation_id", "")
        if not isinstance(quota_reservation_id, str) or (
            quota_reservation_id and not re.fullmatch(r"[a-f0-9]{32}", quota_reservation_id)
        ):
            return None
        status = payload.get("status", "pending")
        task_type = payload.get("task_type", "draw")
        if not isinstance(status, str) or status not in {"pending", "running", "completed", "failed", "rejected"}:
            return None
        if not isinstance(task_type, str) or task_type not in {"draw", "edit_image"}:
            return None
        if any(not isinstance(payload.get(key), str) for key in ("created_at", "updated_at")):
            return None
        if payload.get("last_status_query_at") is not None and not isinstance(payload["last_status_query_at"], str):
            return None
        for key in ("session_key", "stream_id", "model", "provider", "message"):
            if key in payload and not isinstance(payload[key], str):
                return None
        for key in ("sent_count", "result_count", "generated_count", "expected_delivery_count"):
            if key in payload and (type(payload[key]) is not int or payload[key] < 0):
                return None
        if "delivery_unconfirmed" in payload and type(payload["delivery_unconfirmed"]) is not bool:
            return None
        # Old task files have no submission mapping. A present mapping must never
        # silently discard the key/signature pair protecting against repeat work.
        submission = payload.get("submission", {})
        if not isinstance(submission, dict):
            return None
        if submission:
            if any(not isinstance(submission.get(key), str) or not submission[key].strip()
                   for key in ("request_id", "signature")):
                return None
            if any(key in submission and not isinstance(submission[key], str)
                   for key in ("origin", "prompt", "style")):
                return None
        error = payload.get("error")
        if error is not None and (
            not isinstance(error, dict)
            or not isinstance(error.get("code"), str)
            or not isinstance(error.get("message"), str)
            or any(key in error and type(error[key]) is not bool for key in ("retry_query", "retry_submit"))
        ):
            return None

        try:
            created_at = _local_timestamp(payload["created_at"])
            updated_at = _local_timestamp(payload["updated_at"])
            last_status_query_raw = payload.get("last_status_query_at")
            last_status_query_at = (
                _local_timestamp(last_status_query_raw)
                if isinstance(last_status_query_raw, str) and last_status_query_raw.strip()
                else None
            )
            # 2.3.1 及以前把零回执记录为失败；读取时只纠正已明确标记的投递结果。
            message = str(payload.get("message") or "")
            if status == "failed" and payload.get("delivery_unconfirmed") and error and error["code"] == "DELIVERY_UNCONFIRMED":
                status = "completed"
                message = delivery_unconfirmed_message(payload.get("sent_count", 0))
            return DrawTaskRecord(
                task_id=str(payload.get("task_id") or task_id).strip(),
                session_key=str(payload.get("session_key") or "").strip(),
                stream_id=str(payload.get("stream_id") or "").strip(),
                task_type=task_type,
                prompt="",
                model=str(payload.get("model") or "").strip(),
                provider=str(payload.get("provider") or "").strip(),
                status=status,
                message=message,
                sent_count=int(payload.get("sent_count") or 0),
                result_count=int(payload.get("result_count") or 0),
                generated_count=int(payload.get("generated_count") or 0),
                expected_delivery_count=payload.get("expected_delivery_count", 0),
                delivery_unconfirmed=payload.get("delivery_unconfirmed", False),
                created_at=created_at,
                updated_at=updated_at,
                last_status_query_at=last_status_query_at,
                submission=dict(submission),
                error=payload.get("error"),
                quota_reservation_id=quota_reservation_id,
            )
        except (TypeError, ValueError, OverflowError, OSError):
            return None

    def _log_warning(self, message: str, *args: Any) -> None:
        """记录警告日志。"""

        if self.logger is not None:
            self.logger.warning(message, *args)

    def _settle_before_removal(self, task_ids: Set[str]) -> None:
        """删除任务前先写回未结清的额度，避免丢失异常重启后的补账依据。"""

        if self._flush_quota and any(self._tasks[key].quota_reservation_id for key in task_ids):
            self._flush_quota()

    def _prune_tasks(self) -> None:
        """仅保留最近的任务记录，并重建会话索引。"""

        if len(self._tasks) > self.MAX_TASK_RECORDS:
            newest_tasks = sorted(
                reversed(self._tasks.values()),
                key=lambda record: (record.persistence_pending or record.status in {"pending", "running"}, record.created_at),
                reverse=True,
            )[: self.MAX_TASK_RECORDS]
            # 仅按状态和时间选择保留项，写回仍保持提交顺序，供时间戳相同时判定先后。
            retained = {record.task_id for record in newest_tasks}
            self._settle_before_removal(self._tasks.keys() - retained)
            self._tasks = {key: task for key, task in self._tasks.items() if key in retained}

        latest_by_session: dict[str, DrawTaskRecord] = {}
        for record in self._tasks.values():
            current = latest_by_session.get(record.session_key)
            if current is None or record.created_at >= current.created_at:
                latest_by_session[record.session_key] = record
        self._latest_task_id_by_session = {
            session_key: record.task_id for session_key, record in latest_by_session.items()
        }
