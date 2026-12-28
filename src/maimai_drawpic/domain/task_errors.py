"""任务 API 的稳定错误契约，与宿主 RPC 包装分开。"""

from typing import Any, Dict, Optional
import re

from .errors import (
    ProviderConnectionError,
    ProviderError,
    ProviderOutcomeUnknown,
    ProviderResultError,
    ProviderSubmittedError,
)


def valid_request_id(value: Any) -> str:
    """用于回执关联的幂等键，拒绝将无效输入反射到错误响应。"""
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{8,80}", value) else ""


def public_status(status: str, error: Dict[str, Any] | None) -> str:
    code = error["code"] if error is not None else ""
    if code in {"UPSTREAM_UNCONFIRMED", "RESTART_UNCONFIRMED"}:
        return "unconfirmed"
    return "cancelled" if code == "CANCELLED" else status


def delivery_status(
    *,
    requested: bool,
    status: str,
    sent_count: int,
    expected_count: int,
    unconfirmed: bool,
    error: Optional[Dict[str, Any]],
) -> str:
    """聊天和联动按审核后应发数量及回执判定，不能把生成数量当成应发数量。"""
    if not requested:
        return "not_requested"
    if unconfirmed:
        # 已确认的前几张不能掩盖后续图片结果未知，也不能据此自动补发。
        return "unconfirmed"
    if sent_count:
        # 旧记录没有审核后计数，completed 也可能代表部分发送。
        if not expected_count:
            return "unconfirmed"
        return "sent" if sent_count >= expected_count else "partial"
    if status in {"pending", "running"}:
        return "pending"
    # 本地等待在投递前取消时确定没有发送，重启则无法复原在途发送。
    return "unconfirmed" if error and error["code"] == "RESTART_UNCONFIRMED" else "failed"


def delivery_unconfirmed_message(sent_count: int) -> str:
    if sent_count:
        return f"图片已生成，已确认发送 {sent_count} 张，其余图片送达状态未确认。请先查看聊天记录。"
    return "图片已生成，送达状态未确认。请先查看聊天记录。"


def task_error(code: str, message: str, *, retry_query: bool = False, retry_submit: bool = False) -> Dict[str, Any]:
    return {"code": code, "message": message, "retry_query": retry_query, "retry_submit": retry_submit}


class TaskRequestError(ValueError):
    def __init__(self, code: str, message: str, *, retry_submit: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retry_submit = retry_submit


def provider_task_error(failure: ProviderError, message: str) -> Dict[str, Any]:
    if failure.rejected:
        return task_error("MODERATION_REJECTED", message)
    if failure.outcome_unknown or isinstance(failure, ProviderOutcomeUnknown):
        return task_error("UPSTREAM_UNCONFIRMED", message)
    if isinstance(failure, (ProviderResultError, ProviderSubmittedError)):
        return task_error("RESULT_UNAVAILABLE", message)
    if isinstance(failure, ProviderConnectionError):
        return task_error("UPSTREAM_UNREACHABLE", message, retry_submit=True)
    return task_error("UPSTREAM_REJECTED", message)
