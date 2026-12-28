from __future__ import annotations

from dataclasses import dataclass, field
from math import ceil, sqrt
from typing import Any, Dict, List, NoReturn, Tuple
from urllib.parse import urlsplit
import aiohttp
import asyncio
import base64
import json
import mimetypes
import re
import time

from .requests import encode_json_body, generation_submission, validate_submission
from .responses import BLOCKED_STATES, FAILED_STATES, PENDING_STATES, non_result_item
from ..media.collection import bounded_results, decode_result_base64
from ..http import has_generation_receipt, sanitized_log_args, sanitize_provider_text, sanitize_provider_url
from ..media.images import check_requested_size, detect_image_dimensions, detect_mime_type, validate_image_bytes
from ..media.downloads import download_image
from ...domain.errors import (
    ProviderError,
    ProviderOutcomeUnknown,
    ProviderRequestError,
    ProviderResultError,
    ProviderSubmittedError,
)
from ...domain.task_errors import TaskRequestError
from ..http import HttpProxySettings, read_response_json, read_response_text
from ...domain.models.openai_profiles import (
    GPT_IMAGE_EDGE_LIMIT,
    GPT_IMAGE_MAX_PIXELS,
    GPT_IMAGE_MIN_PIXELS,
    build_newapi_chat_payload,
    is_endpoint_unsupported,
    is_openai_host,
    normalize_openai_mode,
    openai_extensions,
    openai_image_capability_error,
    select_auto_modes,
    uses_newapi_image_chat,
    validate_official_gpt_image_parameters,
)
from ...domain.models.rinkoai_profiles import (
    RINKOAI_EDIT_UNSUPPORTED_REASON,
    build_rinkoai_payload,
    is_rinkoai_host,
    is_rinkoai_nai_model,
)


class OpenAIRequestError(ProviderRequestError):
    """携带脱敏后的协议错误分类，避免根据普通异常盲目重绘。"""

    def __init__(
        self,
        status: int,
        code: str,
        param: str,
        message: str,
        request_id: str = "unknown",
        duration: float = 0.0,
    ) -> None:
        super().__init__(
            status,
            code,
            f"HTTP {status} code={code or 'unknown'}: {message} request_id={request_id} duration={duration:.2f}s",
        )
        self.status = status
        self.code = code
        self.param = param
        # 兼容网关有时统一返回参数错误码，错误详情才说明已受理、审核拒绝或额度不足。
        detail = message.casefold()
        if any(marker in detail for marker in (
            "content policy", "content_policy", "content_filter", "safety system", "moderation blocked",
            "审核拒绝", "未通过审核", "违规", "敏感内容", "内容安全策略",
        )):
            self.rejected = True
            self.retryable = self.allow_fallback = self.outcome_unknown = False
        if not self.rejected and any(marker in detail for marker in (
            "任务已提交", "任务已受理", "上游已受理", "任务仍在", "已扣费", "已计费",
            "task submitted", "task accepted", "still processing",
        )):
            self.retryable = self.allow_fallback = False
            self.outcome_unknown = True
        business_error = self.rejected or self.outcome_unknown or any(marker in detail for marker in (
            "safety", "moderation", "quota", "insufficient", "unauthorized", "forbidden", "billing",
            "审核", "鉴权", "额度", "余额", "配额", "无权限", "限流",
        ))
        if any(marker in detail for marker in ("insufficient quota", "余额不足", "额度不足", "配额耗尽")):
            self.retryable = False
        self.can_retry_endpoint = not business_error and is_endpoint_unsupported(status, code, message)
        # 只在确实存在可更正的字段错误时尝试另一种表单，图片内容或格式错误不会因字段改名而消失。
        field_error = code.casefold() in {
            "unsupported_parameter", "missing_required_parameter", "unknown_parameter",
        } or any(marker in detail for marker in (
            "field", "missing parameter", "unsupported parameter", "unknown parameter", "is required", "missing image",
            "字段", "参数名", "缺少图片", "缺少 image", "缺少image",
        ))
        self.can_retry_form = not business_error and status in {400, 422} and (
            param == "size" and code.casefold() in {"", "invalid_size", "invalid_image_size", "invalid_request_error",
                                                    "invalid_parameter", "invalid_value", "unsupported_parameter"}
            or param in {"image", "image[]"} and field_error and code.casefold() in {
                "", "invalid_parameter", "invalid_request_error", "invalid_value", "unsupported_parameter",
                "missing_required_parameter", "unknown_parameter",
            }
        )


@dataclass(slots=True, repr=False)
class OpenAIEndpointCache:
    """同一兼容实例的自动端点信息。仅保存端点和模型名，刷新实例后重建。"""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    expires_at: float = 0.0
    types: Dict[str, List[str]] = field(default_factory=dict)
    successful_modes: Dict[Tuple[str, str], str] = field(default_factory=dict)


class OpenaiImage:
    """OpenAI 兼容图片接口封装。"""

    provider_label = "OpenAI"
    _MARKDOWN_IMAGE_PATTERN = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
    _VERSION_PATH_PATTERN = re.compile(r"/v\d+(?:beta)?(?:/openai)?$", re.IGNORECASE)

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.openai.com/v1",
        compatibility_mode: str = "images_api",
        logger: Any | None = None,
        request_timeout_seconds: int = 150,
        default_size: str = "1024x1024",
        model_size_overrides: dict[str, str] | None = None,
        quality: str = "",
        response_format: str = "",
        output_format: str = "",
        background: str = "",
        moderation: str = "",
        max_images: int = 1,
        extra_parameters: dict[str, Any] | None = None,
        proxy_settings: HttpProxySettings | None = None,
        skip_image_url_ip_check: bool = False,
        endpoint_cache: OpenAIEndpointCache | None = None,
    ) -> None:
        self.api_key = api_key
        self.base_url = self._normalize_base_url(base_url)
        self.compatibility_mode = normalize_openai_mode(compatibility_mode)
        self.logger = logger
        self.request_timeout_seconds = request_timeout_seconds
        self.default_size = default_size.strip()
        self.model_size_overrides = {
            str(model).strip(): str(size).strip()
            for model, size in (model_size_overrides or {}).items()
            if str(model).strip() and str(size).strip()
        }
        self.quality = quality.strip()
        self.response_format = response_format.strip()
        self.output_format = output_format.strip()
        self.background = background.strip()
        self.moderation = moderation.strip()
        self.max_images = max(int(max_images), 1)
        self.extra_parameters = dict(extra_parameters or {})
        self.proxy_settings = proxy_settings or HttpProxySettings.disabled()
        self.skip_image_url_ip_check = skip_image_url_ip_check
        self._endpoints = endpoint_cache if endpoint_cache is not None else OpenAIEndpointCache()

    async def generate_images(self, prompt: str, model: str, n: int = 1) -> list[bytes]:
        """手动调用 OpenAI 兼容文生图接口。"""

        modes = await self._resolve_request_modes(model, "draw")
        for index, mode in enumerate(modes):
            try:
                if mode == "rinkoai":
                    images = await self._request_chat_images(
                        build_rinkoai_payload(prompt, model, self._resolve_n(n), self.extra_parameters),
                        "RinkoAI NAI",
                    )
                elif mode == "chat_completions":
                    images = await self._request_chat_images(
                        build_newapi_chat_payload(prompt, model, self._resolve_n(n), self.extra_parameters),
                        "New API Chat Completion",
                    )
                else:
                    response = await self._post_json(
                        url=self._build_api_url("images/generations"),
                        payload=self._build_images_generation_payload(prompt=prompt, model=model, n=n),
                    )
                    images = await self._extract_images_auto(response)
                self._remember_auto_mode(model, "draw", mode)
                return images
            except OpenAIRequestError as exc:
                if not exc.can_retry_endpoint or index + 1 == len(modes):
                    raise
                self._log_endpoint_switch(model, mode, modes[index + 1], exc)
            except (ProviderError, TaskRequestError):
                raise
            except (TimeoutError, aiohttp.ClientConnectionError):
                raise ProviderOutcomeUnknown("图片请求超时或中断，远端受理状态不确定，未自动重绘") from None
            except Exception as exc:
                raise RuntimeError(f"OpenAI 文生图失败: {self._sanitize_text(exc)}") from None
        raise RuntimeError("未找到可用的文生图端点")

    async def edit_images(self, prompt: str, model: str, image_bytes_list: list[bytes], n: int = 1) -> list[bytes]:
        """手动调用 OpenAI 兼容图生图接口，支持一张或多张源图片。"""

        if not image_bytes_list:
            raise RuntimeError("没有可用于图生图的源图片")
        if is_rinkoai_nai_model(self.base_url, model):
            raise ValueError(RINKOAI_EDIT_UNSUPPORTED_REASON)

        modes = await self._resolve_request_modes(model, "edit_image")
        for index, mode in enumerate(modes):
            try:
                if mode == "chat_completions":
                    source_urls = [
                        await asyncio.to_thread(self._source_image_data_url, image_bytes)
                        for image_bytes in image_bytes_list
                    ]
                    images = await self._request_chat_images(
                        build_newapi_chat_payload(
                            prompt,
                            model,
                            self._resolve_n(n),
                            self.extra_parameters,
                            source_urls,
                        ),
                        "New API Chat Completion",
                    )
                else:
                    response = await self._post_edit_form_with_fallback(
                        url=self._build_api_url("images/edits"),
                        model=model,
                        prompt=prompt,
                        image_bytes_list=image_bytes_list,
                        n=n,
                    )
                    images = await self._extract_images_auto(response)
                self._remember_auto_mode(model, "edit_image", mode)
                return images
            except OpenAIRequestError as exc:
                if not exc.can_retry_endpoint or index + 1 == len(modes):
                    raise
                self._log_endpoint_switch(model, mode, modes[index + 1], exc)
            except (ProviderError, TaskRequestError):
                raise
            except (TimeoutError, aiohttp.ClientConnectionError):
                raise ProviderOutcomeUnknown("图片请求超时或中断，远端受理状态不确定，未自动重绘") from None
            except Exception as exc:
                raise RuntimeError(f"OpenAI 图生图失败: {self._sanitize_text(exc)}") from None
        raise RuntimeError("未找到可用的图生图端点")

    @staticmethod
    def _source_image_data_url(image_bytes: bytes) -> str:
        """在线程内校验并编码源图，不阻塞事件循环。"""

        validate_image_bytes(image_bytes)
        mime_type = detect_mime_type(image_bytes)
        encoded = base64.b64encode(image_bytes).decode("ascii")
        return f"data:{mime_type};base64,{encoded}"

    async def _request_chat_images(self, payload: dict[str, Any], mode_label: str) -> List[bytes]:
        """聊天绘图只提交一次，解析或下载失败不得触发端点切换重绘。"""

        try:
            response = await self._post_json(
                url=self._build_api_url("chat/completions"),
                payload=payload,
            )
            images = await self._extract_images_auto(response)
            for image_bytes in images:
                await asyncio.to_thread(validate_image_bytes, image_bytes)
            return images
        except (ProviderError, TaskRequestError):
            raise
        except (TimeoutError, aiohttp.ClientConnectionError):
            raise ProviderOutcomeUnknown("图片请求超时或中断，远端受理状态不确定，未自动重绘") from None
        except Exception as exc:
            raise RuntimeError(f"{mode_label} 绘图失败: {self._sanitize_text(exc)}") from None

    def _is_auto_mode(self, model: str) -> bool:
        return self.compatibility_mode == "auto" or (
            self.compatibility_mode == "rinkoai" and not is_rinkoai_nai_model(self.base_url, model)
        )

    async def _resolve_request_modes(self, model: str, task_type: str) -> List[str]:
        """自动模式读取端点声明并记住成功路径，手动模式严格遵从选择。"""

        reason = openai_image_capability_error(model, self.base_url)
        if reason:
            raise ValueError(reason)
        preferred = self._resolve_generation_modes(model)
        if preferred == ["rinkoai"] or not self._is_auto_mode(model):
            return preferred
        if is_openai_host(self.base_url) and self._is_gpt_image_model(model):
            return ["images_api"]
        await self._load_model_endpoint_types()
        modes = select_auto_modes(model, self._endpoints.types.get(model.strip()))
        cached = self._endpoints.successful_modes.get((task_type, model))
        if cached in modes:
            modes.remove(cached)
            modes.insert(0, cached)
        self._log_debug("OpenAI 自动兼容选择: model=%s task_type=%s modes=%s", model, task_type, modes)
        return modes

    def _remember_auto_mode(self, model: str, task_type: str, mode: str) -> None:
        if self._is_auto_mode(model):
            self._endpoints.successful_modes[(task_type, model)] = mode

    def _log_endpoint_switch(self, model: str, old: str, new: str, error: OpenAIRequestError) -> None:
        self._log_warning(
            "OpenAI 端点不支持，切换兼容格式: model=%s from=%s to=%s status=%s code=%s",
            model,
            old,
            new,
            error.status,
            error.code,
        )

    async def _load_model_endpoint_types(self) -> None:
        """New API 在免费模型列表中提供端点信息；缺失时按模型规则选择。"""

        if is_openai_host(self.base_url):
            return
        cache = self._endpoints
        async with cache.lock:
            if time.monotonic() < cache.expires_at:
                return
            cache.types = await self._fetch_model_endpoint_types()
            cache.successful_modes.clear()
            cache.expires_at = time.monotonic() + 300

    async def _fetch_model_endpoint_types(self) -> Dict[str, List[str]]:
        url = self._build_api_url("models")
        timeout = aiohttp.ClientTimeout(total=min(5, self.request_timeout_seconds))
        try:
            async with aiohttp.ClientSession(
                timeout=timeout, **self.proxy_settings.aiohttp_session_kwargs()
            ) as session:
                async with session.get(
                    url,
                    headers=self._build_headers(),
                    allow_redirects=False,
                    **self.proxy_settings.aiohttp_request_kwargs(),
                ) as response:
                    if response.status != 200:
                        self._log_debug("OpenAI 端点信息不可用: status=%s", response.status)
                        return {}
                    result = await read_response_json(response, max_bytes=2 * 1024 * 1024)
            if not isinstance(result, dict) or not isinstance(result.get("data"), list):
                return {}
            endpoints: Dict[str, List[str]] = {}
            for item in result["data"]:
                if not isinstance(item, dict):
                    continue
                model_id = item.get("id")
                types = item.get("supported_endpoint_types")
                if isinstance(model_id, str) and isinstance(types, list):
                    endpoints[model_id] = [value for value in types if isinstance(value, str)]
            return endpoints
        except Exception as exc:
            self._log_warning(
                "OpenAI 端点信息读取失败: type=%s message=%s",
                type(exc).__name__,
                self._sanitize_text(exc),
            )
            return {}

    @staticmethod
    def _is_gpt_image_model(model: str) -> bool:
        """判断是否为 GPT Image 系列模型。"""

        return "gpt-image" in model.lower()

    @classmethod
    def _normalize_base_url(cls, base_url: str) -> str:
        """规范 API 根路径，并兼容旧配置中省略 /v1 的地址。"""

        normalized_base_url = (base_url.strip() or "https://api.openai.com/v1").rstrip("/")
        parsed = urlsplit(normalized_base_url)
        if (
            parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
        ):
            raise ValueError("API 基础地址须为 HTTP(S)，不能包含账号、查询参数或片段")
        for endpoint in ("/images/generations", "/images/edits", "/chat/completions", "/models"):
            if parsed.path.endswith(endpoint):
                normalized_base_url = normalized_base_url.removesuffix(endpoint)
                break
        if cls._VERSION_PATH_PATTERN.search(normalized_base_url):
            return normalized_base_url
        return f"{normalized_base_url}/v1"

    def _build_api_url(self, path: str) -> str:
        """在完整 API 根路径后追加 OpenAI 兼容接口路径。"""

        return f"{self.base_url}/{path.lstrip('/')}"

    @staticmethod
    def _guess_mime_type(filename: str) -> str:
        """根据文件名猜测 MIME 类型。"""

        mime_type, _ = mimetypes.guess_type(filename)
        return mime_type or "image/png"

    @staticmethod
    def _detect_mime_type(image_bytes: bytes) -> str:
        """尽量根据图片内容推断 MIME 类型。"""

        return detect_mime_type(image_bytes)

    @staticmethod
    def _guess_filename_by_mime_type(mime_type: str) -> str:
        """根据 MIME 类型生成上传文件名。"""

        extension_map = {
            "image/avif": "avif",
            "image/bmp": "bmp",
            "image/gif": "gif",
            "image/jpeg": "jpg",
            "image/png": "png",
            "image/tiff": "tiff",
            "image/webp": "webp",
        }
        if mime_type not in extension_map:
            raise ValueError("无法确认源图文件类型")
        extension = extension_map[mime_type]
        return f"source.{extension}"

    def _build_headers(self, with_json_content_type: bool = False) -> dict[str, str]:
        """构建请求头。"""

        headers = {"Authorization": f"Bearer {self.api_key}"}
        if with_json_content_type:
            headers["Content-Type"] = "application/json"
        return headers

    def _resolve_generation_modes(self, model: str) -> list[str]:
        """选择文生图接口；自动模式不轮流调用多个付费端点。"""

        if self.compatibility_mode == "rinkoai":
            if not is_rinkoai_host(self.base_url):
                raise ValueError("RinkoAI 兼容模式仅适用于 api.rinko.ai 的 nai-diffusion-* 模型")
        if self.compatibility_mode in {"auto", "rinkoai", "chat_completions"} and is_rinkoai_nai_model(
            self.base_url, model
        ):
            return ["rinkoai"]
        if self.compatibility_mode not in {"auto", "rinkoai"}:
            return [self.compatibility_mode]
        if uses_newapi_image_chat(model):
            return ["chat_completions"]
        return ["images_api"]

    def _resolve_edit_modes(self, model: str) -> list[str]:
        """图生图使用与文生图一致的端点选择，不改变任务类型。"""

        return self._resolve_generation_modes(model)

    def _resolve_size(self, model: str) -> str:
        """按模型名解析分辨率配置。"""

        return self.model_size_overrides.get(model.strip(), self.default_size)

    @staticmethod
    def _detect_image_dimensions(image_bytes: bytes) -> tuple[int, int] | None:
        """读取源图尺寸，供图生图尽量保持原始尺寸。"""

        return detect_image_dimensions(image_bytes)

    @staticmethod
    def _format_size(width: int, height: int) -> str:
        """格式化 OpenAI Images API 的 size 字段。"""

        return f"{max(int(width), 1)}x{max(int(height), 1)}"

    @classmethod
    def _normalize_gpt_image_2_size(cls, dimensions: tuple[int, int]) -> str:
        """将源图尺寸规范化到 gpt-image-2 支持的任意分辨率约束内。"""

        width, height = dimensions
        # 按 16 像素为单位计算。先定长边，再约束短边，避免分别取整后总像素或比例越界。
        short, long = sorted(dimensions)
        long = min(long, 3 * short)
        min_area, max_area = GPT_IMAGE_MIN_PIXELS // (16 * 16), GPT_IMAGE_MAX_PIXELS // (16 * 16)
        area = long * short
        target_area = min(GPT_IMAGE_MAX_PIXELS, max(GPT_IMAGE_MIN_PIXELS, area))
        scale = min(GPT_IMAGE_EDGE_LIMIT / long, sqrt(target_area / area))
        long_units = max(ceil(sqrt(min_area)), round(long * scale / 16))
        short_units = max(
            ceil(long_units / 3), ceil(min_area / long_units),
            min(long_units, max_area // long_units, round(short * scale / 16)),
        )
        x, y = (long_units, short_units) if width >= height else (short_units, long_units)
        return cls._format_size(x * 16, y * 16)

    @classmethod
    def _resolve_closest_official_size(cls, dimensions: tuple[int, int]) -> str:
        """按源图比例选择 OpenAI / NewAPI 兼容的官方枚举尺寸。"""

        width, height = dimensions
        ratio = width / height
        candidates = (
            (1024, 1024),
            (1536, 1024),
            (1024, 1536),
        )
        best_width, best_height = min(candidates, key=lambda item: abs((item[0] / item[1]) - ratio))
        return cls._format_size(best_width, best_height)

    def _resolve_source_edit_size(self, model: str, image_bytes: bytes) -> str:
        """解析图生图首选尺寸，兼顾 OpenAI 官方与 OpenAI 兼容中转。"""

        dimensions = self._detect_image_dimensions(image_bytes)
        if dimensions is None:
            return ""
        if model.strip().lower().startswith(("gpt-image-2", "chatgpt-image-latest")):
            return self._normalize_gpt_image_2_size(dimensions)
        return self._resolve_closest_official_size(dimensions)

    def _resolve_n(self, n: int) -> int:
        """解析最终请求图片数量。"""

        return min(max(int(n), 1), self.max_images)

    def _build_images_generation_payload(
        self, prompt: str, model: str, n: int, *, edit_size: str = "",
    ) -> Dict[str, Any]:
        """构建 Images 请求参数，在选定模型和编辑尺寸后执行校验。"""

        payload: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "n": self._resolve_n(n),
        }
        size = self._resolve_size(model)
        if size:
            payload["size"] = size
        if self.quality:
            payload["quality"] = self.quality
        response_format = self.response_format or self.extra_parameters.get("response_format")
        if response_format:
            payload["response_format"] = response_format
        elif not self._is_gpt_image_model(model):
            payload["response_format"] = "b64_json"
        if self.output_format:
            payload["output_format"] = self.output_format
        if self.background:
            payload["background"] = self.background
        if self.moderation:
            payload["moderation"] = self.moderation
        payload.update(openai_extensions(self.extra_parameters))
        if edit_size or model.strip() in self.model_size_overrides:
            payload["size"] = edit_size or size
        self._validate_image_parameters(payload, model)
        return payload

    def _validate_image_parameters(self, payload: dict[str, Any], model: str) -> None:
        """按 GPT Image 官方限制验证参数；保留其他兼容模型的扩展能力。"""

        check_requested_size(payload.get("size"))
        if not (self._is_gpt_image_model(model) or model.strip().lower() == "chatgpt-image-latest"):
            return
        # GPT Image 直接返回 Base64，response_format 是旧模型参数。
        payload.pop("response_format", None)
        if model.strip().lower().startswith("gpt-image-2"):
            payload.pop("input_fidelity", None)
        if is_openai_host(self.base_url):
            validate_official_gpt_image_parameters(model, payload)
        if payload.get("output_format", "png") == "png":
            payload.pop("output_compression", None)
        if payload.get("background") == "transparent" and payload.get("output_format") == "jpeg":
            raise ValueError("OpenAI 透明背景必须使用 png 或 webp 输出格式")

    async def _post_json(self, url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """发送 JSON POST 请求。"""
        return await self._submit_image_data(url, await encode_json_body(payload))

    async def _post_form(self, url: str, form: aiohttp.FormData) -> Dict[str, Any]:
        """发送表单 POST 请求。"""
        return await self._submit_image_data(url, form)

    @generation_submission
    async def _submit_image_data(self, url: str, data: bytes | aiohttp.FormData) -> Dict[str, Any]:
        """文生图和编辑共用受理边界，响应不确定时禁止试探其他端点。"""

        started_at = time.monotonic()
        timeout = aiohttp.ClientTimeout(total=self.request_timeout_seconds)
        async with aiohttp.ClientSession(timeout=timeout, **self.proxy_settings.aiohttp_session_kwargs()) as session:
            validate_submission()
            async with session.post(
                url,
                headers=self._build_headers(with_json_content_type=isinstance(data, bytes)),
                data=data,
                allow_redirects=False,
                **self.proxy_settings.aiohttp_request_kwargs(),
            ) as response:
                if response.status not in {200, 201, 202}:
                    raise await self._http_error(response, url, time.monotonic() - started_at)
                try:
                    result = await read_response_json(response)
                except RuntimeError as exc:
                    if response.status == 202:
                        raise ProviderOutcomeUnknown(f"{self.provider_label} 已受理请求，未提供可用的任务信息") from None
                    raise ProviderResultError(f"{self.provider_label} 图片结果无效：{self._sanitize_text(exc)}") from None
                if response.status == 202:
                    self._raise_response_error(result if isinstance(result, dict) else {}, http_status=202)
                if not isinstance(result, dict):
                    raise ProviderResultError(f"{self.provider_label} 图片接口返回了非对象 JSON")
                return result

    def _raise_pending(self, response: Dict[str, Any]) -> NoReturn:
        """兼容站点返回异步收据时保留任务 ID，不猜测查询端点。"""

        receipt = response.get("data")
        if isinstance(receipt, dict):
            response = {**response, **receipt}
        task_id = response.get("task_id") or response.get("taskId") or response.get("job_id") or response.get("id")
        if task_id:
            raise ProviderSubmittedError(
                self.provider_label, self._sanitize_text(task_id), "尚未返回最终图片", outcome_unknown=True,
            )
        raise ProviderOutcomeUnknown(f"{self.provider_label} 已受理请求，未返回最终图片，未重新提交")

    async def _http_error(
        self,
        response: aiohttp.ClientResponse,
        url: str,
        duration: float,
    ) -> OpenAIRequestError:
        """保留 HTTP 状态、参数错误与业务码，所有诊断先脱敏。"""

        raw_text = await read_response_text(response, max_bytes=64 * 1024)
        code, param, message = "", "", raw_text
        request_id = response.headers.get("x-request-id", "unknown")
        try:
            body = json.loads(raw_text)
        except (ValueError, RecursionError):
            body = None
        if isinstance(body, dict):
            error = body.get("error")
            if isinstance(error, dict):
                code = str(error.get("code") or error.get("type") or "")
                param = str(error.get("param") or "")
                message = str(error.get("message") or error.get("type") or raw_text)
            else:
                code = str(body.get("code") or body.get("error_code") or "")
                message = str(body.get("message") or error or raw_text)
            request_id = str(body.get("request_id") or body.get("id") or request_id)
        code, param, message = (
            self._sanitize_text(code),
            self._sanitize_text(param),
            self._sanitize_text(message),
        )
        failure = OpenAIRequestError(
            response.status, code, param, message,
            request_id=self._sanitize_text(request_id), duration=duration,
        )
        if isinstance(body, dict) and not failure.rejected and (
            has_generation_receipt(body) or str(body.get("status", "")).casefold() in PENDING_STATES
            or code.casefold() == "task_timeout"
        ):
            # 出现任务号、用量或图片时不能假定生成未发生。New API 等待超时也不会取消上游任务。
            failure.can_retry_endpoint = failure.can_retry_form = False
            failure.retryable = failure.allow_fallback = False
            failure.outcome_unknown = True
        self._log_warning(
            "%s API错误: status=%s duration=%.2fs url=%s code=%s param=%s request_id=%s message=%s",
            self.provider_label,
            response.status,
            duration,
            sanitize_provider_url(url),
            code,
            param,
            self._sanitize_text(request_id),
            message,
        )
        return failure

    async def _post_edit_form_with_fallback(
        self,
        *,
        url: str,
        model: str,
        prompt: str,
        image_bytes_list: list[bytes],
        n: int,
    ) -> dict[str, Any]:
        """发送图片编辑表单，并自动兼容多种图片字段名。

        OpenAI 官方 curl 示例多图使用 image[]；部分 SDK/中转站会接受重复 image 字段；
        NewAPI 等旧 OpenAI 兼容接口通常只声明单个 image 字段。
        """

        if is_openai_host(self.base_url) and len(image_bytes_list) > 16:
            raise ValueError("OpenAI Images 编辑最多支持 16 张参考图片")
        default_size = self._resolve_size(model)
        source_size = ""
        if model.strip() not in self.model_size_overrides:
            source_size = await asyncio.to_thread(self._resolve_source_edit_size, model, image_bytes_list[0])
        size_candidates = [source_size, default_size] if source_size and source_size != default_size else [default_size]
        source_mimes = await asyncio.to_thread(lambda: [self._detect_mime_type(image) for image in image_bytes_list])
        if is_openai_host(self.base_url) and any(
            mime not in {"image/png", "image/jpeg", "image/webp"} for mime in source_mimes
        ):
            raise ValueError("OpenAI Images 编辑仅支持 PNG、JPEG 或 WebP 源图")

        last_error = None
        for size_index, size in enumerate(size_candidates):
            if size_index == 0:
                self._log_debug(
                    "OpenAI 图生图尺寸尝试: model=%s source_size=%s request_size=%s default_size=%s image_count=%s",
                    model,
                    source_size,
                    size,
                    default_size,
                    len(image_bytes_list),
                )
            if size_index > 0:
                self._log_warning(
                    "OpenAI 图生图源图尺寸不可用，回退默认尺寸: model=%s source_size=%s fallback_size=%s",
                    model,
                    source_size,
                    size,
                )
            if len(image_bytes_list) > 1:
                field_candidates = [
                    ("image[]", image_bytes_list, "official_array_field"),
                    ("image", image_bytes_list, "repeated_image_field"),
                ]
            else:
                field_candidates = [
                    ("image", image_bytes_list, "single_image_field"),
                    ("image[]", image_bytes_list, "official_array_field"),
                ]
            for field_index, (field_name, submitted_images, field_mode) in enumerate(field_candidates):
                try:
                    self._log_debug(
                        "OpenAI 图生图图片字段尝试: model=%s field_name=%s field_mode=%s submitted_image_count=%s total_image_count=%s",
                        model,
                        field_name,
                        field_mode,
                        len(submitted_images),
                        len(image_bytes_list),
                    )
                    parameters = self._build_images_generation_payload(prompt, model, n, edit_size=size)
                    # 编辑与生成复用可选字段，包括 moderation；复合扩展值必须使用 JSON。
                    form = aiohttp.FormData()
                    for key, value in parameters.items():
                        if value is not None:
                            serialized = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                            form.add_field(str(key), serialized)
                    for image_bytes, mime_type in zip(submitted_images, source_mimes, strict=True):
                        form.add_field(
                            field_name,
                            image_bytes,
                            filename=self._guess_filename_by_mime_type(mime_type),
                            content_type=mime_type,
                        )
                    return await self._post_form(url=url, form=form)
                except OpenAIRequestError as exc:
                    last_error = exc
                    # 只针对明确标记的参数校验错误调整表单；不能因鉴权、
                    # 额度或服务错误重发，更不能默默丢掉多图中的部分源图。
                    if exc.can_retry_form and exc.param == "size":
                        break
                    if (
                        exc.can_retry_form
                        and exc.param in {"image", "image[]"}
                        and field_index + 1 < len(field_candidates)
                    ):
                        continue
                    raise
        if last_error is not None:
            raise last_error
        raise RuntimeError("图片编辑表单提交失败")

    @bounded_results
    async def _extract_images(self, response: dict[str, Any]) -> list[bytes]:
        """从接口响应中提取图片。"""

        data = response.get("data")
        if not isinstance(data, list):
            raise RuntimeError("响应中未找到 data 字段")

        image_bytes_list: list[bytes] = []
        for item in data:
            if not isinstance(item, dict):
                raise ProviderResultError(f"{self.provider_label} 图片结果条目格式无效")
            if non_result_item(item):
                continue
            self._raise_response_error(item)
            image_base64 = item.get("b64_json")
            if isinstance(image_base64, str) and image_base64:
                image = await self._decode_base64_image(image_base64)
            else:
                # 部分兼容服务在 url 字段返回 data URL，不应交给 HTTP 下载器。
                image_url = item.get("url")
                image = await self._extract_image_bytes_from_string(image_url) if isinstance(image_url, str) else None
            if not image:
                raise ProviderResultError(f"{self.provider_label} 图片结果缺少有效的 Base64 或 URL")
            image_bytes_list.append(image)

        if not image_bytes_list:
            raise RuntimeError("未找到有效的图片数据")
        return image_bytes_list

    @bounded_results
    async def _extract_images_auto(self, response: dict[str, Any]) -> list[bytes]:
        """自动尝试多种图片响应格式。"""

        self._raise_response_error(response)
        if non_result_item(response):
            raise ProviderResultError(f"{self.provider_label} 只返回了输入或中间图片，未收到成品")
        try:
            if isinstance(response.get("data"), list) and response["data"]:
                return await self._extract_images(response)
            return await self._extract_chat_completion_images(response)
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderResultError(f"{self.provider_label} 图片结果解析失败：{self._sanitize_text(exc)}") from None

    @bounded_results
    async def _extract_chat_completion_images(self, response: dict[str, Any]) -> list[bytes]:
        """从 chat completions 响应中提取图片。"""

        choices = response.get("choices", [])
        if not isinstance(choices, list):
            raise RuntimeError("chat completions 响应中未找到 choices 字段")

        image_bytes_list: list[bytes] = []
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            message = choice.get("message")
            if not isinstance(message, dict) or non_result_item(choice) or non_result_item(message):
                continue
            self._raise_response_error(message)

            content = message.get("content")
            if isinstance(content, str):
                image_bytes_list.extend(await self._extract_images_from_string(content))

            if isinstance(content, list):
                for item in content:
                    image_bytes_list.extend(await self._extract_images_from_content_item(item))

            direct_images = message.get("images")
            if isinstance(direct_images, list):
                for item in direct_images:
                    image_bytes_list.extend(await self._extract_images_from_content_item(item))

        if image_bytes_list:
            return image_bytes_list

        for key in ("output", "images"):
            response_output = response.get(key)
            if isinstance(response_output, list):
                for item in response_output:
                    image_bytes_list.extend(await self._extract_images_from_content_item(item))
                if image_bytes_list:
                    return image_bytes_list

        if not choices and not response.get("output") and any(
            response.get(key) for key in ("image", "image_url", "b64_json")
        ):
            image_bytes_list.extend(await self._extract_images_from_content_item(response))

        if image_bytes_list:
            return image_bytes_list

        raise RuntimeError(
            f"聊天绘图响应中未找到可解析的图片数据；request_id={self._sanitize_text(response.get('id', 'unknown'))}"
        )

    @bounded_results
    async def _extract_images_from_string(self, value: str) -> List[bytes]:
        """解析所有 Markdown 图片，避免多图响应只返回第一张。"""

        references = await asyncio.to_thread(self._MARKDOWN_IMAGE_PATTERN.findall, value)
        if not references:
            references = [value.strip()]
        images: List[bytes] = []
        for reference in references:
            extracted = await self._extract_image_bytes_from_string(reference)
            if extracted is not None:
                images.append(extracted)
        return images

    @bounded_results
    async def _extract_images_from_content_item(self, item: Any) -> List[bytes]:
        """保留结构化内容中所有图片，而不是每个片段只取一张。"""

        if isinstance(item, str):
            return await self._extract_images_from_string(item)
        if isinstance(item, dict):
            if non_result_item(item):
                return []
            self._raise_response_error(item)
            for key in ("text", "content"):
                value = item.get(key)
                if isinstance(value, str):
                    images = await self._extract_images_from_string(value)
                    if images:
                        return images
            for key in ("content", "parts", "images"):
                nested = item.get(key)
                if isinstance(nested, list):
                    images = []
                    for entry in nested:
                        images.extend(await self._extract_images_from_content_item(entry))
                    if images:
                        return images
            if isinstance(item.get("image"), dict):
                return await self._extract_images_from_content_item(item["image"])
        extracted = await self._extract_image_bytes_from_content_item(item)
        return [extracted] if extracted is not None else []

    @bounded_results
    async def _extract_image_bytes_from_content_item(self, item: Any) -> bytes | None:
        """从已检查的单个内容片段中提取图片，不重复遍历嵌套内容。"""

        if not isinstance(item, dict):
            return None

        image_base64 = item.get("b64_json") or item.get("image_base64") or item.get("base64")
        if item.get("type") == "image_generation_call":
            if item.get("status") != "completed":
                raise ProviderResultError("图片调用未返回完成状态")
            image_base64 = item.get("result")
        if isinstance(image_base64, str) and image_base64:
            return await self._decode_base64_image(image_base64)

        inline_data = item.get("inline_data") or item.get("inlineData")
        if isinstance(inline_data, dict):
            inline_base64 = inline_data.get("data")
            if isinstance(inline_base64, str) and inline_base64:
                return await self._decode_base64_image(inline_base64)

        source = item.get("source")
        if isinstance(source, dict):
            source_base64 = source.get("data")
            if isinstance(source_base64, str) and source_base64:
                return await self._decode_base64_image(source_base64)
            source_url = source.get("url")
            if isinstance(source_url, str) and source_url:
                return await self._extract_image_bytes_from_string(source_url)
        elif isinstance(source, str) and source:
            return await self._extract_image_bytes_from_string(source)

        image_url = item.get("url")
        if isinstance(image_url, str) and image_url:
            return await self._extract_image_bytes_from_string(image_url)

        image_field = item.get("image")
        if isinstance(image_field, str):
            return await self._extract_image_bytes_from_string(image_field)

        image_url_object = item.get("image_url")
        if isinstance(image_url_object, dict):
            image_url = image_url_object.get("url")
        else:
            image_url = image_url_object
        if isinstance(image_url, str) and image_url:
            return await self._extract_image_bytes_from_string(image_url)

        data_field = item.get("data")
        if isinstance(data_field, str) and data_field:
            return await self._extract_image_bytes_from_string(data_field)

        return None

    @staticmethod
    async def _decode_base64_image(value: str) -> bytes:
        """兼容纯 Base64 和带类型前缀的 data URL，共用单次响应预算。"""

        if value.startswith("data:image/"):
            _, _, value = value.partition(";base64,")
        if not value:
            raise ProviderResultError("图片 Base64 为空或格式无效")
        return await asyncio.to_thread(decode_result_base64, value, validate=True)

    @bounded_results
    async def _extract_image_bytes_from_string(self, value: str) -> bytes | None:
        """从字符串中提取图片数据。"""

        if value.startswith("data:image/"):
            return await self._decode_base64_image(value)

        if value.startswith("http://") or value.startswith("https://"):
            return await self._download_image(value)

        markdown_match = self._MARKDOWN_IMAGE_PATTERN.search(value)
        if markdown_match is not None:
            return await self._extract_image_bytes_from_string(markdown_match.group(1))

        return None

    async def _download_image(self, url: str) -> bytes:
        """下载 URL 形式返回的图片。"""

        return await download_image(
            url,
            base_url=self.base_url,
            proxy_settings=self.proxy_settings,
            skip_ip_check=self.skip_image_url_ip_check,
            timeout_seconds=self.request_timeout_seconds,
        )

    def _raise_response_error(self, response: dict[str, Any], *, http_status: int = 200) -> None:
        """HTTP 200 也可能携带业务失败，不能把它当作正常图片响应。"""

        error = response.get("error")
        status = str(response.get("status", "")).strip().casefold()
        if status in BLOCKED_STATES or response.get("blocked") is True or response.get("type") == "refusal":
            raise ProviderRequestError(http_status, "content_filter", f"{self.provider_label} 拒绝了图片请求")
        business_code = response.get("statusCode", response.get("code"))
        pending = http_status == 202 or status in PENDING_STATES or str(business_code) == "202"
        choices = response.get("choices")
        if isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                message = choice.get("message")
                if str(choice.get("finish_reason")).strip().casefold() in BLOCKED_STATES or (
                    isinstance(message, dict) and message.get("refusal")
                ):
                    raise ProviderRequestError(http_status, "content_filter", "图片请求被聊天模型拒绝")
                if str(choice.get("finish_reason")).strip().casefold() in FAILED_STATES | {"length"}:
                    raise ProviderResultError("聊天绘图没有完整返回结果，未重新生成")
        if not error and (
            response.get("success") is False or status in FAILED_STATES
            or re.fullmatch("[45][0-9]{2}", str(business_code)) or re.fullmatch("[45][0-9]{2}", status)
        ):
            error = {"message": response.get("message") or "上游未完成图片生成", "code": business_code or status}
        if not error:
            if pending:
                self._raise_pending(response)
            data = response.get("data")
            if isinstance(data, dict) and (
                data.get("task_id") or data.get("taskId") or str(data.get("status", "")).casefold() in PENDING_STATES
            ):
                self._raise_pending(data)
            if response.get("task_id") and not any(response.get(key) for key in ("choices", "data", "output", "images")):
                self._raise_pending(response)
            return
        if isinstance(error, dict):
            code = error.get("code") or error.get("type") or "unknown"
            message = error.get("message") or "上游未提供错误说明"
        else:
            code, message = "unknown", error
        failure = OpenAIRequestError(
            http_status,
            self._sanitize_text(code),
            "",
            f"{self.provider_label} 图片接口业务失败: "
            f"code={self._sanitize_text(code)} message={self._sanitize_text(message)} "
            f"request_id={self._sanitize_text(response.get('request_id') or response.get('id') or 'unknown')}",
        )
        failure.retryable = failure.allow_fallback = False
        if pending and not failure.rejected:
            self._raise_pending(response)
        raise failure

    def _sanitize_text(self, value: Any) -> str:
        """错误诊断不得包含凭证、图片数据或签名 URL。"""
        return sanitize_provider_text(value, self.api_key)

    def _log_debug(self, message: str, *args: Any) -> None:
        """记录调试日志。"""
        if self.logger is not None:
            self.logger.debug(message, *sanitized_log_args(args, self.api_key))

    def _log_warning(self, message: str, *args: Any) -> None:
        """记录警告日志。"""
        if self.logger is not None:
            self.logger.warning(message, *sanitized_log_args(args, self.api_key))
