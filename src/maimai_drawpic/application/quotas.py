"""聊天绘图额度的检查、预留、结算及管理员调整。"""

from typing import Optional, Tuple, TYPE_CHECKING, cast
import asyncio

from ..infrastructure.concurrency import run_owned_thread, wait_owned
from ..infrastructure.observability.redaction import outward_error
from ..interfaces.chat.texts import build_quota_adjust_text
from ..infrastructure.storage.quotas import QuotaPeriod, QuotaReservation

if TYPE_CHECKING:
    from ....plugin import DrawpicPlugin


class QuotaMixin:
    """按聊天归属管理额度，按任务凭据幂等结算。"""

    @staticmethod
    def _is_group_chat(group_id: str) -> bool:
        """判断当前会话是否为群聊（用于额度配置选择）。"""

        return bool(group_id.strip())

    def _resolve_quota_config(self: "DrawpicPlugin", group_id: str) -> tuple[bool, QuotaPeriod, int]:
        """按群聊/私聊选择额度配置，返回 (enabled, period, default_quota)。"""

        general = self.config.general
        if self._is_group_chat(group_id):
            return (
                general.group_quota_enabled,
                general.group_quota_period,
                general.group_default_quota,
            )
        return (
            general.private_quota_enabled,
            general.private_quota_period,
            general.private_default_quota,
        )

    @staticmethod
    def _build_quota_key(platform: str, group_id: str, user_id: str) -> str:
        """按平台和聊天类型构建额度归属键。"""

        normalized_platform = platform.strip() or "qq"
        normalized_group_id = group_id.strip()
        normalized_user_id = user_id.strip()
        if normalized_group_id:
            return f"{normalized_platform}:group:{normalized_group_id}"
        return f"{normalized_platform}:user:{normalized_user_id}"

    @staticmethod
    def _build_quota_key_for_target(platform: str, chat_type: str, target_id: str) -> str:
        """按管理员命令参数构建额度归属键。chat_type: group / private。"""

        normalized_platform = platform.strip() or "qq"
        normalized_target_id = target_id.strip()
        if chat_type == "group":
            return f"{normalized_platform}:group:{normalized_target_id}"
        return f"{normalized_platform}:user:{normalized_target_id}"

    def _quota_status_text(self: "DrawpicPlugin", user_id: str, group_id: str, stream_id: str, platform: str = "qq") -> str:
        """构建用户额度状态文本。"""

        quota_enabled, quota_period, default_quota = self._resolve_quota_config(group_id)
        if not quota_enabled:
            self.ctx.logger.debug(
                "绘图额度状态: quota_enabled=false stream_id=%s user_id=%s group_id=%s",
                stream_id,
                user_id,
                group_id,
            )
            return "未启用次数管理"
        if self._is_admin(user_id):
            self.ctx.logger.debug(
                "绘图额度状态: admin_user=true stream_id=%s user_id=%s group_id=%s",
                stream_id,
                user_id,
                group_id,
            )
            return "管理员不受次数限制"
        is_group = self._is_group_chat(group_id)
        if is_group:
            quota_key = self._build_quota_key(platform, group_id, "")
        elif user_id.strip():
            quota_key = self._build_quota_key(platform, "", user_id)
        else:
            self.ctx.logger.warning(
                "绘图额度状态失败: 无法识别归属 user_id=%s group_id=%s stream_id=%s",
                user_id,
                group_id,
                stream_id,
            )
            return "无法识别聊天归属，不能查询绘图次数"
        self._usage_store.retry_settlements()
        remaining = self._usage_store.get_remaining(
            quota_key,
            period=quota_period,
            default_quota=default_quota,
        )
        scope_label = "群聊" if self._is_group_chat(group_id) else "用户"
        scope_value = group_id.strip() or user_id.strip()
        self.ctx.logger.debug(
            "绘图额度状态: quota_key=%s remaining=%s period=%s default_quota=%s stream_id=%s user_id=%s group_id=%s",
            quota_key,
            remaining,
            quota_period,
            default_quota,
            stream_id,
            user_id,
            group_id,
        )
        return f"{scope_label} {scope_value} 当前周期剩余 {remaining} 次（周期：{quota_period}）"

    def _check_draw_quota(
        self: "DrawpicPlugin", user_id: str, group_id: str, stream_id: str, *, platform: str = "qq",
    ) -> Tuple[bool, str, str]:
        """检查绘图额度是否足够，但不实际扣除。返回是否可用、提示文本和额度键。"""

        quota_enabled, quota_period, default_quota = self._resolve_quota_config(group_id)
        if not quota_enabled:
            self.ctx.logger.debug(
                "跳过绘图额度检查: quota_enabled=false stream_id=%s user_id=%s group_id=%s",
                stream_id,
                user_id,
                group_id,
            )
            return True, "未启用次数管理", ""
        if self._is_admin(user_id):
            self.ctx.logger.debug(
                "跳过绘图额度检查: admin_user=true stream_id=%s user_id=%s group_id=%s",
                stream_id,
                user_id,
                group_id,
            )
            return True, "管理员不受次数限制", ""
        is_group = self._is_group_chat(group_id)
        if is_group:
            quota_key = self._build_quota_key(platform, group_id, "")
        elif user_id.strip():
            quota_key = self._build_quota_key(platform, "", user_id)
        else:
            self.ctx.logger.warning(
                "绘图额度检查失败: 无法识别归属 user_id=%s group_id=%s stream_id=%s",
                user_id,
                group_id,
                stream_id,
            )
            return False, "无法识别聊天归属，不能使用绘图次数", ""
        self._usage_store.retry_settlements()
        remaining = self._usage_store.get_remaining(
            quota_key,
            period=quota_period,
            default_quota=default_quota,
        )
        scope_label = "群聊" if is_group else "用户"
        scope_value = group_id.strip() or user_id.strip()
        if remaining <= 0:
            self.ctx.logger.debug(
                "绘图额度不足: quota_key=%s remaining=%s period=%s default_quota=%s stream_id=%s user_id=%s group_id=%s",
                quota_key,
                remaining,
                quota_period,
                default_quota,
                stream_id,
                user_id,
                group_id,
            )
            return (
                False,
                f"{scope_label} {scope_value} 的绘图次数已用尽（周期：{quota_period}）",
                "",
            )
        self.ctx.logger.debug(
            "绘图额度检查通过: quota_key=%s remaining=%s period=%s default_quota=%s stream_id=%s user_id=%s group_id=%s",
            quota_key,
            remaining,
            quota_period,
            default_quota,
            stream_id,
            user_id,
            group_id,
        )
        return True, f"{scope_label} {scope_value} 当前周期剩余 {remaining} 次", quota_key

    def _reserve_draw_quota(
        self: "DrawpicPlugin",
        user_id: str,
        group_id: str,
        stream_id: str,
        *,
        return_reservation: bool = False,
        platform: str = "qq",
    ) -> Tuple[bool, str, str | QuotaReservation | None]:
        """原子预留额度；任务提交使用凭据，保留旧额度键返回方式。"""

        allowed, message, quota_key = self._check_draw_quota(user_id, group_id, stream_id, platform=platform)
        if not allowed or not quota_key:
            return allowed, message, None if return_reservation else quota_key
        quota_enabled, quota_period, default_quota = self._resolve_quota_config(group_id)
        if not quota_enabled:
            return True, message, None if return_reservation else ""
        reservation = None
        if return_reservation:
            reservation, remaining = self._usage_store.reserve(
                quota_key,
                period=quota_period,
                default_quota=default_quota,
            )
            success = reservation is not None
        else:
            success, remaining = self._usage_store.consume(
                quota_key,
                period=quota_period,
                default_quota=default_quota,
            )
        if not success:
            self.ctx.logger.debug(
                "绘图额度预留失败: quota_key=%s remaining=%s period=%s stream_id=%s group_id=%s",
                quota_key,
                remaining,
                quota_period,
                stream_id,
                group_id,
            )
            return False, "绘图次数已用尽", None if return_reservation else ""
        self.ctx.logger.debug(
            "绘图额度已预留: quota_key=%s remaining=%s period=%s stream_id=%s group_id=%s",
            quota_key,
            remaining,
            quota_period,
            stream_id,
            group_id,
        )
        return True, message, reservation if return_reservation else quota_key

    async def _reserve_submission_quota(
        self: "DrawpicPlugin", user_id: str, group_id: str, stream_id: str, platform: str,
    ) -> Optional[QuotaReservation]:
        """额度落盘期间若提交被取消，先取回同一次预留的凭据再退回。"""
        pending = asyncio.create_task(asyncio.to_thread(
            self._reserve_draw_quota, user_id, group_id, stream_id,
            return_reservation=True, platform=platform,
        ))
        try:
            allowed, message, reservation = await asyncio.shield(pending)
        except asyncio.CancelledError:
            _, _, reservation = await wait_owned(pending)
            await self._settle_submission_quota(
                cast(Optional[QuotaReservation], reservation), group_id, stream_id, consumed=False,
            )
            raise
        if not allowed:
            raise PermissionError(message)
        return cast(Optional[QuotaReservation], reservation)

    async def _settle_submission_quota(
        self: "DrawpicPlugin",
        reservation: Optional[QuotaReservation],
        group_id: str,
        stream_id: str,
        *,
        consumed: bool,
        task_id: str = "",
    ) -> None:
        """只重试同一预留凭据的结算，取消不能中断结算，也不重试生成。"""
        if reservation is None:
            return

        async def settle() -> None:
            for attempt in range(3):
                try:
                    if consumed:
                        await asyncio.to_thread(self._commit_draw_quota, reservation)
                    else:
                        await asyncio.to_thread(
                            self._refund_draw_quota, reservation.quota_key, group_id, stream_id,
                            task_id, reservation=reservation,
                        )
                    return
                except OSError as exc:
                    if attempt == 2:
                        raise
                    self.ctx.logger.warning(
                        "绘图额度结算暂时失败，将重试同一凭据: task_id=%s attempt=%s error=%s",
                        task_id or "未受理", attempt + 1, type(exc).__name__,
                    )
                    await asyncio.sleep(0.05 * (attempt + 1))

        try:
            await wait_owned(asyncio.create_task(settle()))
        except OSError:
            if task_id:
                raise
            # 额度存储保留待结算凭据，提交方仍需收到原始拒绝或取消。
            self.ctx.logger.exception("未受理任务退回额度失败，将在下次使用额度时重试")

    def _commit_draw_quota(self: "DrawpicPlugin", reservation: QuotaReservation | None) -> None:
        """结束成功任务的额度预留，保留消费并清除可退款凭据。"""

        if reservation is not None:
            self._usage_store.commit_reservation(reservation)

    def _refund_draw_quota(
        self: "DrawpicPlugin",
        quota_key: str,
        group_id: str,
        stream_id: str,
        task_id: str = "",
        *,
        quota_period: QuotaPeriod | None = None,
        default_quota: int | None = None,
        reservation: QuotaReservation | None = None,
    ) -> None:
        """退回失败任务预留的绘图额度。"""

        normalized_quota_key = quota_key.strip()
        if not normalized_quota_key:
            return
        if reservation is not None:
            if reservation.quota_key != normalized_quota_key:
                raise ValueError("额度凭据与退款归属不一致")
            quota_period = reservation.period
            remaining = self._usage_store.refund_reservation(reservation)
        else:
            if quota_period is None or default_quota is None:
                quota_enabled, quota_period, default_quota = self._resolve_quota_config(group_id)
                if not quota_enabled:
                    return
            remaining = self._usage_store.refund(
                normalized_quota_key,
                period=quota_period,
                default_quota=default_quota,
            )
        self.ctx.logger.debug(
            "绘图额度已退回: quota_key=%s remaining=%s period=%s stream_id=%s group_id=%s task_id=%s",
            normalized_quota_key,
            remaining,
            quota_period,
            stream_id,
            group_id,
            task_id,
        )

    @staticmethod
    def _normalize_scope_name(scope_name: str) -> str:
        """归一化管理员命令中的范围词：群聊/用户 → group/private。"""

        scope_map = {
            "群聊": "group",
            "群": "group",
            "group": "group",
            "用户": "private",
            "私聊": "private",
            "user": "private",
            "private": "private",
        }
        return scope_map.get(scope_name.strip(), "")

    async def _handle_times_command(
        self: "DrawpicPlugin",
        *,
        rest_payload: str,
        stream_id: str,
        user_id: str,
        group_id: str,
        platform: str,
    ) -> tuple[bool, str, int]:
        """处理绘图次数调整命令。

        命令格式：/绘图 设置/添加/减少 群聊/用户 群ID/用户ID 数量
        例如：/绘图 设置 用户 12345678 10
        """

        if not self._can_manage_session(user_id):
            await self._send_command_reply(
                title="权限不足",
                body="当前已启用权限管理。\n只有插件管理员可以调整绘图次数。",
                stream_id=stream_id,
                user_id=user_id,
                group_id=group_id,
                platform=platform,
            )
            return False, "权限不足", 1

        action_word, action_rest = self._split_command_payload(rest_payload)
        action = self._normalize_command_name(action_word)
        if action not in {"add", "remove", "set"}:
            await self._send_command_reply(
                title="次数命令用法",
                body=("/绘图 设置/添加/减少 群聊/用户 群ID/用户ID 数量\n例如：/绘图 设置 用户 12345678 10"),
                stream_id=stream_id,
                user_id=user_id,
                group_id=group_id,
                platform=platform,
            )
            return False, "次数命令参数不足", 1

        scope_word, scope_rest = self._split_command_payload(action_rest)
        scope = self._normalize_scope_name(scope_word)
        if scope not in {"group", "private"}:
            await self._send_command_reply(
                title="次数命令用法",
                body=(
                    "请指定调整范围：群聊 或 用户。\n"
                    "格式：/绘图 设置/添加/减少 群聊/用户 群ID/用户ID 数量\n"
                    "例如：/绘图 设置 群聊 673381211 50"
                ),
                stream_id=stream_id,
                user_id=user_id,
                group_id=group_id,
                platform=platform,
            )
            return False, "次数命令参数不足", 1

        target_id, count_text = self._split_command_payload(scope_rest)
        try:
            count = int(count_text.strip())
        except ValueError:
            count = -1
        if not target_id or count < 0 or (action in {"add", "remove"} and count == 0):
            await self._send_command_reply(
                title="次数命令参数无效",
                body=(
                    "请提供有效的群ID/用户ID和次数。\n"
                    "添加/减少需要正整数，设置可设置为 0。\n"
                    "例如：/绘图 设置 用户 12345678 10"
                ),
                stream_id=stream_id,
                user_id=user_id,
                group_id=group_id,
                platform=platform,
            )
            return False, "次数命令参数无效", 1

        quota_key = self._build_quota_key_for_target(platform, scope, target_id)
        # 按目标范围选择对应的额度配置（周期与默认额度）
        if scope == "group":
            quota_period = self.config.general.group_quota_period
            default_quota = self.config.general.group_default_quota
        else:
            quota_period = self.config.general.private_quota_period
            default_quota = self.config.general.private_default_quota
        try:
            remaining = await run_owned_thread(
                self._usage_store.adjust_remaining,
                quota_key,
                action=action,  # type: ignore[arg-type]
                count=count,
                period=quota_period,
                default_quota=default_quota,
            )
        except (OSError, ValueError) as exc:
            self.ctx.logger.error("保存额度调整失败: error=%s", type(exc).__name__, exc_info=True)
            await self._send_command_reply(
                title="额度调整失败",
                body="请检查存储权限和可用空间后重试" if isinstance(exc, OSError) else outward_error(self, exc),
                stream_id=stream_id, user_id=user_id, group_id=group_id, platform=platform,
            )
            return False, "额度调整失败", 1
        scope_label = "群聊" if scope == "group" else "用户"
        self.ctx.logger.info(
            "绘图额度已调整: action=%s scope=%s target_id=%s quota_key=%s count=%s remaining=%s operator_user_id=%s stream_id=%s group_id=%s period=%s default_quota=%s",
            action,
            scope,
            target_id,
            quota_key,
            count,
            remaining,
            user_id,
            stream_id,
            group_id,
            quota_period,
            default_quota,
        )
        action_label_map = {
            "add": "添加",
            "remove": "减少",
            "set": "设置",
        }
        await self._send_command_reply(
            title="次数已更新",
            body=build_quota_adjust_text(action_label_map[action], scope_label, target_id, remaining),
            stream_id=stream_id,
            user_id=user_id,
            group_id=group_id,
            platform=platform,
        )
        return True, "已调整绘图次数", 2
