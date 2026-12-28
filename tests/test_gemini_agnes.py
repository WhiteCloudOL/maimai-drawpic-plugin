"""通过本机 HTTP 与实际 SDK 验证 Gemini 和 Agnes，所有图像都是测试夹具。"""

from aiohttp import web
from io import BytesIO
from PIL import Image
from typing import Any, Dict, List
import asyncio
import base64
import pytest

from test_model_discovery import server
from test_references import image_bytes, module

agnes = module("infrastructure.providers.agnes")
gemini = module("infrastructure.providers.gemini")
errors = module("domain.errors")


@pytest.mark.parametrize("version,expected", [("", "v1beta"), ("/v1beta", "v1beta"), ("/v1/", "v1")])
def test_sdk_image_request_uses_version_once_and_preserves_references(
    unused_tcp_port: int, version: str, expected: str,
) -> None:
    async def run() -> None:
        raw = image_bytes()
        buffer = BytesIO()
        Image.new("RGB", (320, 480), "#6699bb").save(buffer, "JPEG")
        second = buffer.getvalue()
        assert base64.b64encode(second) != base64.urlsafe_b64encode(second)
        result = image_bytes("#1e7799")
        encoded = base64.b64encode(result).decode()
        paths: List[str] = []
        requests: List[Dict[str, Any]] = []
        model = "gemini-nano-banana-2.1"

        async def handle(request: web.Request) -> web.Response:
            paths.append(request.path)
            requests.append(await request.json())
            assert request.headers.get("x-goog-api-key") == "fake-key"
            assert request.method == "POST" and request.content_type == "application/json"
            return web.json_response({"candidates": [{
                "content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": encoded}}]},
                "finishReason": "STOP",
            }]})

        async with server(handle, unused_tcp_port) as base:
            provider = gemini.GoogleImage("fake-key", base_url=base + "/proxy" + version, image_size="2k",
                                           aspect_ratio="16:9", request_timeout_seconds=47)
            assert provider._client_kwargs["http_options"]["timeout"] == 47000
            assert provider._client_kwargs["http_options"]["retry_options"] == {"attempts": 1}
            assert await asyncio.to_thread(provider.edit_images, "two cats", model, [raw, second]) == [result]
        assert paths == [f"/proxy/{expected}/models/{model}:generateContent"]
        parts = requests[0]["contents"][0]["parts"]
        assert len(parts) == 3 and parts[-1]["text"] == "two cats"
        for part, original, mime in zip(parts[:2], (raw, second), ("image/png", "image/jpeg"), strict=True):
            inline = part["inlineData"]
            assert [inline[key] for key in ("mimeType", "mime_type") if key in inline] == [mime]
            # Google SDK 的标准和 URL 安全 Base64 都可用，仍严格核对每张源图字节及顺序。
            assert inline["data"] in {
                base64.b64encode(original).decode("ascii"), base64.urlsafe_b64encode(original).decode("ascii"),
            }
            assert base64.b64decode(inline["data"], altchars=b"-_", validate=True) == original
        assert requests[0]["generationConfig"]["imageConfig"] == {"aspectRatio": "16:9", "imageSize": "2K"}

    asyncio.run(run())


def test_gemini_filters_safety_even_with_inline_output() -> None:
    response = gemini.types.GenerateContentResponse(candidates=[{
        "content": {"parts": [gemini.types.Part.from_bytes(data=image_bytes(), mime_type="image/png")]},
        "finish_reason": "IMAGE_SAFETY",
    }])
    with pytest.raises(errors.ProviderRequestError) as failure:
        gemini.GoogleImage._extract_images_from_generate_content_response(response)
    assert failure.value.rejected and not failure.value.allow_fallback


def test_google_sdk_revalidates_after_serialization(unused_tcp_port: int) -> None:
    async def run() -> None:
        sent = []
        checks = []
        requests = module("infrastructure.providers.requests")

        async def handle(request: web.Request) -> web.Response:
            sent.append(request.path)
            return web.json_response({}, status=400)

        def guard() -> None:
            checks.append(True)
            if len(checks) > 1:
                raise gemini.TaskRequestError("SOURCE_DISABLED", "参考来源已关闭")

        async with server(handle, unused_tcp_port) as base:
            provider = gemini.GoogleImage("fake-key", base_url=base)
            with requests.submission_scope(guard, 10), pytest.raises(gemini.TaskRequestError) as failure:
                await asyncio.to_thread(provider.edit_images, "sky", "gemini-3-pro-image", [image_bytes()])
            assert failure.value.code == "SOURCE_DISABLED"
        assert not sent and len(checks) == 2

    asyncio.run(run())


def test_google_sdk_user_inline_data_is_not_a_generated_result() -> None:
    response = gemini.types.GenerateContentResponse(candidates=[{
        "content": {"role": "user", "parts": [gemini.types.Part.from_bytes(data=image_bytes(), mime_type="image/png")]},
        "finish_reason": "STOP",
    }])
    with pytest.raises(errors.ProviderResultError):
        gemini.GoogleImage._extract_images_from_generate_content_response(response)


def test_google_official_rejects_unsupported_inputs_before_client_creation(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_client(**kwargs: Any) -> None:
        pytest.fail("Invalid input cannot start an SDK client")

    monkeypatch.setattr(gemini.genai, "Client", no_client)
    provider = gemini.GoogleImage("fake-key")
    source = BytesIO()
    Image.new("RGB", (32, 32), "#00cc66").save(source, "BMP")
    for images in ([], [source.getvalue()], [image_bytes()] * 15):
        with pytest.raises((ValueError, RuntimeError)):
            provider.edit_images("ocean", "gemini-nano-banana-2.1", images)
    with pytest.raises(ValueError):
        provider.generate_images("ocean", "gemini-nano-banana-2.1", n=2)


def test_gemini_truncated_image_never_counts_as_a_completed_result() -> None:
    response = gemini.types.GenerateContentResponse(candidates=[{
        "content": {"parts": [gemini.types.Part.from_bytes(data=image_bytes(), mime_type="image/png")]},
        "finish_reason": "MAX_TOKENS",
    }])
    with pytest.raises(errors.ProviderResultError, match="MAX_TOKENS"):
        gemini.GoogleImage._extract_images_from_generate_content_response(response)


@pytest.mark.parametrize("model,settings", [
    ("models/gemini-2.5-flash-image", {"image_size": "1K"}),
    ("gemini-2.5-flash-image", {"aspect_ratio": "1:8"}),
    ("gemini-3.1-flash-image", {"aspect_ratio": "1:5"}),
    ("gemini-3-pro-image", {"image_size": "512"}),
    ("gemini-3-pro-image", {"aspect_ratio": "8:1"}),
    ("gemini-3.1-flash-image", {"image_size": "4K", "aspect_ratio": "1:8"}),
    ("gemini-3.1-flash-lite-image", {"image_size": "2K"}),
    ("gemini-nano-banana-2.1", {"image_size": "512"}),
    ("gemini-nano-banana-3", {"image_size": "8K"}),
    ("gemini-nano-banana-3", {"extra_parameters": {"candidate_count": 2}}),
    ("gemini-3-pro-image", {"extra_parameters": {"http_options": {"retry_options": {"attempts": 5}}}}),
])
def test_google_unsupported_settings_stop_before_submission(model: str, settings: Dict[str, Any]) -> None:
    provider = gemini.GoogleImage("fake-key", **settings)
    with pytest.raises(ValueError):
        provider._validate_image_config(model, provider._build_generate_content_config())
    assert provider.max_reference_images("models/gemini-2.5-flash-image") == 3
    assert not provider._uses_generate_content_api("models/imagen-4.0-generate-001")


def test_google_new_install_defaults_and_retired_models_keep_configured_gateway_aliases() -> None:
    config = module("domain.configuration.models").DrawpicConfig()
    assert config.google.models == ["gemini-nano-banana-2.1", "gemini-3-pro-image", "gemini-nano-banana-3"]
    assert not config.google.image_size and not config.google.aspect_ratio
    for name in config.google.models + ["gemini-3.1-flash-image", "gemini-2.5-flash-image"]:
        assert not gemini.GoogleImage.capability_error("models/" + name)
    for name in ("gemini-3.1-flash-image-preview", "gemini-3-pro-image-preview", "gemini-2.5-flash-image-preview"):
        assert "下线" in gemini.GoogleImage.capability_error("models/" + name)
        assert not gemini.GoogleImage.capability_error(name, "https://gateway.example/v1beta")


def test_all_new_google_defaults_send_text_and_seed_once_each(unused_tcp_port: int) -> None:
    async def run() -> None:
        sent: List[str] = []
        raw = image_bytes()

        async def handle(request: web.Request) -> web.Response:
            sent.append(request.path)
            assert request.method == "POST" and request.headers["x-goog-api-key"] == "fake-key"
            payload = await request.json()
            assert payload["contents"][0]["parts"] == [{"text": "sky\nNegative prompt: blur"}]
            config = payload["generationConfig"]
            assert "imageConfig" not in config and config["seed"] == 42
            assert config["responseModalities"] == ["TEXT", "IMAGE"]
            return web.json_response({"candidates": [{"finishReason": "STOP", "content": {"parts": [
                {"thought": True, "inlineData": {"mimeType": "image/png", "data": "ZmFrZQ=="}},
                {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(raw).decode("ascii")}},
            ]}}]})

        models = module("domain.configuration.models").DrawpicConfig().google.models
        async with server(handle, unused_tcp_port) as base:
            provider = gemini.GoogleImage("fake-key", base_url=base, negative_prompt="blur", seed=42)
            for model in models:
                assert await asyncio.to_thread(provider.generate_images, "sky", model) == [raw]
        assert sent == [f"/v1beta/models/{model}:generateContent" for model in models]

    asyncio.run(run())


@pytest.mark.parametrize("status", [200, 307, 400, 401, 403, 404, 408, 413, 422, 429, 500, 503])
def test_google_sdk_does_not_follow_redirects_or_repeat_a_rejected_submission(
    unused_tcp_port: int, status: int,
) -> None:
    async def run() -> None:
        sent: List[str] = []

        async def handle(request: web.Request) -> web.Response:
            sent.append(request.path)
            await request.read()
            if status == 307:
                return web.Response(status=status, headers={"Location": "/never-follow"})
            return web.json_response({
                "error": {"code": status, "message": "fake-key", "status": "UNKNOWN"},
            }, status=status)

        async with server(handle, unused_tcp_port) as base:
            provider = gemini.GoogleImage("fake-key", base_url=base)
            with pytest.raises(errors.ProviderError) as failure:
                await asyncio.to_thread(provider.generate_images, "sky", "gemini-nano-banana-2.1")
        assert "fake-key" not in str(failure.value)
        if status >= 400:
            assert failure.value.status == status
        assert sent == ["/v1beta/models/gemini-nano-banana-2.1:generateContent"]

    asyncio.run(run())


@pytest.mark.parametrize("code,details,rejected", [
    ("RESOURCE_EXHAUSTED", {"usageMetadata": {"totalTokenCount": 4096}}, False),
    ("INVALID_ARGUMENT", {"task_id": "known-task"}, False),
    ("INVALID_ARGUMENT", {"candidates": [{"finishReason": "STOP"}]}, False),
    ("IMAGE_SAFETY", {"usageMetadata": {"totalTokenCount": 1024}}, True),
])
def test_google_sdk_receipt_in_error_does_not_allow_resubmission(
    unused_tcp_port: int, code: str, details: Dict[str, Any], rejected: bool,
) -> None:
    async def run() -> None:
        calls: List[str] = []

        async def handle(request: web.Request) -> web.Response:
            calls.append(request.path)
            return web.json_response({
                "error": {"code": 429, "message": "fake-key", "status": code}, **details,
            }, status=429)

        async with server(handle, unused_tcp_port) as base:
            provider = gemini.GoogleImage("fake-key", base_url=base)
            with pytest.raises(errors.ProviderRequestError) as caught:
                await asyncio.to_thread(provider.generate_images, "morning", "gemini-nano-banana-3")
        assert calls == ["/v1beta/models/gemini-nano-banana-3:generateContent"]
        assert caught.value.rejected is rejected and caught.value.outcome_unknown is not rejected
        assert not caught.value.retryable and not caught.value.allow_fallback
        assert "fake-key" not in str(caught.value)

    asyncio.run(run())


@pytest.mark.parametrize("model", [
    "agnes-image-2.5-flash", "agnes-image-2.1-flash", "agnes-image-2.0-flash",
])
def test_agnes_pixel_size_does_not_conflict_with_ratio(model: str) -> None:
    def payload(size: str, extra_body: Dict[str, Any]) -> Dict[str, Any]:
        return agnes.build_agnes_payload(
            "blue sky", model, size=size, ratio="1:1", response_format="b64_json",
            extra_parameters={"extra_body": extra_body},
        )

    assert payload("1024 × 768", {}) == {
        "model": model, "prompt": "blue sky", "size": "1024x768", "return_base64": True,
    }
    assert payload("1024x768", {"extension": 7})["extra_body"] == {"extension": 7}
    if model == "agnes-image-2.0-flash":
        with pytest.raises(ValueError, match="像素尺寸"):
            payload("1K", {})
    else:
        body = payload("2k", {})
        assert body["size"] == "2K" and body["ratio"] == "1:1"
    for key in (
        "image", "images", "image[]", "prompt", "ratio", "return_base64", "stream",
        "Ｓｔｒｅａｍ", "responseFormat", "Response_Format", "extraBody",
    ):
        with pytest.raises(ValueError):
            payload("1024x768", {key: True})


@pytest.mark.parametrize("result_format", ["url", "b64_json"])
def test_agnes_every_default_uses_official_mode_specific_fields(unused_tcp_port: int, result_format: str) -> None:
    async def run() -> None:
        png = image_bytes()
        buffer = BytesIO()
        Image.new("RGB", (78, 96), "#bbccdd").save(buffer, "JPEG")
        jpeg = buffer.getvalue()
        output = BytesIO()
        Image.new("RGB", (96, 96), "#dcac89").save(output, "PNG")
        result = output.getvalue()
        data = base64.b64encode(result).decode("ascii")
        seen: List[Dict[str, Any]] = []
        downloads: List[str] = []

        async def handle(request: web.Request) -> web.Response:
            if request.method == "GET":
                assert not request.headers.get("Authorization")
                downloads.append(request.path)
                return web.Response(body=result, content_type="image/png")
            assert request.path == "/v1/images/generations" and request.method == "POST"
            assert request.content_type == "application/json" and request.headers["Authorization"] == "Bearer fake-key"
            seen.append(await request.json())
            row = {"url": url, "b64_json": None} if result_format == "url" else {"url": None, "b64_json": data}
            return web.json_response({"created": 1760000000, "data": [row]})

        settings = module("domain.configuration.models").DrawpicConfig().agnes
        assert settings.models == ["agnes-image-2.5-flash", "agnes-image-2.1-flash", "agnes-image-2.0-flash"]
        async with server(handle, unused_tcp_port) as base:
            url = base + "/result.png"
            provider = agnes.AgnesImage("fake-key", base_url=base, response_format=result_format)
            for model in settings.models:
                assert await provider.generate_images("sky", model) == [result]
                assert await provider.edit_images("sun", model, [jpeg, png]) == [result]
                basic = {"model": model, "size": settings.default_size}
                expected = {"extra_body": {"response_format": "url"}} if result_format == "url" else {"return_base64": True}
                assert seen[-2] == {**basic, "prompt": "sky", **expected}
                assert seen[-1] == {**basic, "prompt": "sun", "extra_body": {
                    "image": ["data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii"),
                              "data:image/png;base64," + base64.b64encode(png).decode("ascii")],
                    "response_format": result_format,
                }}
        assert len(seen) == 6
        assert downloads == (["/result.png"] * 6 if result_format == "url" else [])

    asyncio.run(run())


@pytest.mark.parametrize("status,body", [
    (200, {"success": False, "data": [{"url": "data:image/png;base64,AAAA"}]}),
    (200, {"data": [{"type": "reference", "b64_json": "QUFB"}]}),
    (200, {"data": [{"b64_json": "QUFB"}, {"b64_json": "!bad"}]}),
    (202, {"task_id": "abc"}),
    (429, {"error": {"code": "busy"}, "usage": {"image_count": 1}}),
    (500, {"error": {"code": "failed"}}),
])
def test_agnes_business_failure_and_receipts_never_submit_again(
    unused_tcp_port: int, status: int, body: Dict[str, Any],
) -> None:
    async def run() -> None:
        seen: List[str] = []

        async def handle(request: web.Request) -> web.Response:
            seen.append(request.path)
            await request.read()
            return web.json_response(body, status=status)

        async with server(handle, unused_tcp_port) as base:
            provider = agnes.AgnesImage("fake-key", base_url=base)
            with pytest.raises(errors.ProviderError) as caught:
                await provider.edit_images("sky", "agnes-image-2.5-flash", [image_bytes()])
        assert seen == ["/v1/images/generations"]
        assert not caught.value.retryable and not caught.value.allow_fallback

    asyncio.run(run())
