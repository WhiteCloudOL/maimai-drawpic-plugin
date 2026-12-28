"""runtime/hooks.py 的插件组件。"""

from maibot_sdk import HookHandler
from maibot_sdk.types import HookMode
from typing import Any, Dict, List, TYPE_CHECKING

from ..application.access import ChatAccessDenied, access_restricted, require_chat_access
from ..application.references.planner import drawing_reminder_items
from ..domain.configuration.tool_prompts import DRAWING_TOOL_NAMES, PROMPT_DEFAULTS
from .chat.message_images import cache_source_image_from_message
from .tools.schemas import restrict_drawing_material_sources

if TYPE_CHECKING:
    from ....plugin import DrawpicPlugin


class HookMixin:
    """runtime/hooks.py 对应的插件行为。"""

    @HookHandler(
        "maisaka.planner.before_request",
        name="drawing_keyword_reminder",
        description="按当前配置限制规划请求的取材来源，并在命中关键词时提醒判断绘图意图",
    )
    async def handle_drawing_keyword_reminder(
        self: "DrawpicPlugin", items: List[Dict[str, Any]], tool_definitions: List[Dict[str, Any]],
        item_schema_version: int, session_id: str, **kwargs: Any,
    ) -> Dict[str, Any]:
        """不监听消息触发规划，不直接调用模型或绘图工具。"""
        result = {"success": True, "action": "continue"}
        if self._closing or not self.config.plugin.enabled:
            return result
        if item_schema_version != 1:
            raise ValueError(f"不支持的规划上下文版本：{item_schema_version}")
        refs = self.config.general.references
        prompts = self.config.general.tool_prompts.model_dump()
        updated = drawing_reminder_items(items, tool_definitions, refs.self_keywords,
                                        self_reference_enabled=refs.self_reference_enabled,
                                        prompts=prompts, enabled_sources=refs.enabled_material_sources, session_id=session_id)
        customized = any(
            name in DRAWING_TOOL_NAMES and prompts[name] != PROMPT_DEFAULTS["zh-CN"][name]
            for name in (tool.get("function", {}).get("name") for tool in tool_definitions)
        )
        if (updated is not None or customized) and access_restricted(self.config.general):
            context = await self._require_stream_service().existing_stream_context(session_id)
            try:
                require_chat_access(self.config.general, context, self.ctx.logger)
            except ChatAccessDenied:
                updated = None
                prompts = None
        restricted = restrict_drawing_material_sources(
            tool_definitions, refs.enabled_material_sources, prompts, self_enabled=refs.self_reference_enabled,
        )
        if updated is None and restricted is None:
            return result
        return {**result, "modified_kwargs": {
            **kwargs, "items": items if updated is None else updated,
            "tool_definitions": tool_definitions if restricted is None else restricted,
            "item_schema_version": item_schema_version, "session_id": session_id,
        }}

    @HookHandler(
        "chat.receive.before_process",
        name="prefixed_draw_command_fallback",
        description="处理 reply/at 前缀导致普通命令系统无法识别的 /绘图 命令",
    )
    async def handle_prefixed_draw_command_fallback(
        self: "DrawpicPlugin", message: Any = None, stream_id: str = "", **kwargs: Any,
    ) -> Dict[str, Any]:
        """兜底处理原始文本段中实际以 /绘图 开头的命令。"""

        del kwargs
        if not isinstance(message, dict) or self._closing or not self.config.plugin.enabled:
            return {"success": True, "action": "continue"}

        processed_plain_text = str(message.get("processed_plain_text") or "").strip()
        if processed_plain_text.startswith("/绘图") or processed_plain_text.startswith("/drawpic"):
            return {"success": True, "action": "continue"}

        command_text = self._extract_text_command_from_raw_message(message)
        if not command_text:
            return {"success": True, "action": "continue"}

        parts = command_text.split(maxsplit=1)
        if parts[0] not in {"/绘图", "/drawpic"}:
            return {"success": True, "action": "continue"}
        command_payload = parts[1] if len(parts) > 1 else ""
        context = self._extract_message_context(message)
        normalized_stream_id = stream_id.strip() or context["stream_id"]
        if not normalized_stream_id:
            self.ctx.logger.warning("带前缀的绘图命令缺少 session_id，无法执行")
            return {"success": True, "action": "continue"}

        success, response, intercept_message_level = await self.handle_draw_command(
            stream_id=normalized_stream_id,
            matched_groups={"content": command_payload},
            message=message,
            user_id=context["user_id"],
            group_id=context["group_id"],
            platform=context["platform"],
        )
        action = "abort" if intercept_message_level else "continue"
        self.ctx.logger.debug(
            "已处理带前缀的绘图命令: success=%s intercept=%s", success, intercept_message_level,
        )
        return {
            "success": True,
            "action": action,
            "custom_result": {
                "success": success,
                "response": response,
                "intercept_message_level": intercept_message_level,
            },
        }

    @HookHandler(
        "chat.receive.before_process",
        name="source_image_cache_handler",
        description="缓存入站图片原文，供 QQ 引用消息编辑使用",
        mode=HookMode.OBSERVE,
    )
    async def handle_source_image_cache(
        self: "DrawpicPlugin", message: Any = None, stream_id: str = "", **kwargs: Any,
    ) -> None:
        """在主链清理图片二进制前缓存真实图片。"""

        del kwargs
        if not isinstance(message, dict) or self._closing or not self.config.plugin.enabled:
            return

        resolved_stream_id = stream_id or self._resolve_stream_id_from_hook_message(message)
        if not resolved_stream_id:
            return

        context = {**self._extract_message_context(message), "stream_id": resolved_stream_id}
        try:
            require_chat_access(self.config.general, context, self.ctx.logger)
        except ChatAccessDenied:
            return

        try:
            cached = await cache_source_image_from_message(resolved_stream_id, message)
        except ValueError as exc:
            self.ctx.logger.warning("缓存入站图片失败: stream_id=%s error=%s", resolved_stream_id, exc)
            return

        if cached is not None:
            message_id, source_image_count = cached
            self.ctx.logger.debug(
                "已缓存入站源图: stream_id=%s message_id=%s source_image_count=%s",
                resolved_stream_id,
                message_id,
                source_image_count,
            )
