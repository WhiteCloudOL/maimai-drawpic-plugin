"""聊天绘图任务提交、素材准备及结果通知。"""

from hashlib import sha256
from pydantic import ValidationError
from typing import Any, Dict, List, Optional, TYPE_CHECKING
from uuid import uuid4
import asyncio
import json

from ..domain.task_errors import TaskRequestError
from ..infrastructure.observability.redaction import validation_message
from ..domain.references import ChatReferenceOptions
from .access import require_chat_access, require_integration_api
from .references.intent import command_reference_options
from .references.service import ReferencePreparation, freeze_reference_request

if TYPE_CHECKING:
    from ....plugin import DrawpicPlugin


class RequestMixin:
    """校验当前会话请求并将额度凭据交给后台任务。"""

    async def _start_background_image_request(
        self: "DrawpicPlugin",
        *,
        prompt: str,
        stream_id: str,
        requested_model: str = "",
        requested_openai_compatibility_mode: str = "",
        request_negative_prompt: str = "",
        style_negative_prompt_template: Optional[str] = None,
        requested_novelai_mode: str = "",
        requested_novelai_artist_tags: Optional[str] = None,
        source_image_bytes_list: Optional[List[bytes]] = None,
        source_image_urls: Optional[List[str]] = None,
        matched_message_id: str = "",
        user_id: str = "",
        group_id: str = "",
        platform_name: str = "qq",
        notify_start: bool = True,
        defer_prompt_review: bool = False,
        submission: Optional[Dict[str, Any]] = None,
        reference_preparation: Optional[ReferencePreparation] = None,
        use_reference_features: bool = False,
        reference_options: Optional[Dict[str, Any]] = None,
        drawing_style: str = "",
        reference_task_type: str = "",
        message_sender: str = "",
        from_command: bool = False,
    ) -> dict[str, Any]:
        """按当前会话设置启动后台绘图，源图为空时文生图，存在源图时图生图。"""

        draw_service = self._require_draw_service()
        workspace = self._workspace()
        revision = workspace.require_submission_ready()
        with draw_service.submission_scope():
            if submission and submission.get("origin") == "plugin":
                require_integration_api(self.config.general, self.ctx.logger, "submit_chat")
            live_context = await draw_service.stream_service.resolve_live_stream_context(
                stream_id=stream_id,
                user_id=user_id,
                group_id=group_id,
                platform=platform_name,
            )
            runtime_context = self._merge_resolved_runtime_context(
                live_context,
                user_id=user_id,
                group_id=group_id,
                platform=platform_name,
            )
            resolved_stream_id = runtime_context["stream_id"]
            if not resolved_stream_id:
                raise TaskRequestError("STREAM_UNAVAILABLE", "当前聊天流不可用，无法回传图片")
            resolved_user_id = runtime_context["user_id"]
            resolved_group_id = runtime_context["group_id"]
            resolved_platform = runtime_context["platform"]
            require_chat_access(self.config.general, live_context, self.ctx.logger)
            normalized_source_images = source_image_bytes_list or []
            normalized_source_urls = source_image_urls or [""] * len(normalized_source_images)
            if len(normalized_source_urls) != len(normalized_source_images):
                raise ValueError("源图 URL 数量必须与源图数量一致")
            # 风格入口已解析的模板（含显式无风格的空串）直接沿用，普通入口只套用一次默认风格。
            if use_reference_features and reference_preparation is None:
                refs = self.config.general.references
                try:
                    options = (
                        command_reference_options(prompt, refs) if from_command
                        else ChatReferenceOptions.model_validate(reference_options or {})
                    )
                except ValidationError as exc:
                    raise TaskRequestError("INVALID_REFERENCE_OPTIONS", f"参考选项无效：{validation_message(exc)}") from None
                reference_preparation = await freeze_reference_request(
                    ctx=self.ctx, config=self.config, store=self._workspace().tasks.references,
                    streams=draw_service.stream_service, prompt=prompt, style=drawing_style, negative=request_negative_prompt,
                    stream_id=resolved_stream_id, options=options,
                    images=normalized_source_images, urls=normalized_source_urls,
                    required_mode=reference_task_type,
                    requester_id=resolved_user_id if from_command or message_sender == resolved_user_id else "",
                    get_config=lambda: self.config,
                )
                style_negative_prompt_template = ""
            if reference_preparation is not None:
                details = {
                    "reference_options": reference_preparation.options.model_dump(exclude_defaults=True),
                    "reference_versions": {key: image.version for key, image in reference_preparation.frozen.items()},
                }
                if submission is None:
                    signature = await asyncio.to_thread(lambda: sha256(json.dumps(
                        {"prompt": prompt, "style": drawing_style, **details}, ensure_ascii=False, sort_keys=True,
                    ).encode("utf-8")).hexdigest())
                    submission = {"origin": "chat", "request_id": uuid4().hex, "signature": signature,
                                  "prompt": prompt, "style": drawing_style}
                # 原话参与识别和签名，但不随元数据写入任务记录。
                details["reference_options"].pop("user_request", None)
                submission = {**submission, **details}
            if style_negative_prompt_template is None and reference_preparation is None:
                resolved_style = self._require_style_prompt_resolver().resolve(
                    style_name="default", user_prompt=prompt, user_negative_prompt=request_negative_prompt,
                    task_type="edit_image" if normalized_source_images else "draw",
                )
                prompt = resolved_style.positive_prompt
                style_negative_prompt_template = resolved_style.negative_prompt_template
            session_preference = self._get_session_preference(
                resolved_stream_id,
                resolved_user_id,
                resolved_group_id,
                resolved_platform,
            )
            resolved_model = draw_service.resolve_model_name(
                requested_model or session_preference["model"],
                allow_unknown_model=False,
            )
            # Preserve explicit overrides; each fallback instance owns its defaults.
            resolved_openai_mode = requested_openai_compatibility_mode or session_preference["openai_compatibility_mode"]
            resolved_novelai_mode = requested_novelai_mode or session_preference.get("novelai_mode", "")
            resolved_novelai_artist_tags = (
                session_preference.get("novelai_artist_tags", "")
                if requested_novelai_artist_tags is None else requested_novelai_artist_tags
            )
            provider_name = draw_service.router.get_model_provider(resolved_model)
            if not provider_name:
                raise ValueError(f"指定模型不可用：{resolved_model}")
            task_type = "edit_image" if normalized_source_images else "draw"
            if reference_preparation is not None:
                task_type = reference_preparation.expected_mode or task_type
                if not reference_preparation.expected_mode and not draw_service.router.evaluate_model_task_capability(resolved_model, task_type).allowed:
                    task_type = "edit_image"
            # 由同一能力入口处理平台限制、模型标记和手动名单。
            capability = draw_service.router.evaluate_model_task_capability(
                resolved_model,
                task_type,
            )
            if not capability.allowed:
                self.ctx.logger.warning(
                    "拒绝提交模型不支持的绘图任务: model=%s provider=%s task_type=%s "
                    "capability_source=%s source_image_count=%s reason=%s",
                    resolved_model,
                    provider_name,
                    task_type,
                    capability.source,
                    len(normalized_source_images),
                    capability.reason,
                )
                task_hint = "图生图" if task_type == "draw" else "文生图"
                raise ValueError(f"{capability.reason}。请改用 /绘图 {task_hint} <prompt>，或切换到支持当前任务的模型")

            if reference_preparation is not None:
                await reference_preparation.validate_known_inputs(draw_service.router, resolved_model)
            else:
                draw_service.router.validate_source_image_count(resolved_model, len(normalized_source_images))
            if not defer_prompt_review:
                await draw_service.review_prompt_or_raise(prompt)
            reservation = await self._reserve_submission_quota(
                resolved_user_id, resolved_group_id, resolved_stream_id, resolved_platform,
            )

            async def _refund_and_notify(task_id: str, status: str, reason: str) -> None:
                # 额度文件故障必须保留诊断，也不能阻止命令或已开启的失败通知。
                try:
                    await self._settle_submission_quota(
                        reservation, resolved_group_id, resolved_stream_id, task_id=task_id, consumed=False,
                    )
                finally:
                    await self._send_draw_failure_notice(
                        reason=reason,
                        stream_id=resolved_stream_id,
                        user_id=resolved_user_id,
                        group_id=resolved_group_id,
                        platform=resolved_platform,
                        task_id=task_id,
                        status=status,
                        from_command=from_command,
                    )

            async def _handle_task_successful(task_id: str, status: str, reason: str) -> None:
                if status == "delivery_unconfirmed":
                    # 生成已完成；没有一张获得发送回执时沿用原额度规则。
                    await _refund_and_notify(task_id, status, reason)
                    return
                await self._settle_submission_quota(
                    reservation, resolved_group_id, resolved_stream_id, task_id=task_id, consumed=True,
                )

            try:
                require_chat_access(self.config.general, live_context, self.ctx.logger)
                if submission and submission.get("origin") == "plugin":
                    require_integration_api(self.config.general, self.ctx.logger, "submit_chat")
                workspace.require_submission_ready(revision)
                return await draw_service.start_background_image_request(
                    prompt=prompt,
                    stream_id=resolved_stream_id,
                    resolved_model=resolved_model,
                    resolved_openai_mode=resolved_openai_mode,
                    provider_name=provider_name,
                    novelai_mode=resolved_novelai_mode,
                    novelai_artist_tags=resolved_novelai_artist_tags,
                    request_negative_prompt=request_negative_prompt.strip(),
                    style_negative_prompt_template=style_negative_prompt_template,
                    user_id=resolved_user_id,
                    group_id=resolved_group_id,
                    platform_name=resolved_platform,
                    source_image_bytes_list=normalized_source_images,
                    reference_preparation=reference_preparation,
                    source_image_urls=normalized_source_urls,
                    matched_message_id=matched_message_id,
                    notify_start=notify_start,
                    prompt_reviewed=not defer_prompt_review,
                    on_task_unsuccessful=_refund_and_notify,
                    on_task_successful=_handle_task_successful,
                    submission=submission,
                    quota_reservation_id=reservation.reservation_id if reservation is not None else "",
                )
            except (Exception, asyncio.CancelledError):
                await self._settle_submission_quota(
                    reservation, resolved_group_id, resolved_stream_id, consumed=False,
                )
                raise
