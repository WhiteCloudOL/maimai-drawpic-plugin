"""各图片接口共用的结果边界。平台特有的错误码与轮询仍由对应适配器处理。"""

from typing import Any, Dict

from ...domain.errors import ProviderOutcomeUnknown, ProviderRequestError, ProviderResultError


PENDING_STATES = frozenset({
    "accepted", "in_progress", "pending", "queued", "submitted", "processing", "running", "generating", "202",
})
FAILED_STATES = frozenset({
    "failed", "failure", "error", "cancelled", "canceled", "incomplete", "expired", "timeout", "timed_out", "aborted",
})
BLOCKED_STATES = frozenset({"rejected", "blocked", "content_filter", "content_filtered", "safety", "refused"})


def non_result_item(item: Dict[str, Any]) -> bool:
    """排除兼容接口中的请求回显、思考图片、缩略图和流式中间图。"""
    return (
        str(item.get("role", "")).strip().casefold() in ("user", "system", "developer", "tool")
        or str(item.get("type", "")).strip().casefold() in (
            "input_image", "input_text", "input", "reference", "reference_image", "preview", "thumbnail", "reasoning",
            "partial_image", "image_generation.partial_image", "image_edit.partial_image",
        )
        or item.get("thought") is True or item.get("is_preview") is True
    )


def require_final_result(response: Dict[str, Any], provider: str) -> None:
    """在进入下载或解码前检查终态，不能仅凭出现图片地址判断生成成功。"""
    status = str(response.get("status", "")).strip().casefold()
    state = str(response.get("task_status", "")).strip().casefold()
    finish = str(response.get("finish_reason", "")).strip().casefold()
    if (status in BLOCKED_STATES or state in BLOCKED_STATES or finish in BLOCKED_STATES
            or response.get("blocked") is True or response.get("refusal")):
        raise ProviderRequestError(200, "content_filter", f"{provider} 生成结果未通过平台内容审核")
    if (status in FAILED_STATES or state in FAILED_STATES or finish in FAILED_STATES or finish == "length"
            or response.get("success") is False or response.get("error")
            or len(status) == 3 and status.isdecimal() and status[0] in "45"):
        raise ProviderResultError(f"{provider} 回执显示任务未成功完成，未重新生成")
    if status in PENDING_STATES or state in PENDING_STATES:
        raise ProviderOutcomeUnknown(f"{provider} 请求已受理，尚未收到最终图片，未重新生成")
    if non_result_item(response):
        raise ProviderResultError(f"{provider} 只返回了输入或中间图片，未收到成品")
