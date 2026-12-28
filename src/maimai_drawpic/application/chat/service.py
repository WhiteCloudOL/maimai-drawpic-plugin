"""只从 SDK 提供的当前会话中解析绘图目标。"""

from typing import Any, Dict, Optional

from ...domain.platform_identity import is_qq_identifier, is_qq_platform
from .delivery import ImageDeliveryMixin


class ChatStreamService(ImageDeliveryMixin):
    """为权限检查、取图和投递解析同一个宿主会话。"""

    def __init__(self, ctx: Any):
        self.ctx = ctx

    @staticmethod
    def _unwrap_stream_list_result(streams: Any) -> Any:
        """解包 SDK 的 success/result/streams，失败响应中的残留数据不可用。"""
        current = streams
        for _ in range(4):
            if not isinstance(current, dict):
                return current
            if current.get("success", True) is not True:
                return None
            current = current.get("streams", current.get("result"))
        return current if isinstance(current, list) else None

    @staticmethod
    def _is_usable_private_target_id(target_id: str, platform: str) -> bool:
        """只有明确的用户 ID 才可用于匹配已存在的私聊。"""
        return bool(target_id.strip()) and (not is_qq_platform(platform) or is_qq_identifier(target_id))

    @staticmethod
    def _extract_context_from_stream(stream: Any) -> Dict[str, str]:
        """提取 MaiBot 1.5 序列化的真实聊天流，拒绝矛盾的群聊标记。"""
        if not isinstance(stream, dict) or stream.get("success", True) is not True:
            return {}
        session_id = str(stream.get("session_id") or stream.get("stream_id") or "").strip()
        if not session_id or str(stream.get("stream_id") or session_id).strip() != session_id:
            return {}
        group_id = str(stream.get("group_id") or "").strip()
        if "is_group_session" in stream and stream["is_group_session"] is not bool(group_id):
            return {}
        if stream.get("chat_type") and stream["chat_type"] != ("group" if group_id else "private"):
            return {}
        return {
            "stream_id": session_id,
            "user_id": str(stream.get("user_id") or "").strip(),
            "group_id": group_id,
            "platform": str(stream.get("platform") or "").strip(),
        }

    async def _scan_streams_for_context(
        self,
        *,
        session_id: str,
        user_id: str,
        group_id: str,
        platform: str,
    ) -> Dict[str, str]:
        """会话 ID 优先且唯一。只有缺少 ID 时才按明确的目标匹配现有会话。"""
        if not session_id and not group_id and not self._is_usable_private_target_id(user_id, platform):
            return {}
        try:
            if session_id:
                streams = await self.ctx.chat.get_all_streams(platform=platform)
            elif group_id:
                streams = await self.ctx.chat.get_group_streams(platform=platform)
            else:
                streams = await self.ctx.chat.get_private_streams(platform=platform)
        except Exception as exc:
            self.ctx.logger.warning("查询宿主会话失败: platform=%s error_type=%s", platform, type(exc).__name__)
            return {}
        candidates = self._unwrap_stream_list_result(streams)
        if not isinstance(candidates, list):
            self.ctx.logger.warning("宿主未返回有效会话列表: platform=%s", platform)
            return {}

        matched: Optional[Dict[str, str]] = None
        for stream in candidates:
            context = self._extract_context_from_stream(stream)
            if not context or platform != "all_platforms" and context["platform"] != platform:
                continue
            if session_id and context["stream_id"] != session_id:
                continue
            if group_id and context["group_id"] != group_id:
                continue
            if not session_id and not group_id and context["group_id"]:
                continue
            if not context["group_id"] and user_id and context["user_id"] != user_id:
                continue
            if matched is not None:
                self.ctx.logger.warning("匹配到多个宿主会话，无法确认投递账号: platform=%s", platform)
                return {}
            matched = context

        if matched is None:
            self.ctx.logger.debug("未匹配到活跃会话: platform=%s has_session_id=%s", platform, bool(session_id))
            return {}
        # 群聊流中的 user_id 可能来自上次发言，不能用作本次绘图的发起人。
        if matched["group_id"]:
            matched["user_id"] = user_id
        return matched

    async def resolve_live_stream_context(
        self,
        stream_id: str,
        user_id: str = "",
        group_id: str = "",
        platform: str = "qq",
    ) -> Dict[str, str]:
        """仅解析已存在的聊天流。不能把未匹配的 session_id 当成 OpenID。"""
        return await self._scan_streams_for_context(
            session_id=stream_id.strip(), user_id=user_id.strip(),
            group_id=group_id.strip(), platform=platform.strip() or "qq",
        )

    async def existing_stream_context(self, stream_id: str) -> Dict[str, str]:
        """按真实会话 ID 查询，不将未命中的 ID 解释为用户/群号并创建会话。"""
        return await self._scan_streams_for_context(
            session_id=stream_id.strip(), user_id="", group_id="", platform="all_platforms",
        )

    async def resolve_live_stream_id(
        self,
        stream_id: str,
        user_id: str = "",
        group_id: str = "",
        platform: str = "qq",
    ) -> str:
        """获取实际可用于发送的宿主 session_id。"""
        context = await self.resolve_live_stream_context(
            stream_id=stream_id, user_id=user_id, group_id=group_id, platform=platform,
        )
        return context.get("stream_id", "")
