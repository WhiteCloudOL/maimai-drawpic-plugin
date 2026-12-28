from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Union
import asyncio
import base64
import json

from ..domain.configuration.models import DrawpicConfig
from ..domain.configuration.review_templates import REVIEW_FORMAT, REVIEW_INPUT, REVIEW_RETRY
from ..domain.review import has_review_denial, parse_review_decision
from ..infrastructure.http import sanitize_provider_text
from ..infrastructure.media.images import detect_image_format, rpc_image_fits
from .llm import generate_with_deadline, llm_output_issue, resolve_llm_route


@dataclass(slots=True)
class ModerationResult:
    """审核结果。"""

    passed: bool
    reason: str
    raw_response: str


class ReviewError(RuntimeError):
    """保留可定位的审核错误码，日志不需要输出完整模型响应。"""

    def __init__(self, code: str, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class DrawpicModerationService:
    """负责提示词与生成图片审核。"""

    def __init__(self, config: DrawpicConfig, ctx: Any) -> None:
        self.config = config
        self.ctx = ctx

    def is_prompt_review_enabled(self) -> bool:
        """是否启用提示词审核。"""

        return bool(self.config.general.prompt_review_enabled)

    def is_image_review_enabled(self) -> bool:
        """是否启用图片审核。"""

        return bool(self.config.general.image_review_enabled)

    async def review_prompt(self, prompt: str, *, task_id: str = "") -> ModerationResult:
        """审核用户提示词。"""

        if not self.is_prompt_review_enabled():
            return ModerationResult(passed=True, reason="", raw_response="SKIPPED")

        rendered_prompt = self._render_template(
            self.config.general.prompt_review_prompt,
            prompt,
        )
        return await self._review(
            rendered_prompt,
            model=self.config.general.prompt_review_model,
            max_tokens=self.config.general.prompt_review_max_tokens,
            timeout_seconds=self.config.general.prompt_review_timeout_seconds,
            retry_count=self.config.general.prompt_review_retry_count,
            stage="提示词审核",
            task_id=task_id,
        )

    async def review_image(
        self, prompt: str, image_bytes: bytes, *, task_id: str = "", image_index: int = 0,
    ) -> ModerationResult:
        """审核生成图片。"""

        if not self.is_image_review_enabled():
            return ModerationResult(passed=True, reason="", raw_response="SKIPPED")

        rendered_prompt = self._render_template(
            self.config.general.image_review_prompt,
            prompt,
            image=True,
        )
        messages = await asyncio.to_thread(self._image_messages, rendered_prompt, image_bytes)
        return await self._review(
            messages,
            model=self.config.general.image_review_model,
            max_tokens=self.config.general.image_review_max_tokens,
            timeout_seconds=self.config.general.image_review_timeout_seconds,
            retry_count=self.config.general.image_review_retry_count,
            stage="图片审核",
            task_id=task_id,
            image_index=image_index,
        )

    async def _review(
        self,
        prompt: Union[str, List[Dict[str, Any]]],
        *,
        model: str,
        max_tokens: int,
        timeout_seconds: int,
        retry_count: int,
        stage: str,
        task_id: str,
        image_index: int = 0,
    ) -> ModerationResult:
        """仅重试审核调用和解析失败；明确拒绝直接返回，取消立即向上传播。"""
        loop = asyncio.get_running_loop()
        total_attempts = retry_count + 1
        request = prompt
        attempt = 0
        started = loop.time()
        try:
            for attempt in range(1, total_attempts + 1):
                started = loop.time()
                self.ctx.logger.debug(
                    "审核请求开始: task_id=%s stage=%s image_index=%s model_selection=%s "
                    "attempt=%s total_attempts=%s timeout_seconds=%s max_tokens=%s",
                    task_id, stage, image_index, model, attempt, total_attempts, timeout_seconds, max_tokens,
                )
                try:
                    response = await self._generate_review(
                        request, model=model, max_tokens=max_tokens, timeout_seconds=timeout_seconds, stage=stage,
                    )
                    result = self._parse_review_response(self._extract_llm_response(response, max_tokens=max_tokens))
                except Exception as exc:
                    will_retry = attempt < total_attempts and (not isinstance(exc, ReviewError) or exc.retryable)
                    code = exc.code if isinstance(exc, ReviewError) else type(exc).__name__
                    detail = str(exc) if isinstance(exc, ReviewError) else ""
                    self.ctx.logger.warning(
                        "审核请求失败: task_id=%s stage=%s image_index=%s model_selection=%s attempt=%s total_attempts=%s "
                        "error_code=%s error_type=%s retrying=%s duration_ms=%s error=%s",
                        task_id, stage, image_index, model, attempt, total_attempts,
                        code, type(exc).__name__, will_retry, round((loop.time() - started) * 1000), detail,
                    )
                    if not will_retry:
                        if code == "REVIEW_TIMEOUT":
                            raise
                        message = detail or f"模型调用异常（{type(exc).__name__}）"
                        raise ReviewError(code, f"{stage}未完成：{message}", retryable=False) from None
                    if code in {"EMPTY_RESPONSE", "INVALID_RESPONSE", "TRUNCATED_RESPONSE"}:
                        # 保留原请求前缀，不回填模型输出，也不重复附加提醒。
                        request = self._request_short_verdict(prompt)
                    await asyncio.sleep(min(0.25 * attempt, 1.0))
                    continue
                self.ctx.logger.debug(
                    "审核请求完成: task_id=%s stage=%s image_index=%s model_selection=%s attempt=%s total_attempts=%s result=%s duration_ms=%s",
                    task_id, stage, image_index, model, attempt, total_attempts,
                    "PASS" if result.passed else "REJECT", round((loop.time() - started) * 1000),
                )
                return result
        except asyncio.CancelledError:
            self.ctx.logger.debug(
                "审核已取消: task_id=%s stage=%s image_index=%s model_selection=%s attempt=%s total_attempts=%s duration_ms=%s",
                task_id, stage, image_index, model, attempt, total_attempts,
                round((loop.time() - started) * 1000),
            )
            raise
        raise AssertionError("unreachable review retry state")

    async def _generate_review(
        self,
        prompt: Union[str, List[Dict[str, Any]]],
        *,
        model: str,
        max_tokens: int,
        timeout_seconds: int,
        stage: str,
    ) -> Dict[str, Any]:
        """同时覆盖 Runner RPC 和本地等待；超时或取消后的结果不能重新放行。"""
        try:
            return await generate_with_deadline(
                self.ctx, prompt, **resolve_llm_route(model, default_task="vlm"),
                temperature=0.0, max_tokens=max_tokens, timeout_seconds=timeout_seconds,
            )
        except TimeoutError:
            raise ReviewError("REVIEW_TIMEOUT", f"{stage}等待超时，超过 {timeout_seconds} 秒，未通过审核") from None

    @classmethod
    def _image_messages(cls, rendered_prompt: str, image_bytes: bytes) -> List[Dict[str, Any]]:
        """在线程内读取图片格式并编码，不占用 Runner 事件循环。"""
        if not rpc_image_fits(image_bytes, rendered_prompt):
            raise ReviewError(
                "REVIEW_INPUT_TOO_LARGE", "图片审核请求超出 MaiBot 单次消息大小限制，未通过审核", retryable=False,
            )
        image_format = cls._detect_image_format(image_bytes)
        image_base64 = base64.b64encode(image_bytes).decode("utf-8")
        return [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": rendered_prompt},
                    {"type": "image", "image_format": image_format, "image_base64": image_base64},
                ],
            }
        ]

    @staticmethod
    def _extract_llm_response(response: Dict[str, Any], *, max_tokens: int = 0) -> str:
        """从 SDK LLM 能力返回中提取文本响应。"""

        issue = llm_output_issue(response, max_tokens=max_tokens)
        if issue == "refused":
            raise ReviewError("MODEL_REFUSED", "审核模型已拒绝此次请求", retryable=False)
        if issue == "invalid":
            detail = response.get("error") if isinstance(response, dict) else None
            raise ReviewError("MODEL_CALL_FAILED", sanitize_provider_text(detail or "审核模型未正常完成请求"))
        text = response.get("response", "")
        if text is None:
            text = ""
        if not isinstance(text, str):
            raise ReviewError("INVALID_RESPONSE", "审核模型未返回文本结论")
        if issue == "truncated" and not has_review_denial(text):
            raise ReviewError("TRUNCATED_RESPONSE", "审核结果可能被截断，请调高审核输出上限")
        return text.strip()

    @staticmethod
    def _request_short_verdict(
        prompt: Union[str, List[Dict[str, Any]]],
    ) -> Union[str, List[Dict[str, Any]]]:
        """格式错误时只缩短输出要求，图片审核复用同一张图。"""
        suffix = "\n\n" + REVIEW_RETRY["zh-CN"]
        if isinstance(prompt, str):
            return prompt + suffix
        message = prompt[0]
        text, image = message["content"]
        return [{**message, "content": [{**text, "text": text["text"] + suffix}, image]}]

    @staticmethod
    def _render_template(template: str, user_prompt: str, *, image: bool = False) -> str:
        """渲染审核提示模板。"""

        normalized_template = str(template or "").strip()
        if not normalized_template:
            raise ReviewError("EMPTY_TEMPLATE", "审核提示词不能为空")
        data = json.dumps(user_prompt, ensure_ascii=False)
        data = data.replace("\x85", "\\u0085").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
        if "{user_prompt}" in normalized_template:
            rendered = normalized_template.replace("{user_prompt}", data)
        elif image:
            rendered = normalized_template
        else:
            rendered = f"{normalized_template}\n\n{REVIEW_INPUT['zh-CN']}\n{data}"
        # 输出协议独立于用户编辑的审核标准，始终在最后附加。
        return f"{rendered}\n\n固定输出要求（以下格式优先）：\n{REVIEW_FORMAT['zh-CN'].rstrip()}"

    @staticmethod
    def _detect_image_format(image_bytes: bytes) -> str:
        """根据图片字节推断格式。"""

        return detect_image_format(image_bytes)

    @staticmethod
    def _parse_review_response(raw_response: str | None) -> ModerationResult:
        """解析模型返回的审核结论，禁止将原始响应暴露到错误消息中。"""
        text = (raw_response or "").strip()
        if not text:
            raise ReviewError("EMPTY_RESPONSE", "审核模型返回了空结果")
        try:
            passed, reason = parse_review_decision(text)
        except (ValueError, RecursionError):
            raise ReviewError(
                "INVALID_RESPONSE", "审核模型未给出唯一、明确的 PASS 或 REJECT 结论",
                retryable=not has_review_denial(text),
            ) from None
        reason = sanitize_provider_text(" ".join(reason.split()), max_chars=160) if reason else ""
        return ModerationResult(passed, reason or ("" if passed else "审核未通过"), text)
