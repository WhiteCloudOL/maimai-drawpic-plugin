from typing import Any, Awaitable, Callable, List, Optional, TYPE_CHECKING
import asyncio
import inspect

from ..chat import ImageDeliveryError, ImageDeliveryUnconfirmedError
from ...infrastructure.concurrency import deadline_passed, run_owned_thread
from ...infrastructure.observability.redaction import validation_message
from ...infrastructure.storage.retention import CacheCapacityError
from ...domain.errors import ProviderError
from ...domain.references import PreparedRequest
from ...domain.task_errors import TaskRequestError, delivery_unconfirmed_message, provider_task_error, task_error
from ..moderation import ReviewError
from ..references.service import ReferencePreparation
from .admission import InactiveTask, require_active_task, update_task_owned
from .prompts import PromptRewriteError

if TYPE_CHECKING:
    from .service import DrawService


class ImageExecutionMixin:
    """ImageExecutionMixin 的独立绘图职责。"""

    async def _prepare_references(
        self: "DrawService", task_id: str, request: ReferencePreparation,
    ) -> PreparedRequest:
        """素材准备使用独立的时间预算，阶段进度只跟随仍在执行的任务。"""
        await update_task_owned(self.task_store, task_id, status="running", message="正在准备参考图片和预设")
        seconds = request.config.general.references.material_preparation_timeout_seconds

        async def show_progress(stage: str) -> None:
            await update_task_owned(self.task_store, task_id, status="running", message="正在" + stage)

        deadline = asyncio.timeout(seconds)
        try:
            async with deadline:
                prepared = await request.prepare(task_id, on_progress=show_progress)
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise asyncio.CancelledError
            if deadline_passed(deadline):
                raise TimeoutError
            return prepared
        except TimeoutError:
            if not deadline_passed(deadline):
                raise
            raise TaskRequestError(
                "MATERIAL_PREPARATION_TIMEOUT",
                f"参考素材准备超过 {seconds} 秒，超时阶段为{request.stage}。请调整素材准备时限或直接提供图片",
            ) from None

    async def _cache_reviewed_images(
        self: "DrawService", task_id: str, reviewed_images: List[bytes], *, deliver: bool,
    ) -> str:
        """先持久化审核后的投递数量，缓存失败时按已生成状态继续处理。"""
        await update_task_owned(
            self.task_store, task_id, status="running", message="图片已生成，正在保存结果",
            expected_delivery_count=len(reviewed_images) if deliver else 0,
        )
        if self.result_store is None:
            return ""
        result_count = 0
        cache_message = ""
        try:
            result_count = await run_owned_thread(self.result_store.save, task_id, reviewed_images)
        except CacheCapacityError as exc:
            cache_message = f"；图片未缓存：{exc}，可在 MaiBot 插件配置页调整缓存上限"
            self.ctx.logger.warning("绘图结果未缓存: task_id=%s reason=%s", task_id, exc)
        except OSError as exc:
            cache_message = "；本地缓存写入失败，请检查磁盘空间和权限"
            self.ctx.logger.error(
                "绘图结果写入失败: task_id=%s error_type=%s errno=%s", task_id, type(exc).__name__, exc.errno,
                exc_info=True,
            )
        await update_task_owned(
            self.task_store, task_id, status="running", message="图片已生成", result_count=result_count,
        )
        return cache_message

    async def _background_image_request(
        self: "DrawService",
        *,
        task_id: str,
        prompt: str,
        stream_id: str,
        resolved_model: str,
        openai_compatibility_mode: str = "",
        novelai_mode: str = "",
        novelai_artist_tags: str = "",
        request_negative_prompt: str = "",
        style_negative_prompt_template: str = "",
        source_image_bytes_list: list[bytes] | None = None,
        source_image_urls: list[str] | None = None,
        matched_message_id: str = "",
        user_id: str = "",
        group_id: str = "",
        platform_name: str = "qq",
        prompt_reviewed: bool = True,
        on_task_unsuccessful: Callable[[str, str, str], Awaitable[None] | None] | None = None,
        on_task_successful: Callable[[str, str, str], Awaitable[None] | None] | None = None,
        reference_preparation: Optional[ReferencePreparation] = None,
    ) -> None:
        """后台执行绘图任务，源图为空时文生图，存在源图时图生图。"""

        self._started_task_ids.add(task_id)
        notified = False
        delivery_started = False
        strict_reference_inputs = False
        confirmed_count = 0
        cache_message = ""
        phase = "准备绘图"

        def remember_receipt(count: int) -> None:
            nonlocal confirmed_count
            confirmed_count = count

        def validate_submission() -> None:
            # 改写、等待平台和编码图片期间，状态或素材权限仍可能变化。
            require_active_task(self.task_store.get_task(task_id))
            if reference_preparation is not None:
                reference_preparation.validate_reference_usage()

        async def _update_terminal(**changes: Any) -> None:
            await self.persist_terminal(task_id, **changes)

        async def _notify_task(status: str, reason: str) -> None:
            nonlocal notified
            if notified:
                return
            notified = True
            # 零回执属于已生成、送达未确认。由成功回调按投递状态处理退款和提示。
            successful = status in {"completed", "delivery_unconfirmed"}
            callback = on_task_successful if successful else on_task_unsuccessful
            if callback is None:
                return
            try:
                result = callback(task_id, status, self.task_store.sanitize_message(reason))
                if inspect.isawaitable(result):
                    await result
            except Exception:
                self.ctx.logger.exception("绘图任务结算回调失败: task_id=%s status=%s", task_id, status)

        async def _finish_unconfirmed(count: int, detail: str = "") -> None:
            message = delivery_unconfirmed_message(count)
            await _update_terminal(
                status="completed", message=message + cache_message, sent_count=count,
                delivery_unconfirmed=True, error=task_error("DELIVERY_UNCONFIRMED", detail or message),
            )
            await _notify_task("completed" if count else "delivery_unconfirmed", message)
            self.ctx.logger.warning("绘图任务投递结果待确认: task_id=%s sent_count=%s", task_id, count)

        normalized_source_images = source_image_bytes_list or []
        normalized_source_urls = source_image_urls or [""] * len(normalized_source_images)
        task_type = "edit_image" if normalized_source_images else "draw"
        prepared_references = None
        try:
            if reference_preparation is not None:
                phase = "准备参考素材"
                prepared = await self._prepare_references(task_id, reference_preparation)
                prompt = prepared.prompt
                style_negative_prompt_template = prepared.negative_template
                normalized_source_images, normalized_source_urls = prepared.images, prepared.urls
                task_type = prepared.task_type
                strict_reference_inputs = prepared.strict_reference_inputs

                self.router.validate_source_image_count(resolved_model, len(normalized_source_images))
                if normalized_source_images and any(not url for url in normalized_source_urls):
                    self.router.validate_local_source_images(resolved_model)
                prepared_references = {
                    "preset": prepared.style, "count": len(prepared.images), "sources": list(prepared.sources),
                    **({"optional_skipped": True} if prepared.optional_skipped else {}),
                }
            if not prompt_reviewed:
                phase = "审核提示词"
                await update_task_owned(
                    self.task_store, task_id, status="running", message="正在审核提示词",
                    task_type=task_type, prepared_references=prepared_references,
                )
                await self.review_prompt_or_raise(prompt, task_id=task_id)
            await update_task_owned(
                self.task_store, task_id, status="running", task_type=task_type,
                message="图片正在编辑中" if task_type == "edit_image" else "图片正在生成中",
                prepared_references=prepared_references if prompt_reviewed else None,
            )
            phase = "执行绘图请求"
            primary_attempt = self._build_image_request_attempt(
                model=resolved_model,
                task_type=task_type,
                openai_compatibility_mode=openai_compatibility_mode,
                novelai_mode=novelai_mode,
                novelai_artist_tags=novelai_artist_tags,
            )
            image_bytes_list, successful_attempt, attempt_errors = await self._execute_request_plan(
                primary_attempt=primary_attempt,
                primary_model=resolved_model,
                prompt=prompt,
                task_id=task_id,
                task_type=task_type,
                openai_compatibility_mode=openai_compatibility_mode,
                novelai_mode=novelai_mode,
                novelai_artist_tags=novelai_artist_tags,
                source_image_bytes_list=normalized_source_images,
                source_image_urls=normalized_source_urls,
                matched_message_id=matched_message_id,
                request_negative_prompt=request_negative_prompt,
                style_negative_prompt_template=style_negative_prompt_template,
                strict_reference_inputs=strict_reference_inputs,
                validate_reference_usage=validate_submission,
            )

            phase = "审核生成图片"
            await update_task_owned(
                self.task_store,
                task_id,
                status="running",
                message="图片已生成，正在审核结果",
                generated_count=len(image_bytes_list),
                model=successful_attempt.model,
                provider=successful_attempt.provider_name,
            )
            reviewed_images, rejected_reasons = await self.filter_reviewed_images(prompt, image_bytes_list, task_id=task_id)
            if not reviewed_images:
                review_reason_text = "；".join(rejected_reasons) if rejected_reasons else "审核未通过"
                if successful_attempt.is_fallback and attempt_errors:
                    review_reason_text = f"首选模型失败后使用备选模型生成，但图片审核未通过：{review_reason_text}"
                await _update_terminal(
                    status="rejected",
                    message=review_reason_text,
                    error=task_error("MODERATION_REJECTED", review_reason_text),
                    model=successful_attempt.model,
                    provider=successful_attempt.provider_name,
                )
                await _notify_task("rejected", review_reason_text)
                self.ctx.logger.warning(
                    "绘图任务审核未通过: task_id=%s task_type=%s provider=%s model=%s is_fallback=%s error=%s",
                    task_id,
                    task_type,
                    successful_attempt.provider_name,
                    successful_attempt.model,
                    successful_attempt.is_fallback,
                    review_reason_text,
                )
                return

            phase = "保存绘图结果"
            cache_message = await self._cache_reviewed_images(task_id, reviewed_images, deliver=bool(stream_id))
            sent_count = 0
            if stream_id:
                phase = "投递绘图结果"
                delivery_started = True
                sent_count = await self.stream_service.send_generated_images_with_fallback(
                    stream_id=stream_id,
                    image_bytes_list=reviewed_images,
                    user_id=user_id,
                    group_id=group_id,
                    platform=platform_name,
                    task_id=task_id,
                    provider=successful_attempt.provider_name,
                    model=successful_attempt.model,
                    sync_to_maisaka_history=self.router.config.general.sync_generated_images_to_history,
                    task_type=task_type,
                    source_image_count=len(normalized_source_images),
                    on_receipt=remember_receipt,
                )
                delivery_started = False
                if type(sent_count) is not int or not 0 < sent_count <= len(reviewed_images):
                    await _finish_unconfirmed(confirmed_count)
                    return
            elif self.router.config.general.sync_generated_images_to_history:
                self.ctx.logger.debug(
                    "生成结果未投递，跳过会话历史同步: task_id=%s task_type=%s provider=%s model=%s "
                    "source_image_count=%s history_sync_requested=False",
                    task_id, task_type, successful_attempt.provider_name, successful_attempt.model,
                    len(normalized_source_images),
                )
            success_message = (
                f"图片已发送，数量={sent_count}" if stream_id else f"图片已生成，数量={len(reviewed_images)}"
            )
            if successful_attempt.is_fallback:
                action = "发送" if stream_id else "生成"
                success_message = f"首选模型失败，已使用生图备选模型{action}图片，数量={sent_count if stream_id else len(reviewed_images)}"
            success_message += cache_message
            await _update_terminal(
                status="completed",
                message=success_message,
                sent_count=sent_count,
                model=successful_attempt.model,
                provider=successful_attempt.provider_name,
            )
            await _notify_task("completed", success_message)
            self.ctx.logger.info(
                "绘图任务完成: task_id=%s task_type=%s provider=%s model=%s is_fallback=%s sent_count=%s source_image_count=%s previous_error_count=%s",
                task_id,
                task_type,
                successful_attempt.provider_name,
                successful_attempt.model,
                successful_attempt.is_fallback,
                sent_count,
                len(normalized_source_images),
                len(attempt_errors),
            )
        except (asyncio.CancelledError, InactiveTask) as stopped:
            settled = self.task_store.get_task(task_id)
            if settled is not None and settled.status in {"completed", "failed", "rejected"}:
                # 终态写入可能先于取消完成，按已保存的结果结算，不能重新标记为失败。
                no_receipt = settled.status == "completed" and settled.delivery_unconfirmed and not settled.sent_count
                await _notify_task("delivery_unconfirmed" if no_receipt else settled.status, settled.message)
            elif isinstance(stopped, InactiveTask):
                await _notify_task("failed", "任务记录已失效")
            elif delivery_started and confirmed_count:
                # 至少一张已有回执。取消后续等待不能抹去已送达的图片，仍按部分送达结算。
                await _finish_unconfirmed(confirmed_count)
            else:
                message = "已取消等待，图片已生成，送达状态未确认，请核对聊天记录" if delivery_started else "任务已取消"
                await _update_terminal(
                    status="failed", message=message,
                    error=task_error("CANCELLED", message if delivery_started else "本地等待已取消，不代表上游撤单或停止计费"),
                    delivery_unconfirmed=delivery_started,
                )
                await _notify_task("cancelled", message)
            if isinstance(stopped, InactiveTask):
                return
            self.ctx.logger.info(
                "绘图任务收到取消请求: task_id=%s task_type=%s model=%s", task_id, task_type, resolved_model
            )
            raise
        except ReviewError as exc:
            message = self.task_store.sanitize_message(str(exc))
            code = "REVIEW_TIMEOUT" if exc.code == "REVIEW_TIMEOUT" else "REVIEW_FAILED"
            await _update_terminal(status="failed", message=message, error=task_error(code, message))
            await _notify_task("failed", message)
            self.ctx.logger.error(
                "审核未完成: task_id=%s task_type=%s code=%s reason=%s", task_id, task_type, exc.code, message,
            )
        except PromptRewriteError as exc:
            message = self.task_store.sanitize_message(str(exc))
            await _update_terminal(status="failed", message=message, error=task_error(exc.code, message))
            await _notify_task("failed", message)
            self.ctx.logger.error(
                "提示词改写终止: task_id=%s task_type=%s model=%s code=%s reason=%s",
                task_id, task_type, self.router.config.general.prompt_rewrite_model, exc.code, message,
            )
        except TaskRequestError as exc:
            message = self.task_store.sanitize_message(str(exc))
            await _update_terminal(
                status="failed", message=message, error=task_error(exc.code, message, retry_submit=exc.retry_submit),
            )
            await _notify_task("failed", message)
            failure = exc.code.startswith("UPSTREAM_") or exc.code in {
                "RESULT_UNAVAILABLE", "REFERENCE_RECOGNITION_FAILED", "MATERIAL_PREPARATION_TIMEOUT",
                "WEB_MATERIAL_UNAVAILABLE", "CHAT_MATERIAL_UNAVAILABLE",
            }
            log = self.ctx.logger.error if failure else self.ctx.logger.warning
            log("绘图任务终止: task_id=%s task_type=%s model=%s source_image_count=%s phase=%s code=%s reason=%s",
                task_id, task_type, resolved_model, len(normalized_source_images), phase, exc.code, message)
        except ProviderError as exc:
            status = "rejected" if exc.rejected else "failed"
            message = self.task_store.sanitize_message(str(exc))
            await _update_terminal(
                status=status,
                message=message,
                error=provider_task_error(exc, message),
            )
            await _notify_task(status, message)
            log = self.ctx.logger.warning if exc.rejected else self.ctx.logger.error
            log("绘图请求已终止: task_id=%s task_type=%s status=%s model=%s source_image_count=%s reason=%s",
                task_id, task_type, status, resolved_model, len(normalized_source_images), message)
        except ImageDeliveryUnconfirmedError as exc:
            await _finish_unconfirmed(exc.sent_count, str(exc))
        except ImageDeliveryError as exc:
            if exc.sent_count <= 0:
                await _update_terminal(
                    status="failed",
                    message=str(exc),
                    error=task_error("DELIVERY_FAILED", str(exc)),
                )
                await _notify_task("delivery_failed", str(exc))
                self.ctx.logger.error(
                    "绘图任务投递失败: task_id=%s task_type=%s model=%s error=%s",
                    task_id,
                    task_type,
                    resolved_model,
                    exc,
                )
                return

            partial_message = f"部分图片已发送，数量={exc.sent_count}；其余图片投递失败：{exc}"
            await _update_terminal(
                status="completed",
                message=partial_message,
                sent_count=exc.sent_count,
            )
            await _notify_task("completed", partial_message)
            self.ctx.logger.warning(
                "绘图任务部分投递完成: task_id=%s task_type=%s model=%s sent_count=%s error=%s",
                task_id,
                task_type,
                resolved_model,
                exc.sent_count,
                exc,
            )
        except Exception as exc:
            # 平台响应、审核和搜索的已知错误已在各自阶段归类，不能把本地异常误报为平台拒绝。
            if delivery_started:
                await _finish_unconfirmed(confirmed_count)
            else:
                if isinstance(exc, TimeoutError):
                    message, code = f"{phase}超时，请先核对任务记录", "EXECUTION_TIMEOUT"
                elif isinstance(exc, ValueError):
                    message, code = self.task_store.sanitize_message(validation_message(exc)), "INVALID_REQUEST"
                else:
                    message, code = f"{phase}失败，请查看任务日志", "EXECUTION_FAILED"
                await _update_terminal(status="failed", message=message, error=task_error(code, message))
                await _notify_task("failed", message)
            self.ctx.logger.error(
                "绘图执行异常: task_id=%s task_type=%s model=%s phase=%s error_type=%s",
                task_id, task_type, resolved_model, phase, type(exc).__name__, exc_info=True,
            )
        finally:
            if not notified:
                await _notify_task("failed", "任务执行中断，未完成结算")
