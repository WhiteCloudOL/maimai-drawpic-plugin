from typing import Any, TYPE_CHECKING

from ...domain.task_errors import public_status
from ...infrastructure.storage.tasks import DrawTaskRecord

if TYPE_CHECKING:
    from .service import DrawService


class TaskQueryMixin:
    """约束查询归属，按后台真实进度和发送回执回答聊天工具。"""

    def build_task_status_message(self: "DrawService", record: DrawTaskRecord) -> str:
        """构建任务状态说明。"""

        if record.status in {"pending", "running"}:
            progress = record.message or "等待处理"
            return (
                f"绘图任务仍在处理中，task_id={record.task_id}，{progress}。"
                f"按当前进度答复，不要宣称图片已发送。本轮不再查询，至少等待 {self.STATUS_RECHECK_INTERVAL_SECONDS} 秒后再查。"
            )
        if record.status == "completed":
            if record.delivery == "unconfirmed":
                if record.delivery_unconfirmed and record.message:
                    return f"{record.message} 任务 ID：{record.task_id}"
                return f"图片已生成，已确认发送 {record.sent_count} 张，无法确认是否全部送达。任务 ID：{record.task_id}"
            if record.delivery == "partial":
                return f"图片已生成，仅发送 {record.sent_count}/{record.expected_delivery_count} 张。任务 ID：{record.task_id}"
            if record.delivery == "not_requested":
                return f"图片已生成，未请求发送到聊天。任务 ID：{record.task_id}"
            if record.delivery == "failed":
                return f"图片已生成，未能送达。任务 ID：{record.task_id}"
            return (
                f"绘图任务已完成：task_id={record.task_id}，类型={record.task_type}，"
                f"模型={record.model}，已发送 {record.sent_count} 张图片到当前聊天流。"
            )
        if public_status(record.status, record.error) == "unconfirmed":
            return f"远端任务状态未确认，先不要重新提交。任务 ID：{record.task_id}。{record.message}"
        if public_status(record.status, record.error) == "cancelled":
            if record.delivery_unconfirmed:
                return f"已取消等待，图片已生成，送达状态未确认。请核对聊天记录。任务 ID：{record.task_id}"
            return f"本地等待已取消。任务 ID：{record.task_id}。{record.error['message'] if record.error else record.message}"
        if record.error and record.error["code"] == "DELIVERY_FAILED":
            return f"图片已生成，投递失败。任务 ID：{record.task_id}。{record.message}"
        if record.status == "rejected":
            return f"绘图任务未通过审核：task_id={record.task_id}。{record.message}"
        return f"绘图任务失败：task_id={record.task_id}。{record.message}"

    def get_task_status_payload(
        self: "DrawService",
        stream_id: str,
        task_id: str = "",
        user_id: str = "",
        group_id: str = "",
        platform: str = "qq",
    ) -> dict[str, Any]:
        """查询后台绘图任务状态。"""

        normalized_stream_id = stream_id.strip()
        normalized_task_id = task_id.strip()
        if not normalized_stream_id:
            return {"success": False, "message": "当前聊天流 ID 为空，无法查询绘图任务状态"}

        session_key = self.build_session_key(
            stream_id=normalized_stream_id,
            user_id=user_id,
            group_id=group_id,
            platform=platform,
        )

        record = self.task_store.get_task(normalized_task_id) if normalized_task_id else None
        if record is not None and (record.session_key != session_key or record.stream_id != normalized_stream_id):
            record = None
        if not normalized_task_id:
            record = self.task_store.get_latest_task(session_key, stream_id=normalized_stream_id)
        if record is None:
            if normalized_task_id:
                return {"success": False, "message": f"未找到 task_id={normalized_task_id} 对应的绘图任务"}
            return {"success": False, "message": "当前会话还没有可查询的绘图任务"}

        if record.persistence_pending:
            self.task_store.retry_pending_terminal()
        record = self.task_store.mark_status_queried(record.task_id)
        if record is None:
            return {"success": False, "message": "该绘图任务已被删除或清理"}
        running = record.status in {"pending", "running"}
        message = self.build_task_status_message(record)
        if record.persistence_pending:
            message += " 终态尚未落盘，请恢复存储后查询以重试保存。不要重新生成或发送。"

        return {
            "success": record.status in {"pending", "running", "completed"},
            "message": message,
            "task_id": record.task_id,
            "persistence_pending": record.persistence_pending,
            "status": public_status(record.status, record.error),
            "task_type": record.task_type,
            "model": record.model,
            "provider": record.provider,
            "sent_count": record.sent_count,
            "delivery_unconfirmed": record.delivery == "unconfirmed",
            "is_finished": not running,
            "should_wait": running,
            "next_check_after_seconds": self.STATUS_RECHECK_INTERVAL_SECONDS if running else 0,
        }

    def build_session_key(
        self: "DrawService",
        stream_id: str,
        user_id: str = "",
        group_id: str = "",
        platform: str = "qq",
    ) -> str:
        """构建任务查询使用的稳定会话键。"""

        return self.task_store.resolve_session_key(
            stream_id=stream_id,
            user_id=user_id,
            group_id=group_id,
            platform=platform,
        )
