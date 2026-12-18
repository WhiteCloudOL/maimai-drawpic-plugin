"""tools/drawing.py 的插件组件。"""

from maibot_sdk import Tool
from typing import Any, Dict, Optional, Union

from ...application.access import ChatAccessDenied
from ...infrastructure.observability.redaction import outward_error
from ...infrastructure.storage.platforms import parse_json_object
from ..chat.access import chat_access_endpoint
from ..chat.context import user_request_from_segments
from ..chat.message_images import collect_command_source_image_inputs, decode_image_base64, find_source_image_inputs
from .schemas import DRAW_TOOL_PARAMETERS_SCHEMA, EDIT_IMAGE_TOOL_PARAMETERS_SCHEMA


class DrawingToolMixin:
    """tools/drawing.py 对应的插件行为。"""

    def _drawing_reference_options(
        self, kwargs: Dict[str, Any], reference_options: Optional[Union[Dict[str, Any], str]], *, prompt: str = "",
    ) -> Dict[str, Any]:
        """自身识别只读取宿主本轮原话，素材取材沿用独立的请求文本。"""
        if reference_options is None:
            values = {}
        elif isinstance(reference_options, dict):
            values = reference_options.copy()
        elif isinstance(reference_options, str):
            text = reference_options.strip()
            if text in ("", "null"):
                values = {}
            else:
                try:
                    values = parse_json_object(text)
                except (ValueError, RecursionError):
                    raise ValueError("参考选项 reference_options 必须为 JSON 对象，且不超过 60 KiB") from None
        else:
            raise ValueError("参考选项 reference_options 必须为 JSON 对象")
        provided_request = values.get("user_request", "")
        if "multi_reference_confirmed" in values:
            raise ValueError("多图能力必须由用户确认，不能由聊天模型声明已确认")
        refs = self.config.general.references
        if not refs.self_reference_enabled:
            values["self_reference"] = "off"
        else:
            supplied = values.get("self_reference", "off")
            normalized = supplied.strip().casefold() if isinstance(supplied, str) else ""
            values["self_reference"] = normalized if normalized in {"off", "auto", "required"} else "off"
        message = kwargs.get("message")
        host_request = ""
        if isinstance(message, dict):
            segments = message.get("raw_message")
            if isinstance(segments, list) and segments:
                host_request = user_request_from_segments(segments)
                values["user_request"] = host_request
            else:
                text = message.get("processed_plain_text")
                values["user_request"] = text.strip() if isinstance(text, str) else ""
        if values["self_reference"] == "auto" and not host_request:
            values["self_reference"] = "off"
        subject = values.get("web_reference_subject", "")
        if isinstance(subject, str) and subject.strip() and refs.allow_web_material_search:
            values["web_reference_subject"] = subject.strip()
            values.setdefault("material_sources", ["web"])
        elif values["self_reference"] == "required" or not host_request:
            values.setdefault("material_sources", [])
        sources = values.get("material_sources")
        if isinstance(sources, list):
            disabled = [source for source in ("chat", "web") if source not in refs.enabled_material_sources]
            sources = [source for source in sources if source not in disabled]
            values["material_sources"] = sources
            if "web" not in sources:
                values.pop("web_reference_subject", None)
            request = values.get("user_request", "")
            if sources and isinstance(request, str) and not request.strip():
                context = provided_request.strip() if isinstance(provided_request, str) else ""
                context = context or prompt.strip() or subject
                if context:
                    values["user_request"] = context
        if not refs.allow_web_material_search:
            values.pop("web_reference_subject", None)
        if values["self_reference"] == "off":
            values.pop("self_reference_ids", None)
            values.pop("self_reference_tags", None)
        return values

    @Tool(
        "draw",
        description=(
            "提交新图任务，完成后发到当前会话。明确接续、修改或重绘已有图时用 edit_image。"
        ),
        parameters=DRAW_TOOL_PARAMETERS_SCHEMA,
    )
    @chat_access_endpoint
    async def handle_draw(
        self,
        prompt: str,
        user_id: str = "",
        model: str = "",
        negative_prompt: str = "",
        style: str = "",
        reference_options: Optional[Union[Dict[str, Any], str]] = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """创建图片。"""

        if not prompt.strip():
            await self._send_invocation_failure_notice(
                reason="提示词不能为空",
                kwargs=kwargs,
                user_id=user_id,
            )
            return {"success": False, "message": "提示词不能为空"}

        try:
            context = self._extract_invocation_context(kwargs=kwargs, llm_user_id=user_id)
            return await self._start_background_image_request(
                defer_prompt_review=True,
                use_reference_features=True,
                drawing_style=style,
                reference_options=self._drawing_reference_options(kwargs, reference_options, prompt=prompt),
                prompt=prompt.strip(),
                stream_id=context["stream_id"],
                requested_model=model.strip(),
                request_negative_prompt=negative_prompt.strip(),
                user_id=context["user_id"],
                group_id=context["group_id"],
                platform_name=context["platform"],
            )
        except ChatAccessDenied:
            raise
        except PermissionError as exc:
            reason = outward_error(self, exc)
            await self._send_invocation_failure_notice(reason=reason, kwargs=kwargs, user_id=user_id)
            return {
                "success": False,
                "message": reason,
            }
        except Exception as exc:
            reason = outward_error(self, exc)
            self.ctx.logger.error("启动后台创建图片失败: %s", exc, exc_info=True)
            await self._send_invocation_failure_notice(reason=reason, kwargs=kwargs, user_id=user_id)
            return {"success": False, "message": reason}

    @Tool(
        "edit_image",
        description=(
            "用户明确接续、修改或重绘时，提交图生图任务。可自动从本条或引用消息取真实源图。"
            "缺源图或模型不支持图生图时返回原因，按配置决定是否通知会话。"
        ),
        parameters=EDIT_IMAGE_TOOL_PARAMETERS_SCHEMA,
    )
    @chat_access_endpoint
    async def handle_edit_image(
        self,
        prompt: str,
        user_id: str = "",
        source_message_id: str = "",
        source_image_base64: str = "",
        model: str = "",
        negative_prompt: str = "",
        style: str = "",
        reference_options: Optional[Union[Dict[str, Any], str]] = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """编辑图片。"""

        if not prompt.strip():
            await self._send_invocation_failure_notice(
                reason="提示词不能为空",
                kwargs=kwargs,
                user_id=user_id,
            )
            return {"success": False, "message": "提示词不能为空"}

        try:
            draw_service = self._require_draw_service()
            context = self._extract_invocation_context(kwargs=kwargs, llm_user_id=user_id)
            live_context = await self._require_stream_service().resolve_live_stream_context(
                stream_id=context["stream_id"],
                user_id=context["user_id"],
                group_id=context["group_id"],
                platform=context["platform"],
            )
            runtime_context = self._merge_resolved_runtime_context(
                live_context,
                user_id=context["user_id"],
                group_id=context["group_id"],
                platform=context["platform"],
            )
            normalized_stream_id = runtime_context["stream_id"]
            if not normalized_stream_id:
                return {"success": False, "message": "当前聊天流 ID 为空，无法回传图片"}
            normalized_user_id = runtime_context["user_id"]
            normalized_group_id = runtime_context["group_id"]
            platform_name = runtime_context["platform"]
            session_preference = self._get_session_preference(
                normalized_stream_id,
                normalized_user_id,
                normalized_group_id,
                platform_name,
            )
            resolved_model = draw_service.resolve_model_name(model.strip() or session_preference["model"])
            resolved_openai_mode = session_preference["openai_compatibility_mode"]
            router = self._require_router()
            provider_name = router.get_model_provider(resolved_model)
            if not provider_name:
                await self._send_draw_failure_notice(
                    reason=f"指定模型不可用：{resolved_model}",
                    stream_id=normalized_stream_id,
                    user_id=normalized_user_id,
                    group_id=normalized_group_id,
                    platform=platform_name,
                )
                return {"success": False, "message": f"指定模型不可用：{resolved_model}"}
            # 火山引擎使用统一模型列表，按模型名能力标记和全局黑名单提前校验。
            check_model = resolved_model
            if provider_name == "volcengine":
                try:
                    check_model = router.resolve_volcengine_model_for_task(resolved_model, "edit_image")
                except ValueError:
                    check_model = resolved_model
            capability = router.evaluate_model_task_capability(
                check_model,
                "edit_image",
            )
            if not capability.allowed:
                self.ctx.logger.warning(
                    "edit_image 拒绝不支持的模型任务: model=%s provider=%s "
                    "task_type=edit_image capability_source=%s reason=%s",
                    check_model,
                    provider_name,
                    capability.source,
                    capability.reason,
                )
                await self._send_draw_failure_notice(
                    reason=capability.reason,
                    stream_id=normalized_stream_id,
                    user_id=normalized_user_id,
                    group_id=normalized_group_id,
                    platform=platform_name,
                )
                return {
                    "success": False,
                    "message": (
                        f"{capability.reason}，无法调用 edit_image 图生图。"
                        "请自然告知用户当前只能文生图，不能基于已有图片修改，或提示切换到支持图生图的模型。"
                    ),
                }
            lookup_stream_id = await self._require_stream_service().resolve_live_stream_id(
                stream_id=normalized_stream_id,
                user_id=normalized_user_id,
                group_id=normalized_group_id,
                platform=platform_name,
            )
            current_message = kwargs.get("message")
            lookup_stream_ids = self._build_image_lookup_stream_ids(
                lookup_stream_id,
                normalized_stream_id,
                message=current_message,
            )
            if not source_message_id and not source_image_base64:
                source_image_inputs = await collect_command_source_image_inputs(self.ctx, lookup_stream_ids, current_message) if isinstance(current_message, dict) else []
                matched_message_id = str(current_message.get("message_id", "")) if isinstance(current_message, dict) else ""
            else:
                source_image_inputs, matched_message_id = await find_source_image_inputs(
                    self.ctx, lookup_stream_ids, source_message_id=source_message_id,
                    source_image_base64=source_image_base64,
                    current_message=current_message if isinstance(current_message, dict) else None,
                )
            source_image_bytes_list = [decode_image_base64(image.base64_data) for image in source_image_inputs]
            source_image_urls = [image.url for image in source_image_inputs]
            self.ctx.logger.debug(
                "edit_image 已收集源图: stream_id=%s lookup_stream_ids=%s source_image_count=%s matched_message_id=%s",
                normalized_stream_id,
                lookup_stream_ids,
                len(source_image_bytes_list),
                matched_message_id,
            )
            return await self._start_background_image_request(
                defer_prompt_review=True,
                use_reference_features=True,
                drawing_style=style,
                reference_options=self._drawing_reference_options(kwargs, reference_options, prompt=prompt),
                reference_task_type="edit_image",
                prompt=prompt.strip(),
                stream_id=normalized_stream_id,
                requested_model=resolved_model,
                requested_openai_compatibility_mode=resolved_openai_mode,
                request_negative_prompt=negative_prompt.strip(),
                source_image_bytes_list=source_image_bytes_list,
                source_image_urls=source_image_urls,
                matched_message_id=matched_message_id,
                user_id=normalized_user_id,
                group_id=normalized_group_id,
                platform_name=platform_name,
                notify_start=True,
            )
        except ChatAccessDenied:
            raise
        except PermissionError as exc:
            reason = outward_error(self, exc)
            await self._send_invocation_failure_notice(reason=reason, kwargs=kwargs, user_id=user_id)
            return {
                "success": False,
                "message": reason,
            }
        except ValueError as exc:
            reason = outward_error(self, exc)
            await self._send_invocation_failure_notice(reason=reason, kwargs=kwargs, user_id=user_id)
            return {
                "success": False,
                "message": (
                    f"{reason}。无法调用 edit_image 图片编辑；请自然告知用户需要先发送一张真实图片，"
                    "或回复/指定包含图片的消息后再编辑。"
                ),
            }
        except Exception as exc:
            reason = outward_error(self, exc)
            self.ctx.logger.error("启动后台编辑图片失败: %s", exc, exc_info=True)
            await self._send_invocation_failure_notice(reason=reason, kwargs=kwargs, user_id=user_id)
            return {"success": False, "message": reason}
