from typing import Dict, Optional, Tuple, TYPE_CHECKING
import asyncio
import re
import unicodedata

from ..llm import generate_with_deadline, llm_output_issue, resolve_llm_route
from ...domain.errors import ProviderRequestError
from ...domain.styles import deduplicate_negative_prompt
from ...infrastructure.http import sanitize_provider_text

if TYPE_CHECKING:
    from .service import DrawService


RewriteCache = Dict[Tuple[str, str, str, str, str, int, int], str]
_REFUSAL = re.compile(
    r"^(?:(?:(?:i(?:['’]m| am) )?sorry[,!. ]+)?i (?:can(?:not|['’]t)|am unable to|won['’]t) "
    r"(?:help|assist|comply|fulfill|generate|provide|translate|rewrite)\b"
    r"|(?:很?抱歉|对不起)[,. ]*我?(?:无法|不能)(?:帮助|协助|完成|满足|生成|提供|翻译|改写))", re.I,
)
_ERROR_OUTPUT = re.compile(
    r"^(?:HTTP/[\d.]+\s+[45]\d\d\b|(?:error|request failed)\s*:|<!doctype\s+html|<html\b"
    r'|\{\s*"(?:error|reasoning|tool_calls|choices|success|message)"\s*:)', re.I,
)


class PromptRewriteError(RuntimeError):
    """英文改写未完成，本次尝试尚未请求绘图平台。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class PromptReviewMixin:
    """PromptReviewMixin 的独立绘图职责。"""

    async def review_prompt_or_raise(self: "DrawService", prompt: str, *, task_id: str = "") -> None:
        """在提交绘图请求前审核提示词。"""

        if not self.moderation_service.is_prompt_review_enabled():
            return

        try:
            review_result = await self.moderation_service.review_prompt(prompt, task_id=task_id)
        except Exception as exc:
            self.ctx.logger.warning("提示词审核终止: task_id=%s error_type=%s", task_id, type(exc).__name__)
            raise
        if review_result.passed:
            self.ctx.logger.debug("提示词审核通过: task_id=%s", task_id)
        else:
            self.ctx.logger.warning("提示词审核未通过: task_id=%s", task_id)
        if not review_result.passed:
            reason_suffix = f"原因：{review_result.reason}" if review_result.reason else "原因：审核模型判定为不通过"
            raise ProviderRequestError(
                400, "content_policy_violation", f"提示词审核未通过，已拒绝本次绘图请求。{reason_suffix}"
            )

    async def rewrite_prompt_to_english_if_needed(
        self: "DrawService",
        prompt: str,
        provider_name: str,
        model: str,
    ) -> str:
        """按提供商配置把提示词改写为英文。"""

        if not self.router.should_rewrite_prompt_to_english(provider_name, model):
            return prompt

        settings = self.router.config.general
        timeout = settings.prompt_rewrite_timeout_seconds
        route = resolve_llm_route(settings.prompt_rewrite_model, default_task="replyer")
        rewritten_prompt = ""
        validation_error = ""
        for attempt_index in range(self.PROMPT_REWRITE_ATTEMPTS):
            rendered_prompt = (
                self.ENGLISH_PROMPT_REWRITE_PROMPT.format(user_prompt=prompt)
                if attempt_index == 0
                else self.ENGLISH_PROMPT_REPAIR_PROMPT.format(
                    validation_error=validation_error,
                    user_prompt=prompt,
                    rewritten_prompt=rewritten_prompt,
                )
            )
            try:
                response = await generate_with_deadline(
                    self.ctx, rendered_prompt, **route, temperature=0.0,
                    max_tokens=settings.prompt_rewrite_max_tokens, timeout_seconds=timeout,
                )
            except TimeoutError:
                raise PromptRewriteError("PROMPT_REWRITE_TIMEOUT", f"英文提示词改写超时，超过 {timeout} 秒") from None
            except Exception as exc:
                detail = sanitize_provider_text(exc) or type(exc).__name__
                raise PromptRewriteError("PROMPT_REWRITE_FAILED", f"英文提示词改写失败：{detail}") from exc
            issue = llm_output_issue(response, max_tokens=settings.prompt_rewrite_max_tokens)
            if issue == "truncated":
                raise PromptRewriteError("PROMPT_REWRITE_FAILED", "英文提示词改写结果可能被截断，请调高改写输出上限")
            if issue == "refused":
                raise PromptRewriteError("PROMPT_REWRITE_FAILED", "英文提示词改写模型拒绝了请求")
            if issue:
                error = response.get("error") if isinstance(response, dict) else None
                detail = sanitize_provider_text(error or "模型未正常完成改写")
                raise PromptRewriteError("PROMPT_REWRITE_FAILED", f"英文提示词改写失败：{detail}")
            text = response.get("response")
            rewritten_prompt = self._normalize_rewritten_prompt(text if isinstance(text, str) else "")
            if _REFUSAL.match(rewritten_prompt):
                raise PromptRewriteError("PROMPT_REWRITE_FAILED", "英文提示词改写模型拒绝了请求")
            if _ERROR_OUTPUT.match(rewritten_prompt):
                raise PromptRewriteError("PROMPT_REWRITE_FAILED", "英文提示词改写模型返回了错误响应")
            validation_error = self._get_english_prompt_validation_error(rewritten_prompt)
            if not validation_error:
                self.ctx.logger.debug(
                    "提示词英文改写完成: provider=%s model=%s original_len=%s rewritten_len=%s",
                    provider_name,
                    model,
                    len(prompt),
                    len(rewritten_prompt),
                )
                return rewritten_prompt

        raise PromptRewriteError("PROMPT_REWRITE_FAILED", f"英文提示词改写失败：{validation_error or '改写结果为空'}")

    async def _rewrite_for_attempt(
        self: "DrawService", prompt: str, provider_name: str, model: str, *, cache: Optional[RewriteCache], slot: str,
    ) -> str:
        """同一任务重试时按实际模型、配置、原词及角色位置复用成功结果。"""
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise asyncio.CancelledError
        if cache is None or not self.router.should_rewrite_prompt_to_english(provider_name, model):
            return await self.rewrite_prompt_to_english_if_needed(prompt, provider_name, model)
        settings = self.router.config.general
        key = (
            provider_name, model, slot, prompt, settings.prompt_rewrite_model,
            settings.prompt_rewrite_max_tokens, settings.prompt_rewrite_timeout_seconds,
        )
        if key not in cache:
            cache[key] = await self.rewrite_prompt_to_english_if_needed(prompt, provider_name, model)
        return cache[key]

    async def _rewrite_negative_prompt(
        self: "DrawService",
        prompt: str,
        provider_name: str,
        model: str,
        *,
        task_id: str,
        role_index: Optional[int] = None,
        cache: Optional[RewriteCache] = None,
    ) -> str:
        """全图与单个角色分别去重、改写，空角色占位不发起 LLM 调用。"""

        normalized_prompt = deduplicate_negative_prompt(prompt)
        if not normalized_prompt:
            return ""
        self.ctx.logger.debug(
            "准备反向提示词英文改写: task_id=%s provider=%s model=%s role_index=%s rewrite_enabled=%s negative_len=%s",
            task_id, provider_name, model, role_index,
            self.router.should_rewrite_prompt_to_english(provider_name, model), len(normalized_prompt),
        )
        try:
            return deduplicate_negative_prompt(
                await self._rewrite_for_attempt(
                    normalized_prompt, provider_name, model, cache=cache,
                    slot="negative" if role_index is None else f"character:{role_index}",
                )
            )
        except Exception as exc:
            self.ctx.logger.error(
                "反向提示词英文改写失败: task_id=%s provider=%s model=%s role_index=%s error_type=%s",
                task_id, provider_name, model, role_index, type(exc).__name__,
            )
            role_description = "" if role_index is None else f"第 {role_index} 个角色"
            code = exc.code if isinstance(exc, PromptRewriteError) else "PROMPT_REWRITE_FAILED"
            detail = str(exc).removeprefix("英文提示词改写失败：")
            raise PromptRewriteError(code, f"{role_description}反向提示词英文改写失败：{detail}") from exc

    @classmethod
    def _normalize_rewritten_prompt(cls: "type[DrawService]", prompt: str) -> str:
        """清理 LLM 可能包裹在结果外侧的格式符。"""

        normalized_prompt = prompt.strip().lstrip("\ufeff")
        # 思考只能出现在开头。围栏和思考标签残缺时重新请求，不能把分析当成最终提示词。
        if think := re.match(r"<(think|thinking|reasoning)>.*?</\1>\s*", normalized_prompt, re.I | re.S):
            normalized_prompt = normalized_prompt[think.end():]
        if fence := re.fullmatch(r"```(?:text|plaintext|prompt)?[ \t]*\r?\n(.*?)\r?\n[ \t]*```", normalized_prompt, re.I | re.S):
            normalized_prompt = fence[1].strip()
        if "```" in normalized_prompt or re.search(r"</?(?:think|thinking|reasoning)\b", normalized_prompt, re.I):
            return ""
        if (
            len(normalized_prompt) >= 2
            and normalized_prompt[0] == normalized_prompt[-1]
            and normalized_prompt[0] in {'"', "'"}
        ):
            normalized_prompt = normalized_prompt[1:-1].strip()
        normalized_prompt = unicodedata.normalize("NFKC", normalized_prompt)
        normalized_prompt = normalized_prompt.translate(cls.PROMPT_PUNCTUATION_TRANSLATION)
        normalized_prompt = re.sub(r"[ \t]+", " ", normalized_prompt)
        normalized_prompt = re.sub(r"\s*,\s*", ", ", normalized_prompt)
        normalized_prompt = re.sub(r"\s*\n\s*", "\n", normalized_prompt)
        return normalized_prompt.strip(" \t\r\n,")

    @classmethod
    def _get_english_prompt_validation_error(cls: "type[DrawService]", prompt: str) -> str:
        """返回英文提示词校验错误，空字符串表示通过。"""

        if not prompt.strip():
            return "改写结果为空"

        if re.search(r"[\x00-\x09\x0b-\x1f\x7f]", prompt):
            return "改写结果含有控制字符"

        invalid_match = cls.NON_ENGLISH_PROMPT_PATTERN.search(prompt)
        if invalid_match is None:
            return ""

        invalid_char = invalid_match.group(0)
        return f"改写结果仍包含非 ASCII 字符：{invalid_char!r}"

    async def filter_reviewed_images(
        self: "DrawService",
        prompt: str,
        image_bytes_list: list[bytes],
        *,
        task_id: str = "",
    ) -> tuple[list[bytes], list[str]]:
        """审核生成图片，并返回通过审核的图片列表。"""

        if not self.moderation_service.is_image_review_enabled():
            return image_bytes_list, []

        approved_images: list[bytes] = []
        rejected_reasons: list[str] = []
        for index, image_bytes in enumerate(image_bytes_list, start=1):
            try:
                review_result = await self.moderation_service.review_image(
                    prompt, image_bytes, task_id=task_id, image_index=index,
                )
            except Exception as exc:
                self.ctx.logger.warning(
                    "图片审核终止: task_id=%s image_index=%s error_type=%s", task_id, index, type(exc).__name__,
                )
                raise
            if review_result.passed:
                self.ctx.logger.debug("图片审核通过: task_id=%s image_index=%s", task_id, index)
                approved_images.append(image_bytes)
                continue

            rejected_reason = review_result.reason or "审核模型判定为不通过"
            self.ctx.logger.warning("图片审核未通过: task_id=%s image_index=%s", task_id, index)
            rejected_reasons.append(f"第 {index} 张：{rejected_reason}")

        return approved_images, rejected_reasons
