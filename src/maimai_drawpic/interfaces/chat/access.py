"""在聊天命令和工具执行前统一检查会话访问规则。"""

from functools import wraps
from inspect import Parameter, signature
from typing import Any, Callable

from .. import Endpoint
from ...application.access import ChatAccessDenied, access_restricted, require_chat_access


def chat_access_endpoint(handler: Endpoint[Any]) -> Callable:
    parameters = signature(handler)

    @wraps(handler)
    async def invoke(self: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            if self._closing or not self.config.plugin.enabled:
                raise ChatAccessDenied("绘图插件已停用")
            bound = parameters.bind_partial(self, *args, **kwargs)
            values = bound.arguments
            payload = values.get("kwargs", {})
            message = payload.get("message")
            # Host 同时传入 chat_id 和 stream_id。两者冲突时不能择一取图或发送。
            ids = {str(value).strip() for value in (
                payload.get("chat_id"), payload.get("stream_id"), values.get("stream_id"),
                message.get("session_id") if isinstance(message, dict) else None,
            ) if value and str(value).strip()}
            if len(ids) > 1:
                raise ChatAccessDenied("会话信息不一致，无法执行绘图操作")
            if access_restricted(self.config.general):
                context = self._extract_runtime_context(
                    stream_id=values.get("stream_id", ""), kwargs=values.get("kwargs", {}),
                )
                live = await self._require_stream_service().existing_stream_context(context["stream_id"])
                require_chat_access(self.config.general, live, self.ctx.logger)
            if handler.__name__ != "handle_draw_command":
                for name, field in parameters.parameters.items():
                    if field.annotation is not str:
                        continue
                    value = values.get(name, field.default)
                    if field.default == "" and value is None:
                        values[name] = ""
                    elif not isinstance(value, str):
                        reason = "提示词不能为空" if name == "prompt" and (value is None or value is Parameter.empty) else f"{name} 必须为文本"
                        if handler.__name__ in {"handle_draw", "handle_edit_image", "handle_styled_draw"}:
                            await self._send_invocation_failure_notice(
                                reason=reason, kwargs=payload, user_id=str(values.get("user_id") or ""),
                            )
                        return {"success": False, "message": reason}
            return await handler(*bound.args, **bound.kwargs)
        except ChatAccessDenied as exc:
            if handler.__name__ == "handle_draw_command":
                return False, str(exc), 1
            return {"success": False, "message": str(exc)}

    return invoke
