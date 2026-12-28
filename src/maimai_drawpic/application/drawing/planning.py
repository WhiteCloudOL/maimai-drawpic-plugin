from typing import Any, Callable, List, Optional, TYPE_CHECKING
import asyncio
import inspect

from ...infrastructure.concurrency import deadline_passed, run_owned_thread
from ...infrastructure.media.collection import validate_result_images
from ...infrastructure.providers.requests import submission_scope
from ...domain.errors import ProviderResultError
from ...domain.styles import StylePromptResolver
from ..routing.types import UrlImageEditor
from .prompts import RewriteCache
from .types import ImageRequestAttempt

if TYPE_CHECKING:
    from .service import DrawService


class RequestPlanningMixin:
    """RequestPlanningMixin 的独立绘图职责。"""

    async def run_provider_call(
        self: "DrawService", call: Any, *args: Any, timeout_seconds: Optional[int] = None,
        validate_reference_usage: Optional[Callable[[], None]] = None,
        reference_images: Optional[List[bytes]] = None,
    ) -> List[bytes]:
        """执行图片请求，并按插件配置控制后台任务超时。"""

        if timeout_seconds is None:
            timeout_seconds = self.resolve_request_timeout_seconds()
        deadline = asyncio.timeout(timeout_seconds)
        with submission_scope(validate_reference_usage, timeout_seconds):
            async with deadline:
                if inspect.iscoroutinefunction(call):
                    image_bytes_list = await call(*args)
                else:
                    # Cancelling the asyncio wrapper cannot stop an SDK thread. Keep this
                    # drawing task (and its quota/capacity) alive until the worker exits.
                    image_bytes_list = await run_owned_thread(call, *args)
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise asyncio.CancelledError
            if deadline_passed(deadline):
                raise TimeoutError
        # 解码大图会占用 CPU，必须在线程中校验，避免阻塞其他会话的任务。
        def collect() -> List[bytes]:
            # 原始批次先做总量校验。仅按完整字节排除源图回显及重复结果，不丢弃局部编辑。
            images = validate_result_images(image_bytes_list)
            sources = set(reference_images or ())
            unique = list(dict.fromkeys(image for image in images if image not in sources))
            if images and not unique:
                raise ProviderResultError("图片平台只返回了原始参考图，未收到新的生成结果，未重新提交生成")
            return unique

        return await asyncio.to_thread(collect)

    def _build_image_request_attempt(
        self: "DrawService",
        *,
        model: str,
        task_type: str,
        openai_compatibility_mode: str,
        novelai_mode: str = "",
        novelai_artist_tags: str = "",
        is_fallback: bool = False,
    ) -> ImageRequestAttempt:
        """构建一次图片请求尝试的最终模型与提供商信息。"""

        provider_name = self.router.get_model_provider(model)
        if not provider_name:
            raise ValueError(f"指定模型不可用：{model}")

        effective_model = model
        if provider_name == "novelai":
            novelai_mode = self.router.resolve_novelai_mode_for_model(model, novelai_mode)
            effective_model = self.router.resolve_novelai_model_for_mode(model, novelai_mode)
            provider_name = self.router.get_model_provider(effective_model)
            if provider_name != "novelai":
                raise ValueError(
                    f"NovelAI {novelai_mode} 模式需要模型 "
                    f"{effective_model}，请先在 novelai.models 中启用该模型"
                )
            if effective_model != model:
                self.ctx.logger.debug(
                    "NovelAI V3 模型按 mode 自动切换: original_model=%s effective_model=%s mode=%s is_fallback=%s",
                    model,
                    effective_model,
                    novelai_mode,
                    is_fallback,
                )

        capability = self.router.evaluate_model_task_capability(
            effective_model,
            task_type,
        )
        if not capability.allowed:
            self.ctx.logger.warning(
                "拒绝构建不支持的绘图尝试: model=%s provider=%s task_type=%s "
                "capability_source=%s reason=%s is_fallback=%s",
                effective_model,
                provider_name,
                task_type,
                capability.source,
                capability.reason,
                is_fallback,
            )
            task_hint = "图生图" if task_type == "draw" else "文生图"
            raise ValueError(f"{capability.reason}。请改用{task_hint}，或切换到支持当前任务的模型")

        return ImageRequestAttempt(
            model=effective_model,
            provider_name=provider_name,
            openai_compatibility_mode=self.router.resolve_openai_compatibility_mode(
                openai_compatibility_mode,
                effective_model,
            ),
            novelai_mode=(
                self.router.resolve_novelai_mode_for_model(effective_model, novelai_mode)
                if provider_name == "novelai"
                else ""
            ),
            novelai_artist_tags=(
                self.router.resolve_novelai_artist_tags_for_model(effective_model, novelai_artist_tags)
                if provider_name == "novelai"
                else ""
            ),
            is_fallback=is_fallback,
        )

    def _build_fallback_image_request_attempt(
        self: "DrawService",
        *,
        primary_model: str,
        primary_effective_model: str,
        task_type: str,
        openai_compatibility_mode: str,
        novelai_mode: str = "",
        novelai_artist_tags: str = "",
        fallback_model: str = "",
    ) -> ImageRequestAttempt | None:
        """在首选模型失败后构建备选模型请求。"""

        fallback_model = fallback_model or self.router.resolve_fallback_model(primary_model)
        if not fallback_model:
            return None

        try:
            fallback_attempt = self._build_image_request_attempt(
                model=fallback_model,
                task_type=task_type,
                openai_compatibility_mode=openai_compatibility_mode,
                novelai_mode=novelai_mode,
                novelai_artist_tags=novelai_artist_tags,
                is_fallback=True,
            )
        except Exception as exc:
            self.ctx.logger.warning(
                "生图备选模型解析失败，跳过备选尝试: primary_model=%s fallback_model=%s task_type=%s error=%s",
                primary_model,
                fallback_model,
                task_type,
                exc,
            )
            return None

        if fallback_attempt.model == primary_effective_model:
            self.ctx.logger.warning(
                "生图备选模型与首选模型最终解析结果相同，跳过备选尝试: primary_model=%s fallback_model=%s effective_model=%s",
                primary_model,
                fallback_model,
                fallback_attempt.model,
            )
            return None

        return fallback_attempt

    async def _run_image_request_attempt(
        self: "DrawService",
        *,
        attempt: ImageRequestAttempt,
        prompt: str,
        task_id: str,
        task_type: str,
        source_image_bytes_list: list[bytes],
        source_image_urls: list[str],
        matched_message_id: str,
        request_negative_prompt: str = "",
        style_negative_prompt_template: str = "",
        validate_reference_usage: Optional[Callable[[], None]] = None,
        rewrite_cache: Optional[RewriteCache] = None,
    ) -> list[bytes]:
        """执行单次图片请求尝试。"""

        provider_name = attempt.provider_name
        if task_type == "edit_image":
            self.router.validate_source_image_count(attempt.model, len(source_image_bytes_list))
        provider_prompt = prompt
        negative_config = self.router.get_negative_prompt_config(attempt.model)
        provider_negative_prompt = StylePromptResolver.render_negative_prompt(
            style_negative_prompt_template,
            self.router.resolve_negative_prompt(attempt.model, request_negative_prompt, task_type),
        )
        v4_negative_prompt = (
            self.router.resolve_v4_negative_prompt(attempt.model) if provider_name == "novelai" else None
        )
        characters = [] if v4_negative_prompt is None else v4_negative_prompt["caption"].get("char_captions", [])
        supports_negative_prompt = self.router.supports_separate_negative_prompt(
            attempt.model,
            task_type,
        )
        self.ctx.logger.debug(
            "反向提示词处理: task_id=%s task_type=%s provider=%s model=%s enabled=%s "
            "request_ignored=%s style_present=%s negative_len=%s character_count=%s transport=%s",
            task_id, task_type, provider_name, attempt.model, negative_config.negative_prompt_enabled,
            bool(request_negative_prompt.strip()) and not negative_config.negative_prompt_enabled,
            bool(style_negative_prompt_template.strip(" \t\r\n,").replace("{negative_prompt}", "")),
            len(provider_negative_prompt),
            len(characters),
            "none" if not provider_negative_prompt and not characters else "separate" if supports_negative_prompt else "merged",
        )
        provider_prompt = await self._rewrite_for_attempt(
            provider_prompt, provider_name, attempt.model, cache=rewrite_cache, slot="positive",
        )
        if validate_reference_usage is not None:
            validate_reference_usage()
        provider_negative_prompt = await self._rewrite_negative_prompt(
            provider_negative_prompt, provider_name, attempt.model, task_id=task_id, cache=rewrite_cache,
        )
        for index, character in enumerate(characters, start=1):
            # 角色列表的位置与坐标共同表达归属，不能过滤空项或在角色之间合并词条。
            if "char_caption" in character:
                if validate_reference_usage is not None:
                    validate_reference_usage()
                character["char_caption"] = await self._rewrite_negative_prompt(
                    character["char_caption"], provider_name, attempt.model, task_id=task_id, role_index=index,
                    cache=rewrite_cache,
                )
        if v4_negative_prompt is not None:
            v4_negative_prompt["caption"]["base_caption"] = provider_negative_prompt
            self.ctx.logger.debug(
                "NAI 角色反向词处理完成: task_id=%s model=%s character_count=%s nonempty_count=%s",
                task_id, attempt.model, len(characters),
                sum(bool(character.get("char_caption", "")) for character in characters),
            )
        if provider_negative_prompt and not supports_negative_prompt:
            provider_prompt = self.router.merge_prompt_parts(
                provider_prompt, f"Negative prompt: {provider_negative_prompt}",
            )
            provider_negative_prompt = ""
        if validate_reference_usage is not None:
            validate_reference_usage()
        image_platform, provider_name = self.router.require_platform_for_model(
            attempt.model,
            attempt.openai_compatibility_mode,
            request_negative_prompt=provider_negative_prompt,
            prepared_negative_prompt=provider_negative_prompt,
            prepared_v4_negative_prompt=v4_negative_prompt,
            novelai_mode=attempt.novelai_mode,
            novelai_artist_tags=attempt.novelai_artist_tags,
        )
        timeout_seconds = self.router.resolve_model_request_timeout_seconds(attempt.model)

        if task_type == "edit_image":
            self.ctx.logger.debug(
                "开始绘图任务尝试: task_id=%s task_type=%s provider=%s model=%s is_fallback=%s source_image_count=%s source_image_bytes_lengths=%s matched_message_id=%s prompt_len=%s",
                task_id,
                task_type,
                provider_name,
                attempt.model,
                attempt.is_fallback,
                len(source_image_bytes_list),
                [len(image_bytes) for image_bytes in source_image_bytes_list],
                matched_message_id,
                len(provider_prompt),
            )
            if provider_name == "aliyun":
                if not isinstance(image_platform, UrlImageEditor):
                    raise ValueError("阿里云平台缺少参考图片接口")
                return await self.run_provider_call(
                    image_platform.edit_images_with_urls,
                    provider_prompt,
                    attempt.model,
                    source_image_bytes_list,
                    source_image_urls,
                    1,
                    timeout_seconds=timeout_seconds, validate_reference_usage=validate_reference_usage,
                    reference_images=source_image_bytes_list,
                )
            return await self.run_provider_call(
                image_platform.edit_images,
                provider_prompt,
                attempt.model,
                source_image_bytes_list,
                1,
                timeout_seconds=timeout_seconds, validate_reference_usage=validate_reference_usage,
                reference_images=source_image_bytes_list,
            )

        self.ctx.logger.debug(
            "开始绘图任务尝试: task_id=%s task_type=%s provider=%s model=%s is_fallback=%s source_image_count=0 prompt_len=%s",
            task_id,
            task_type,
            provider_name,
            attempt.model,
            attempt.is_fallback,
            len(provider_prompt),
        )
        return await self.run_provider_call(
            image_platform.generate_images,
            provider_prompt,
            attempt.model,
            1,
            timeout_seconds=timeout_seconds, validate_reference_usage=validate_reference_usage,
        )

    @staticmethod
    def _format_attempt_error(attempt: ImageRequestAttempt, error_message: str) -> str:
        """格式化一次模型尝试失败信息。"""

        role_name = "备选模型" if attempt.is_fallback else "首选模型"
        return f"{role_name} {attempt.provider_name}:{attempt.model} 失败：{error_message}"
