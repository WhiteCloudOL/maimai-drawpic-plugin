"""阿里云百炼图像平台传输适配器。"""

from __future__ import annotations

from io import BytesIO
from PIL import Image
from typing import Any, FrozenSet, Set
from urllib.parse import urlsplit
import aiohttp
import asyncio
import base64
import json
import math
import re
import time

from ...domain.errors import ProviderOutcomeUnknown, ProviderRequestError, ProviderResultError, ProviderSubmittedError
from .requests import encode_json_body, generation_submission, query_submitted_task, submitted_task, validate_submission
from .responses import non_result_item, require_final_result
from ..http import (
    HttpProxySettings,
    has_generation_receipt,
    provider_response_error,
    read_response_text,
    sanitize_provider_text,
    sanitize_provider_url,
    sanitized_log_args,
)
from ..media.collection import MAX_RESULT_PIXELS, bounded_results, decode_result_base64
from ..media.downloads import download_image
from ..media.images import check_requested_size, detect_mime_type, validate_image_bytes
from ...domain.models.aliyun_profiles import (
    AliyunRequestOptions,
    aliyun_model_availability_error,
    build_aliyun_parameters,
    resolve_aliyun_model_profile,
    supports_aliyun_negative_prompt,
    validate_aliyun_prompt,
    validate_aliyun_task,
)


class AliyunImage:
    """阿里云百炼同步与异步图像接口适配器。"""

    _SYNC_GENERATION_PATH = "services/aigc/multimodal-generation/generation"
    _ASYNC_GENERATION_PATH = "services/aigc/image-generation/generation"
    _ASYNC_HEADER = {"X-DashScope-Async": "enable"}
    _TERMINAL_FAILURE_STATES = {"FAILED", "CANCELED", "CANCELLED", "EXPIRED", "UNKNOWN"}

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://dashscope.aliyuncs.com/api/v1",
        logger: Any | None = None,
        request_timeout_seconds: int = 20,
        default_size: str = "2048*2048",
        model_size_overrides: dict[str, str] | None = None,
        negative_prompt: str = "",
        prompt_extend: bool = True,
        qwen_prompt_extend_mode: str = "direct",
        qwen_enable_thinking: bool = True,
        zimage_prompt_extend: bool = False,
        seed: int = 0,
        watermark: bool = False,
        max_images: int = 1,
        image_input_mode: str = "auto",
        async_poll_interval_seconds: float = 5.0,
        kling_aspect_ratio: str = "1:1",
        kling_resolution: str = "auto",
        kling_result_type: str = "single",
        kling_series_amount: int = 4,
        qwen_extra_parameters: dict[str, Any] | None = None,
        zimage_extra_parameters: dict[str, Any] | None = None,
        kling_extra_parameters: dict[str, Any] | None = None,
        vidu_extra_parameters: dict[str, Any] | None = None,
        extra_parameters: dict[str, Any] | None = None,
        proxy_settings: HttpProxySettings | None = None,
        skip_image_url_ip_check: bool = False,
    ) -> None:
        self.api_key = api_key.strip()
        self.base_url = self._normalize_base_url(base_url)
        self.logger = logger
        self.request_timeout_seconds = max(int(request_timeout_seconds), 1)
        self.image_input_mode = image_input_mode.strip().lower()
        interval = float(async_poll_interval_seconds)
        if not math.isfinite(interval):
            raise ValueError("百炼异步轮询间隔须为有限秒数")
        self.async_poll_interval_seconds = max(interval, 0.25)
        self.request_options = AliyunRequestOptions(
            default_size=default_size.strip(),
            model_size_overrides={
                str(model).strip(): str(size).strip()
                for model, size in (model_size_overrides or {}).items()
                if str(model).strip() and str(size).strip()
            },
            negative_prompt=negative_prompt.strip(),
            prompt_extend=prompt_extend,
            qwen_prompt_extend_mode=qwen_prompt_extend_mode.strip().lower(),
            qwen_enable_thinking=qwen_enable_thinking,
            zimage_prompt_extend=zimage_prompt_extend,
            seed=int(seed),
            watermark=watermark,
            max_images=max(int(max_images), 1),
            kling_aspect_ratio=kling_aspect_ratio.strip(),
            kling_resolution=kling_resolution.strip().lower(),
            kling_result_type=kling_result_type.strip().lower(),
            kling_series_amount=int(kling_series_amount),
            qwen_extra_parameters=dict(qwen_extra_parameters or {}),
            zimage_extra_parameters=dict(zimage_extra_parameters or {}),
            kling_extra_parameters=dict(kling_extra_parameters or {}),
            vidu_extra_parameters=dict(vidu_extra_parameters or {}),
            legacy_extra_parameters=dict(extra_parameters or {}),
        )
        self.proxy_settings = proxy_settings or HttpProxySettings.disabled()
        self.skip_image_url_ip_check = skip_image_url_ip_check

    @staticmethod
    def _normalize_base_url(base_url: str) -> str:
        """校验并规范化包含 ``/api/v1`` 的 DashScope Base URL。"""

        normalized_url = base_url.strip().rstrip("/")
        parsed_url = urlsplit(normalized_url)
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname or parsed_url.username is not None:
            raise ValueError("阿里云 DashScope Base URL 必须是有效的 HTTP(S) 地址")
        if parsed_url.query or parsed_url.fragment:
            raise ValueError("阿里云 DashScope Base URL 不能包含查询参数或片段")
        if not parsed_url.path.rstrip("/").endswith("/api/v1"):
            raise ValueError("阿里云 DashScope Base URL 必须包含并以 /api/v1 结尾")
        return normalized_url

    def _build_url(self, path: str) -> str:
        """基于可配置 Base URL 构造接口地址。"""

        return f"{self.base_url}/{path.lstrip('/')}"

    async def generate_images(
        self,
        prompt: str,
        model: str,
        n: int = 1,
    ) -> list[bytes]:
        """按模型能力选择同步或异步文生图接口。"""

        normalized_model = model.strip()
        validate_aliyun_task(
            normalized_model,
            "draw",
            0,
            self.image_input_mode,
        )
        payload = self._build_payload(
            prompt,
            normalized_model,
            "draw",
            [],
            n,
        )
        return await self._execute_request(normalized_model, payload)

    async def edit_images(
        self,
        prompt: str,
        model: str,
        image_bytes_list: list[bytes],
        n: int = 1,
    ) -> list[bytes]:
        """兼容旧调用；URL 模型会明确提示需要结构化源图接口。"""

        return await self.edit_images_with_urls(
            prompt,
            model,
            image_bytes_list,
            [""] * len(image_bytes_list),
            n,
        )

    async def edit_images_with_urls(
        self,
        prompt: str,
        model: str,
        image_bytes_list: list[bytes],
        image_urls: list[str],
        n: int = 1,
    ) -> list[bytes]:
        """根据模型要求使用 Base64 或适配器原始 URL 执行图生图。"""

        normalized_model = model.strip()
        image_count = len(image_bytes_list)
        resolved_input_mode = validate_aliyun_task(
            normalized_model,
            "edit_image",
            image_count,
            self.image_input_mode,
        )
        image_values = await asyncio.to_thread(
            self._build_image_values,
            normalized_model,
            resolved_input_mode,
            image_bytes_list,
            image_urls,
        )
        payload = self._build_payload(
            prompt,
            normalized_model,
            "edit_image",
            image_values,
            n,
        )
        return await self._execute_request(normalized_model, payload)

    @staticmethod
    def _validate_source_images(model: str, images: list[bytes]) -> None:
        """根据真实文件格式检查参考图，避免提交上游明确不支持的图片。"""

        family = resolve_aliyun_model_profile(model).family
        name = model.casefold()
        v4 = "kling-v4-" in name
        if family == "vidu" and sum(map(len, images)) > 50 * 1024 * 1024:
            raise ValueError("Vidu 参考图合计不能超过 50 MB")
        for index, raw in enumerate(images, 1):
            if family == "qwen" and len(raw) > 10 * 1024 * 1024:
                raise ValueError(f"千问第 {index} 张参考图不能超过 10 MB")
            with Image.open(BytesIO(raw)) as source:
                short, long = sorted(source.size)
                if family == "qwen" and name.startswith(("qwen-image-2.1", "qwen-image-3.0")):
                    if long > 8000 or long > short * 10:
                        raise ValueError(f"千问第 {index} 张参考图最长边不能超过 8000，长短边比不能超过 10:1")
                elif family == "kling":
                    if source.format not in {"JPEG", "PNG"}:
                        raise ValueError(f"可灵第 {index} 张参考图仅支持 JPEG 或 PNG")
                    if not v4 and ("A" in source.getbands() or "transparency" in source.info):
                        raise ValueError(f"可灵 V3 第 {index} 张参考图不支持透明通道")
                    if short < 300 or (not v4 and long > 8000) or long * 2 > short * 5:
                        raise ValueError(f"可灵第 {index} 张参考图尺寸不符合要求，短边至少 300，长短边比最多 2.5:1，V3 最长边 8000")
                    limit = 30 if v4 else 10
                    if len(raw) > limit * 1024 * 1024:
                        raise ValueError(f"可灵第 {index} 张参考图不能超过 {limit} MB")
                elif family == "vidu" and (source.format not in {"JPEG", "PNG", "WEBP"} or long > short * 4):
                    raise ValueError(f"Vidu 第 {index} 张参考图仅支持 JPEG、PNG 或 WebP，长短边比不能超过 4:1")

    def _build_image_values(
        self,
        model: str,
        input_mode: str,
        image_bytes_list: list[bytes],
        image_urls: list[str],
    ) -> list[str]:
        """构造上游图片值，URL 模式不允许退回 Base64。"""

        if input_mode == "base64":
            self._validate_source_images(model, image_bytes_list)
            image_values: list[str] = []
            for image_bytes in image_bytes_list:
                mime_type = detect_mime_type(image_bytes)
                encoded_image = base64.b64encode(image_bytes).decode("ascii")
                image_values.append(f"data:{mime_type};base64,{encoded_image}")
            return image_values

        if len(image_urls) != len(image_bytes_list):
            raise ValueError(f"阿里云模型 {model} 使用 URL 输入时，源图数据与 URL 数量必须一致")
        normalized_urls: list[str] = []
        for image_url in image_urls:
            parsed_url = urlsplit(image_url.strip())
            if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname or parsed_url.username is not None:
                raise ValueError(f"阿里云模型 {model} 需要适配器提供每张源图的 HTTP(S) URL")
            normalized_urls.append(image_url.strip())
        self._validate_source_images(model, image_bytes_list)
        return normalized_urls

    def _build_payload(
        self,
        prompt: str,
        model: str,
        task_type: str,
        image_values: list[str],
        n: int,
    ) -> dict[str, Any]:
        """构造统一消息请求体，模型参数由 models 层负责。"""

        profile = resolve_aliyun_model_profile(model)
        if self.request_options.negative_prompt and not supports_aliyun_negative_prompt(model):
            prompt += f"\nNegative prompt: {self.request_options.negative_prompt}"
        validate_aliyun_prompt(profile, prompt)
        text_content = {"text": prompt}
        image_content = [{"image": image_value} for image_value in image_values]
        if profile.family in {"kling", "vidu"}:
            content = [text_content, *image_content]
        else:
            content = [*image_content, text_content]
        parameters = build_aliyun_parameters(model, task_type, n, self.request_options)
        check_requested_size(parameters.get("size"))
        if profile.family == "vidu" and parameters.get("size") not in (None, "auto"):
            width, height = map(int, parameters["size"].split("*"))
            if width * height * parameters["n"] > MAX_RESULT_PIXELS:
                raise ValueError(f"Vidu 单次输出总像素不能超过 {MAX_RESULT_PIXELS}，请降低尺寸或图片张数")
        if (
            profile.family == "vidu"
            and parameters.get("resolution") == "4K"
            and parameters.get("aspect_ratio") in ("4:1", "1:4", "1:8", "8:1")
        ):
            raise ValueError("Vidu 4K 超宽或超长画幅会超过插件支持的 8192 像素边长，请改用 2K")
        return {
            "model": model,
            "input": {
                "messages": [
                    {
                        "role": "user",
                        "content": content,
                    }
                ]
            },
            "parameters": parameters,
        }

    async def _execute_request(
        self,
        model: str,
        payload: dict[str, Any],
    ) -> list[bytes]:
        """生成后仅查询和读取已受理的结果，保留异步远端任务 ID。"""

        if reason := aliyun_model_availability_error(model, self.base_url):
            raise ValueError(reason)
        profile = resolve_aliyun_model_profile(model)
        sources = [
            item["image"]
            for message in payload.get("input", {}).get("messages", [])
            for item in message["content"]
            if "image" in item
        ]
        source_urls = {value.partition("#")[0] for value in sources if value[:5].casefold() != "data:"}
        mask = payload.get("parameters", {}).get("mask")
        if isinstance(mask, dict) and isinstance(mask.get("image"), str):
            source_urls.add(mask["image"].partition("#")[0])
        if profile.is_async:
            task_id = await self._submit_async_task(model, payload)
            async with submitted_task("阿里云", task_id):
                response = await self._poll_async_task(task_id, model)
                self._verify_source_count(response, model, len(sources))
                return await self._extract_images(response, model, frozenset(source_urls))

        response = await self._post_json(
            self._build_url(self._SYNC_GENERATION_PATH),
            payload,
        )
        self._raise_for_business_error(response, model=model, operation="同步生成")
        self._verify_source_count(response, model, len(sources))
        return await self._extract_images(response, model, frozenset(source_urls))

    def _verify_source_count(self, response: dict[str, Any], model: str, expected: int) -> None:
        """千问 3.0 和可灵 V4 的官方回执提供输入图数量。未返回计量时不推断。"""

        name = model.casefold()
        if not (name.startswith("qwen-image-3.0") or name == "kling/kling-v4-image-generation"):
            return
        usage = response.get("usage")
        if not isinstance(usage, dict) or "input_image_count" not in usage:
            return
        count = usage["input_image_count"]
        if isinstance(count, str) and re.fullmatch("[0-9]{1,3}", count):
            count = int(count)
        if type(count) is not int or count != expected:
            actual = str(count) if type(count) is int else "无效"
            raise ProviderResultError(
                f"百炼回执的参考图数量为 {actual}，与提交的 {expected} 张不符，未发送图片或重新绘制"
                f"（request_id={self._response_request_id(response) or 'unknown'}）"
            )

    @staticmethod
    def _submitted_id(response: dict[str, Any]) -> str:
        """只允许单个任务编号进入查询路径和异常信息。"""

        output = response.get("output")
        task_id = output.get("task_id") if isinstance(output, dict) else ""
        if isinstance(task_id, str) and re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,255}", task_id.strip()):
            return task_id.strip()
        return ""

    async def _submit_async_task(
        self,
        model: str,
        payload: dict[str, Any],
    ) -> str:
        """提交异步图片任务并返回任务 ID。"""

        response = await self._post_json(
            self._build_url(self._ASYNC_GENERATION_PATH),
            payload,
            extra_headers=self._ASYNC_HEADER,
        )
        task_id = self._submitted_id(response)
        if not task_id:
            self._raise_for_business_error(response, model=model, operation="异步任务提交")
            request_id = self._response_request_id(response)
            raise ProviderOutcomeUnknown(
                f"阿里云模型 {model} 异步任务提交响应缺少有效 task_id（request_id={request_id or 'unknown'}）"
            )
        async with submitted_task("阿里云", task_id):
            self._raise_for_business_error(response, model=model, operation="异步任务提交")
            status = self._sanitize_text(response["output"].get("task_status") or "").strip().upper()
            if status in self._TERMINAL_FAILURE_STATES:
                raise ProviderResultError(f"百炼提交回执已显示任务终止，状态 {status}")
        self._log_info(
            "阿里云异步任务已提交: model=%s task_id=%s request_id=%s",
            model,
            task_id,
            self._response_request_id(response) or "unknown",
        )
        return task_id

    async def _poll_async_task(
        self,
        task_id: str,
        model: str,
    ) -> dict[str, Any]:
        """轮询异步任务，仅在状态发生变化时记录日志。"""

        started_at = time.monotonic()
        previous_status = ""
        while True:
            response = await query_submitted_task(
                lambda: self._get_json(self._build_url(f"tasks/{task_id}")),
                poll_interval=self.async_poll_interval_seconds,
            )
            output = response.get("output")
            status_value = output.get("task_status") if isinstance(output, dict) else ""
            status = self._sanitize_text(status_value or "").strip().upper()
            request_id = self._response_request_id(response)
            if isinstance(output, dict) and "task_id" in output and self._submitted_id(response) != task_id:
                raise ProviderOutcomeUnknown("查询返回的任务 ID 与已提交任务不符，无法确认图片归属")

            if status != previous_status:
                self._log_debug(
                    "阿里云异步任务状态变化: model=%s task_id=%s from=%s to=%s duration=%.2fs request_id=%s",
                    model,
                    task_id,
                    previous_status or "SUBMITTED",
                    status or "MISSING",
                    time.monotonic() - started_at,
                    request_id or "unknown",
                )
                previous_status = status

            if status in self._TERMINAL_FAILURE_STATES:
                code, message, request_id = self._extract_error_fields(response)
                if code == "unknown":
                    code = status
                if message == "未知错误":
                    message = "异步任务未成功完成"
                error = ProviderRequestError(
                    200,
                    code,
                    f"阿里云模型 {model} 异步任务 {task_id} 终止："
                    f"status={status}, code={code}, message={message}, "
                    f"request_id={request_id or 'unknown'}"
                )
                if error.rejected:
                    # 审核错误保留分类，其他已受理任务的终态失败仍不能触发重绘。
                    error.remote_task_id = task_id
                    error.request_id = request_id
                    raise error
                raise ProviderResultError(str(error))
            self._raise_for_business_error(response, model=model, operation="异步任务查询")
            if status == "SUCCEEDED":
                return response
            if not status:
                raise ProviderOutcomeUnknown(
                    f"阿里云模型 {model} 异步任务 {task_id} 查询响应缺少 "
                    f"task_status（request_id={request_id or 'unknown'}）"
                )
            if status not in {"PENDING", "RUNNING"}:
                raise ProviderOutcomeUnknown(
                    f"阿里云模型 {model} 异步任务 {task_id} 返回未知状态 "
                    f"{status}（request_id={request_id or 'unknown'}）"
                )
            await asyncio.sleep(self.async_poll_interval_seconds)

    def _build_headers(
        self,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """构建鉴权请求头；请求头内容不得进入日志。"""

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        headers.update(extra_headers or {})
        return headers

    @generation_submission
    async def _post_json(
        self,
        url: str,
        payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """发送 JSON POST 请求，不记录请求体和鉴权信息。"""

        return await self._request_json(
            "POST",
            url,
            payload=payload,
            extra_headers=extra_headers,
        )

    async def _get_json(self, url: str) -> dict[str, Any]:
        """发送 JSON GET 请求。"""

        return await self._request_json("GET", url)

    async def _request_json(
        self,
        method: str,
        url: str,
        payload: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """执行 HTTP 请求并生成可追踪、脱敏的传输错误。"""

        started_at = time.monotonic()
        timeout = aiohttp.ClientTimeout(total=self.request_timeout_seconds)
        async with aiohttp.ClientSession(
            timeout=timeout,
            **self.proxy_settings.aiohttp_session_kwargs(),
        ) as session:
            encoded = None
            if method == "POST":
                if payload is None:
                    raise ValueError("阿里云生成请求缺少请求体")
                encoded = await encode_json_body(payload)
                validate_submission()
            async with session.request(
                method,
                url,
                headers=self._build_headers(extra_headers),
                data=encoded,
                allow_redirects=False,
                **self.proxy_settings.aiohttp_request_kwargs(),
            ) as response:
                response_text = await read_response_text(response)
                duration = time.monotonic() - started_at
                try:
                    response_json = await asyncio.to_thread(json.loads, response_text)
                except (ValueError, RecursionError) as exc:
                    self._log_error(
                        "阿里云图片接口返回非 JSON: method=%s status=%s duration=%.2fs url=%s response_length=%s",
                        method,
                        response.status,
                        duration,
                        self._sanitize_url(url),
                        len(response_text),
                    )
                    if response.status != 200:
                        raise provider_response_error(response.status, "", self.api_key, "百炼图片接口返回非 JSON 响应") from exc
                    raise ProviderResultError("阿里云图片接口返回非 JSON 响应，未重新生成") from exc

                if not isinstance(response_json, dict):
                    raise ProviderResultError("阿里云图片接口响应必须为 JSON 对象")
                if response.status != 200:
                    code, message, request_id = self._extract_error_fields(response_json)
                    self._log_error(
                        "阿里云图片接口 HTTP 失败: method=%s status=%s duration=%.2fs "
                        "url=%s code=%s message=%s request_id=%s",
                        method,
                        response.status,
                        duration,
                        self._sanitize_url(url),
                        code,
                        message,
                        request_id,
                    )
                    error = provider_response_error(
                        response.status, {"code": code, "message": message}, self.api_key,
                        f"阿里云图片接口拒绝 request_id={request_id}",
                    )
                    output = response_json.get("output")
                    if not error.rejected and (
                        has_generation_receipt(response_json) or isinstance(output, dict) and output.get("choices")
                    ):
                        error.retryable = error.allow_fallback = False
                        error.outcome_unknown = True
                    task_id = self._submitted_id(response_json)
                    if task_id and not error.rejected:
                        raise ProviderSubmittedError("阿里云", task_id, str(error), outcome_unknown=True)
                    if task_id:
                        error.remote_task_id = task_id
                    if method.upper() != "POST" and not error.rejected:
                        if error.outcome_unknown:
                            raise ProviderOutcomeUnknown(str(error))
                        raise ProviderResultError(f"已提交任务的查询失败，未重新生成：{error}")
                    raise error
                return response_json

    def _raise_for_business_error(
        self,
        response: dict[str, Any],
        *,
        model: str,
        operation: str,
    ) -> None:
        """将百炼业务错误转换为包含追踪信息的安全异常。"""

        output = response.get("output")
        nested_code = output.get("code") if isinstance(output, dict) else None
        if not response.get("error") and all(code in (None, 0, "", "0") for code in (response.get("code"), nested_code)):
            return
        code, message, request_id = self._extract_error_fields(response)
        self._log_error(
            "阿里云图片接口业务失败: operation=%s model=%s code=%s message=%s request_id=%s",
            operation,
            model,
            code,
            message,
            request_id,
        )
        error = ProviderRequestError(
            200, code, f"阿里云模型 {model} {operation}失败 code={code}, message={message}, request_id={request_id}"
        )
        error.remote_task_id = self._submitted_id(response)
        error.request_id = request_id
        raise error

    def _extract_error_fields(
        self,
        response: dict[str, Any],
    ) -> tuple[str, str, str]:
        output = response.get("output")
        output = output if isinstance(output, dict) else {}
        error = response.get("error")
        error = error if isinstance(error, dict) else {}
        code = next(
            (value for value in (output.get("code"), response.get("code"), error.get("code"), error.get("type"))
             if value not in (None, 0, "", "0")), "unknown",
        )
        code = self._sanitize_text(code)
        message = self._sanitize_text(output.get("message") or response.get("message") or error.get("message") or "未知错误")
        request_id = self._response_request_id(response) or "unknown"
        return code, message, request_id

    def _response_request_id(self, response: dict[str, Any]) -> str:
        request_id = response.get("request_id")
        return self._sanitize_text(request_id).strip() if request_id is not None else ""

    def _sanitize_text(self, value: Any) -> str:
        """移除错误文本中的密钥、Base64 和 URL 查询参数。"""

        return sanitize_provider_text(value, self.api_key)

    @staticmethod
    def _sanitize_url(url: str) -> str:
        """日志与错误中只保留 URL 的协议、主机和路径。"""

        return sanitize_provider_url(str(url))

    @bounded_results
    async def _extract_images(
        self,
        response: dict[str, Any],
        model: str = "",
        source_urls: FrozenSet[str] = frozenset(),
    ) -> list[bytes]:
        """从同步或异步响应中提取并下载生成图片。"""

        output = response.get("output")
        require_final_result(response, "百炼")
        if isinstance(output, dict):
            require_final_result(output, "百炼")
        choices = output.get("choices") if isinstance(output, dict) else None
        if not isinstance(choices, list):
            request_id = self._response_request_id(response)
            self._log_error(
                "阿里云响应解析失败: model=%s reason=missing_choices request_id=%s",
                model or "unknown",
                request_id or "unknown",
            )
            raise ProviderResultError(
                f"阿里云模型 {model or 'unknown'} 响应缺少 output.choices（request_id={request_id or 'unknown'}）"
            )

        prefer_watermark = model.casefold().startswith("kling/") and self.request_options.kling_extra_parameters.get(
            "watermark", self.request_options.watermark
        )
        image_urls: list[str] = []
        seen: Set[str] = set(source_urls)
        for choice in choices:
            if not isinstance(choice, dict) or non_result_item(choice):
                continue
            require_final_result(choice, "百炼")
            message = choice.get("message")
            if not isinstance(message, dict) or message.get("role", "assistant") != "assistant" or non_result_item(message):
                continue
            require_final_result(message, "百炼")
            content = message.get("content")
            if not isinstance(content, list):
                continue
            for item in content:
                if not isinstance(item, dict) or non_result_item(item):
                    continue
                require_final_result(item, "百炼")
                image_url = (item.get("watermark_image") if prefer_watermark else None) or item.get("image")
                if isinstance(image_url, str) and image_url.strip():
                    value = image_url.strip()
                    if value[:5].casefold() != "data:":
                        location = value.partition("#")[0]
                        if location in seen:
                            continue
                        seen.add(location)
                    image_urls.append(value)
        if not image_urls:
            request_id = self._response_request_id(response)
            raise ProviderResultError(
                f"阿里云模型 {model or 'unknown'} 响应中没有可用图片（request_id={request_id or 'unknown'}）"
            )
        usage = response.get("usage")
        if isinstance(usage, dict) and usage.get("output_image_count", usage.get("image_count")) in (0, "0"):
            raise ProviderResultError("百炼回执显示成功生成 0 张图片，未重新生成")
        results: list[bytes] = []
        for value in image_urls:
            if value[:5].lower() == "data:":
                results.append(await asyncio.to_thread(self._decode_data_url, value))
            else:
                results.append(await self._download_image(value))
        return results

    @staticmethod
    def _decode_data_url(value: str) -> bytes:
        """千问同步 b64_json 的 image 字段是 Data URL，无需再向外请求。"""

        prefix, _, encoded = value.partition(",")
        if not encoded or not re.fullmatch(r"data:image/[a-z0-9.+-]+;base64", prefix, re.IGNORECASE):
            raise ProviderResultError("阿里云返回的图片 Data URL 格式无效，未重新生成")
        try:
            return validate_image_bytes(decode_result_base64(encoded, validate=True))
        except (OSError, ValueError) as exc:
            raise ProviderResultError(f"阿里云返回的 Base64 图片无效（{type(exc).__name__}），未重新生成") from None

    async def _download_image(self, url: str) -> bytes:
        """下载生成图片，日志中不记录签名查询参数。"""

        return await download_image(
            url,
            base_url=self.base_url,
            proxy_settings=self.proxy_settings,
            skip_ip_check=self.skip_image_url_ip_check,
            timeout_seconds=self.request_timeout_seconds,
        )

    def _log_info(self, message: str, *args: Any) -> None:
        if self.logger is not None:
            self.logger.info(message, *sanitized_log_args(args, self.api_key))

    def _log_debug(self, message: str, *args: Any) -> None:
        if self.logger is not None:
            self.logger.debug(message, *sanitized_log_args(args, self.api_key))

    def _log_error(self, message: str, *args: Any) -> None:
        if self.logger is not None:
            self.logger.error(message, *sanitized_log_args(args, self.api_key))
