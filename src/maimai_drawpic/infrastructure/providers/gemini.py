from google import genai
from google.genai import types
from google.genai.errors import APIError
from typing import Any, Dict, List
from urllib.parse import urlsplit

from ..media.collection import bounded_results, current_budget
from ..http import HttpProxySettings, has_generation_receipt, sanitize_provider_text
from ...domain.errors import ProviderOutcomeUnknown, ProviderRequestError, ProviderResultError
from ...domain.models.gemini_profiles import (
    DEFAULT_GOOGLE_BASE_URL,
    GOOGLE_API_HOST,
    google_image_capability_error,
    validate_google_image_options,
)
from ...domain.task_errors import TaskRequestError
from ..media.images import detect_mime_type
from .requests import validate_submission


def _check_sdk_request(request: Any) -> None:
    """SDK 构造完整请求体后、交给 HTTPX 发送前确认来源和请求体积。"""

    validate_submission()
    if request.url.host == GOOGLE_API_HOST and len(request.content) > 100 * 1024 * 1024:
        raise TaskRequestError("INVALID_REFERENCE_OPTIONS", "Google 内嵌图片请求超过 100 MB，请减少参考图或压缩图片")


class GoogleImage:
    """通过 Gemini generateContent 生成和编辑图片。"""

    def __init__(
        self,
        api_key: str,
        base_url: str = "",
        logger: Any | None = None,
        request_timeout_seconds: int = 150,
        aspect_ratio: str = "",
        image_size: str = "",
        negative_prompt: str = "",
        seed: int = -1,
        extra_parameters: Dict[str, Any] | None = None,
        proxy_settings: HttpProxySettings | None = None,
    ) -> None:
        self.base_url = base_url.strip().rstrip("/") or DEFAULT_GOOGLE_BASE_URL
        parsed = urlsplit(self.base_url)
        if (
            parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment
        ):
            raise ValueError("Google 基础地址须为 HTTP(S)，不能包含账号、查询参数或片段")
        self.api_key = api_key
        self.logger = logger
        proxy = proxy_settings or HttpProxySettings.disabled()
        http_options: Dict[str, Any] = {
            "timeout": request_timeout_seconds * 1000,
            "base_url": self.base_url,
            # 新旧 SDK 的默认 API 版本不同，未指定时与模型发现统一。
            "api_version": "v1beta",
            # 重定向可能改写请求方法，或将源图与 x-goog-api-key 转发给其他主机。
            "client_args": {
                **proxy.google_client_args(), "follow_redirects": False,
                "event_hooks": {"request": [_check_sdk_request]},
            },
            # 生成重试由任务层判定。SDK 不能在连接中断后悄悄再发一次。
            "retry_options": {"attempts": 1},
        }
        # 模型发现接受带版本号的根路径；SDK 会另外拼接 api_version。
        root, _, version = self.base_url.rpartition("/")
        if version in {"v1", "v1beta"} and parsed.path.endswith("/" + version):
            http_options.update(base_url=root, api_version=version)
        self._client_kwargs: Dict[str, Any] = {
            "api_key": api_key,
            "vertexai": False,
            "http_options": http_options,
        }
        self.aspect_ratio = aspect_ratio.strip()
        self.image_size = image_size.strip()
        self.negative_prompt = negative_prompt.strip()
        self.seed = int(seed)
        self.extra_parameters = dict(extra_parameters or {})

    capability_error = staticmethod(google_image_capability_error)

    @staticmethod
    def _uses_generate_content_api(model: str) -> bool:
        """Gemini 图片模型使用 generateContent，Imagen 不属于此协议。"""

        return not model.strip().lower().removeprefix("models/").startswith("imagen-")

    @staticmethod
    def supports_negative_prompt(model: str) -> bool:
        """Gemini 没有独立反向提示词字段，调用层应合并到普通提示词。"""

        del model
        return False

    @staticmethod
    def max_reference_images(model: str) -> int:
        """按官方模型系列限制参考图片数量。"""

        return 3 if model.strip().lower().removeprefix("models/").startswith("gemini-2.5-") else 14

    def _build_generate_content_config(self) -> types.GenerateContentConfig:
        """分开构造生成配置与图片配置，不静默丢弃不支持的扩展参数。"""

        kwargs = dict(self.extra_parameters)
        if "http_options" in kwargs or "should_return_http_response" in kwargs:
            raise ValueError("Google 额外参数不支持修改 HTTP 连接、重试或响应处理")
        if kwargs.get("candidate_count", 1) != 1:
            raise ValueError("Gemini 图片模型每次只允许一个候选结果，请移除 candidate_count")
        image_kwargs = kwargs.pop("image_config", {})
        if not isinstance(image_kwargs, dict):
            raise ValueError("Google extra_parameters.image_config 必须是 JSON 对象")
        image_kwargs = dict(image_kwargs)
        for key, value in (("aspect_ratio", self.aspect_ratio), ("image_size", self.image_size)):
            if value:
                image_kwargs.setdefault(key, value)
            if key in kwargs:
                image_kwargs[key] = kwargs.pop(key)
        unsupported_image_keys = set(image_kwargs) - {"aspect_ratio", "image_size"}
        if unsupported_image_keys:
            raise ValueError(f"Gemini API 不支持这些图片配置：{', '.join(sorted(unsupported_image_keys))}")
        unknown_keys = set(kwargs) - set(types.GenerateContentConfig.model_fields)
        if unknown_keys:
            raise ValueError(f"Google 生成配置不支持这些参数：{', '.join(sorted(unknown_keys))}")
        if image_kwargs:
            if isinstance(image_kwargs.get("image_size"), str):
                image_kwargs["image_size"] = image_kwargs["image_size"].strip().upper()
            kwargs["image_config"] = types.ImageConfig(**image_kwargs)
        if self.seed >= 0:
            kwargs.setdefault("seed", self.seed)
        kwargs["response_modalities"] = ["TEXT", "IMAGE"]
        return types.GenerateContentConfig(**kwargs)

    @staticmethod
    def _validate_image_config(model: str, config: types.GenerateContentConfig) -> None:
        """生成前检查已知模型限制，避免产生插件无法接收的超大图片。"""

        if config.image_config is None:
            return
        validate_google_image_options(model, config.image_config.image_size, config.image_config.aspect_ratio)

    @staticmethod
    @bounded_results
    def _extract_images_from_generate_content_response(response: types.GenerateContentResponse) -> List[bytes]:
        """只提取最终图片，不发送模型内部的思考图片。"""

        images: List[bytes] = []
        for candidate in response.candidates or []:
            if candidate.content is None or candidate.content.role in ("user", "system", "tool"):
                continue
            for part in candidate.content.parts or []:
                if part.thought or part.inline_data is None:
                    continue
                blob = part.inline_data
                if blob.data and blob.mime_type and blob.mime_type.startswith("image/"):
                    images.append(current_budget().accept(blob.data))
        feedback = response.prompt_feedback
        reason = str(feedback.block_reason) if feedback and feedback.block_reason else ""
        if reason.endswith("_UNSPECIFIED"):
            reason = ""
        finish_reasons = [
            str(candidate.finish_reason).rsplit(".", 1)[-1] for candidate in response.candidates or []
            if candidate.finish_reason
        ]
        detail = f"Google 图片请求未完成，finish_reason={','.join(finish_reasons) or 'unknown'}"
        if reason:
            detail += f"，block_reason={reason}"
        # 有的网关同时返回部分 inline_data 和拒绝终态，不能将半成品当作审核通过的结果。
        if any(marker in detail.casefold() for marker in ("safety", "prohibited", "blocklist", "recitation", "spii")):
            raise ProviderRequestError(200, "content_policy_violation", detail)
        if not images or reason or any(value != "STOP" for value in finish_reasons):
            raise ProviderResultError(detail)
        return images

    def _generate(self, prompt: str, model: str, images: List[bytes], n: int) -> List[bytes]:
        """由调用层线程池执行同步 SDK 请求，每次请求负责关闭自己的客户端。"""

        reason = self.capability_error(model, self.base_url)
        if reason:
            raise ValueError(reason)
        if n != 1:
            raise ValueError("Gemini 图片接口不支持 number_of_images，请分别提交绘图任务")
        limit = self.max_reference_images(model)
        if len(images) > limit:
            raise ValueError(f"当前 Google 模型最多支持 {limit} 张参考图片")
        contents: List[Any] = []
        for data in images:
            mime = detect_mime_type(data)
            if urlsplit(self.base_url).hostname == GOOGLE_API_HOST and mime not in {
                "image/png", "image/jpeg", "image/webp", "image/heic", "image/heif",
            }:
                raise ValueError("Google Gemini 不支持此参考图格式，请使用 PNG、JPEG 或 WebP")
            contents.append(types.Part.from_bytes(data=data, mime_type=mime))
        full_prompt = prompt
        if self.negative_prompt:
            full_prompt += f"\nNegative prompt: {self.negative_prompt}"
        contents.append(full_prompt)
        # 每个后台任务使用独立 SDK 客户端，避免取消或配置重载影响其他任务。
        config = self._build_generate_content_config()
        self._validate_image_config(model, config)
        try:
            with genai.Client(**self._client_kwargs) as client:
                validate_submission()
                response = client.models.generate_content(model=model, contents=contents, config=config)
        except TaskRequestError:
            raise
        except APIError as exc:
            failure = ProviderRequestError(
                exc.code or 500,
                str(exc.status or ""),
                f"Google 图片请求失败：{sanitize_provider_text(exc, self.api_key)}",
            )
            if not failure.rejected and (
                exc.code == 202 or has_generation_receipt(exc.details)
                or isinstance(exc.details, dict) and exc.details.get("candidates")
            ):
                failure.retryable = failure.allow_fallback = False
                failure.outcome_unknown = True
            raise failure from None
        except Exception as exc:
            raise ProviderOutcomeUnknown(
                f"Google 图片请求异常，远端结果未确认，未重新生成：{sanitize_provider_text(exc, self.api_key)}"
            ) from None
        return self._extract_images_from_generate_content_response(response)

    def generate_images(self, prompt: str, model: str, n: int = 1) -> List[bytes]:
        """调用 Gemini 文生图接口。"""

        return self._generate(prompt, model, [], n)

    def edit_images(self, prompt: str, model: str, image_bytes_list: List[bytes], n: int = 1) -> List[bytes]:
        """调用 Gemini 图生图接口，保留所有有效参考图。"""

        if not image_bytes_list:
            raise ValueError("没有可用于图生图的源图片")
        return self._generate(prompt, model, image_bytes_list, n)
