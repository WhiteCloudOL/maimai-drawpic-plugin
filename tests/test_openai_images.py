"""OpenAI Images、New API 和 RinkoAI 在本机临时 HTTP 服务上的协议回归。"""

from aiohttp import web
from io import BytesIO
from PIL import Image
from types import SimpleNamespace
from typing import Any, Dict, List
import asyncio
import base64
import pytest

from test_model_discovery import server
from test_references import image_bytes, module

openai = module("infrastructure.providers.openai")
config = module("domain.configuration.models")
routing = module("application.routing")
errors = module("domain.errors")


def test_openai_default_model_generates_and_edits_with_all_images(unused_tcp_port: int) -> None:
    async def run() -> None:
        raw = image_bytes()
        references = [image_bytes("#883010"), image_bytes("#112277")]
        paths: List[str] = []
        form: Dict[str, Any] = {}
        sources: List[bytes] = []
        settings = config.DrawpicConfig()
        model = settings.openai.models[0]
        assert model == config.OpenAICompatibleInstanceConfig().models == "gpt-image-2.6-flare"

        async def handle(request: web.Request) -> web.Response:
            paths.append(request.path)
            assert request.headers["Authorization"] == "Bearer fake-key"
            if request.path == "/v1/models":
                return web.json_response({"data": [{"id": model, "supported_endpoint_types": ["image-generation"]}]})
            if request.path == "/v1/images/generations":
                assert await request.json() == {
                    "model": model, "prompt": "a boat", "n": 1, "size": "1536x1024", "quality": "xhigh",
                }
            else:
                reader = await request.multipart()
                async for part in reader:
                    if part.filename:
                        assert part.name == "image[]"
                        sources.append(bytes(await part.read()))
                    else:
                        form[part.name] = await part.text()
            return web.json_response({"data": [{"url": "data:image/png;base64," + base64.b64encode(raw).decode()}]})

        async with server(handle, unused_tcp_port) as base:
            settings.openai.base_url = base
            settings.openai.api_key = "fake-key"
            settings.openai.model_size_overrides = [model + "=1536x1024"]
            settings.openai.quality = "xhigh"
            provider, kind = routing.ProviderRouter(settings).require_platform_for_model(model)
            assert kind == "openai"
            assert await provider.generate_images("a boat", model) == [raw]
            assert await provider.edit_images("red boat", model, references) == [raw]
        assert paths == ["/v1/models", "/v1/images/generations", "/v1/images/edits"]
        assert sources == references
        assert form == {"model": model, "prompt": "red boat", "n": "1", "size": "1536x1024", "quality": "xhigh"}

    asyncio.run(run())


def test_openai_automatic_edit_size_switch_only_after_explicit_rejection(unused_tcp_port: int) -> None:
    async def run() -> None:
        source = BytesIO()
        Image.new("RGB", (1536, 1024), "#00aacc").save(source, "JPEG")
        references = [source.getvalue(), image_bytes("#b46f62")]
        sizes: List[str] = []
        fields: List[List[bytes]] = []
        raw = image_bytes()

        async def handle(request: web.Request) -> web.Response:
            assert request.path == "/v1/images/edits"
            form = await request.post()
            sizes.append(form["size"])
            files = form.getall("image[]")
            assert [element.content_type for element in files] == ["image/jpeg", "image/png"]
            fields.append([element.file.read() for element in files])
            if len(sizes) == 1:
                return web.json_response({"error": {"code": "invalid_image_size", "param": "size"}}, status=400)
            return web.json_response({"data": [{"b64_json": base64.b64encode(raw).decode("ascii")}]})

        async with server(handle, unused_tcp_port) as base:
            provider = openai.OpenaiImage("fake-key", base_url=base)
            assert await provider.edit_images("dawn", "gpt-image-2.6-flare", references) == [raw]
        assert sizes == ["1536x1024", "1024x1024"] and fields == [references, references]

    asyncio.run(run())


@pytest.mark.parametrize("option,value", [
    ("complexity", "auto"), ("output_format", "svg"), ("moderation", "off"), ("background", "white"),
    ("size", "1K"), ("output_compression", 101), ("stream", True),
])
def test_official_openai_rejects_invalid_parameters(option: str, value: Any) -> None:
    provider = openai.OpenaiImage("fake-key", output_format="webp", extra_parameters={option: value})
    with pytest.raises(ValueError):
        provider._build_images_generation_payload("skies", "gpt-image-2.6-flare", 1)


def test_openai_official_edit_rejects_unsupported_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = openai.OpenaiImage("fake-key")
    source = BytesIO()
    Image.new("RGB", (32, 32), "#cc6633").save(source, "BMP")

    async def fail(*args, **kwargs) -> None:
        pytest.fail("the request should be rejected before transport")

    monkeypatch.setattr(provider, "_post_form", fail)
    for sources in ([source.getvalue()], [image_bytes()] * 17):
        with pytest.raises(ValueError):
            asyncio.run(provider._post_edit_form_with_fallback(
                url="https://example.invalid", model="gpt-image-2.6-flare", prompt="sea", image_bytes_list=sources, n=1,
            ))


def test_edit_sizes_always_satisfy_official_limits() -> None:
    edges = (1, 16, 256, 300, 799, 800, 810, 1024, 2048, 2881, 3839, 3840, 4096, 8192)
    for width in edges:
        for height in edges:
            result = openai.OpenaiImage._normalize_gpt_image_2_size((width, height))
            x, y = map(int, result.split("x"))
            assert x % 16 == y % 16 == 0 and max(x, y) <= 3840
            assert 655_360 <= x * y <= 8_294_400 and 1 / 3 <= x / y <= 3
            assert (x - y) * (width - height) >= 0


def test_official_gpt_images_validate_final_parameters_without_restricting_gateways() -> None:
    model = "gpt-image-2.6-flare"
    settings = {"model_size_overrides": {model: "3840x2160"}, "extra_parameters": {"size": "800x800"}}
    provider = openai.OpenaiImage("fake-key", quality="max", **settings)
    assert provider._build_images_generation_payload("sky", model, 1)["size"] == "3840x2160"
    assert provider._build_images_generation_payload("sky", model, 1, edit_size="auto")["size"] == "auto"
    with pytest.raises(ValueError, match="质量"):
        provider._build_images_generation_payload("sky", "gpt-image-2", 1)
    for invalid in ("800x800", "1000x1024", "4000x1024", "3008x3008", "3200x512"):
        provider = openai.OpenaiImage("fake-key", default_size=invalid)
        with pytest.raises(ValueError, match="总像素"):
            provider._build_images_generation_payload("sky", model, 1)
    gateway = openai.OpenaiImage("fake-key", base_url="https://gateway.example/v1", default_size="1:1", quality="HD")
    assert gateway._build_images_generation_payload("sky", model, 1)["size"] == "1:1"


def test_openai_shutdown_dates_only_affect_official_host_and_preserve_legacy_transparency() -> None:
    provider = openai.OpenaiImage("fake-key", background="transparent", output_format="webp")
    for model in ("gpt-image-1", "gpt-image-1.5", "chatgpt-image-latest", "dall-e-2", "dall-e-3"):
        with pytest.raises(ValueError, match="已下线"):
            asyncio.run(provider._resolve_request_modes(model, "draw"))
        assert not openai.openai_image_capability_error(model, "https://api.openai.com.gateway.example/v1")
    assert provider._build_images_generation_payload("sky", "gpt-image-2", 1)["background"] == "transparent"


@pytest.mark.parametrize("response,status", [
    ({"error": {"code": "content_filter", "param": "image", "message": "blocked"}}, 400),
    ({"error": {"type": "invalid_request_error", "param": "image", "message": "safety check failed"}}, 400),
    ({"error": {"code": "insufficient_quota", "param": "size", "message": "quota"}}, 422),
    ({"error": {"code": "unsupported_endpoint", "message": "图像未通过审核"}}, 400),
    ({"error": {"code": "invalid_parameter", "param": "image", "message": "图片字段涉及敏感内容"}}, 422),
    ({"error": {"code": "unknown_parameter", "param": "image"}, "data": [{"b64_json": "QQ=="}]}, 400),
    ({"error": {"code": "invalid_size", "param": "size"}, "usage": {"total_tokens": 42}}, 400),
    ({"error": {"code": "invalid_image_size", "param": "image", "message": "图片尺寸无效"}}, 400),
    ({"error": {"code": "invalid_parameter", "param": "size", "message": "配额耗尽"}}, 400),
    ({"error": {"code": "unsupported_endpoint", "message": "unknown result"}}, 200),
    ({"error": {"code": "server_busy", "message": "unknown result"}}, 200),
    ({"choices": [{"finish_reason": "content_filter", "message": {"content": "blocked"}}]}, 200),
    ({"data": [{"error": {"code": "invalid_image", "message": "fault"}}]}, 200),
    ({"data": [{"url": "data:image/png;base64,!!!"}]}, 200),
])
def test_no_repeated_submission_on_business_or_result_error(
    unused_tcp_port: int, response: Dict[str, Any], status: int,
) -> None:
    async def run() -> None:
        paths: List[str] = []

        async def handle(request: web.Request) -> web.Response:
            if request.method == "GET":
                return web.json_response({"data": []})
            paths.append(request.path)
            await request.read()
            return web.json_response(response, status=status)

        async with server(handle, unused_tcp_port) as base:
            provider = openai.OpenaiImage("fake-key", base_url=base, compatibility_mode="auto")
            with pytest.raises(errors.ProviderError) as failure:
                await provider.edit_images("rain", "custom-image", [image_bytes()])
            assert not failure.value.retryable
            if status == 200:
                assert not failure.value.allow_fallback
        assert paths == ["/v1/images/edits"]

    asyncio.run(run())


def test_gateway_images_without_choices_and_rinkoai_protected_fields() -> None:
    provider = openai.OpenaiImage("fake-key")
    raw = image_bytes()
    encoded = base64.b64encode(raw).decode()
    for response in (
        {"b64_json": encoded},
        {"image_url": {"url": "data:image/png;base64," + encoded}},
        {"output": [{"type": "image_generation_call", "status": "completed", "result": encoded}]},
    ):
        assert asyncio.run(provider._extract_images_auto(response)) == [raw]
    for response in (
        {"success": False, "b64_json": encoded},
        {"status": "incomplete", "data": [{"b64_json": encoded}]},
        {"data": [{"status": "failed", "b64_json": encoded}]},
        {"choices": [{"message": {"refusal": "blocked"}}], "data": [{"b64_json": encoded}]},
    ):
        with pytest.raises(errors.ProviderError) as failure:
            asyncio.run(provider._extract_images_auto(response))
        assert not failure.value.retryable and not failure.value.allow_fallback
    payload = openai.build_rinkoai_payload("sky", "nai-diffusion-4-5-full", 1, {"contents": [], "n": 4})
    assert "contents" not in payload and "n" not in payload


def test_rinkoai_transport_sends_one_prompt_and_refuses_source_images(
    unused_tcp_port: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        received = []
        encoded = base64.b64encode(image_bytes()).decode("ascii")
        model = "nai-diffusion-5-full"
        matches = openai.is_rinkoai_nai_model

        async def handle(request: web.Request) -> web.Response:
            assert request.headers["Authorization"] == "Bearer fake-key"
            received.append((request.method, request.path, await request.json()))
            return web.json_response({"choices": [{"message": {
                "role": "assistant", "content": f"![output](data:image/png;base64,{encoded})",
            }}]})

        async with server(handle, unused_tcp_port) as base:
            monkeypatch.setattr(
                openai, "is_rinkoai_nai_model",
                lambda host, selected: host == f"{base}/v1" and matches("https://api.rinko.ai/v1", selected),
            )
            provider = openai.OpenaiImage("fake-key", base, "auto", extra_parameters={
                "contents": [], "n": 5, "stream": True, "Model": "other", "image[]": "stale", "seed": 1,
            })
            assert await provider.generate_images("sunrise", model) == [image_bytes()]
            with pytest.raises(ValueError, match="RinkoAI"):
                await provider.edit_images("moon", model, [image_bytes()])
        assert received == [("POST", "/v1/chat/completions", {
            "model": model, "messages": [{"role": "user", "content": "sunrise"}], "stream": False, "seed": 1,
        })]

    asyncio.run(run())


def test_gateway_extra_fields_cannot_override_sources_or_result_budget() -> None:
    provider = openai.OpenaiImage(
        "fake-key", base_url="https://relay.invalid", response_format="url", extra_parameters={
            "image": "old", "images": ["old"], "Image[]": "old", "responseFormat": "b64_json",
            "response_format": "b64_json", "Ｎ": 99, "extra_body": {"model": "other", "image_url": "old", "seed": 1},
        },
    )
    assert provider._build_images_generation_payload("sun", "custom", 1) == {
        "model": "custom", "prompt": "sun", "n": 1, "size": "1024x1024", "response_format": "url",
        "extra_body": {"seed": 1},
    }
    provider.default_size = "8192x4096"
    with pytest.raises(ValueError, match="像素"):
        provider._build_images_generation_payload("sun", "custom", 1)


def test_openai_compatible_roots_and_agnes_key_are_never_misdirected() -> None:
    agnes = module("infrastructure.providers.agnes").AgnesImage("fake-key", base_url=" ")
    assert agnes.base_url == "https://apihub.agnes-ai.com/v1"
    for path, expected in (
        ("https://gateway.example/v1/images/generations", "https://gateway.example/v1"),
        ("https://gateway.example/v3/chat/completions", "https://gateway.example/v3"),
        ("https://generativelanguage.googleapis.com/v1beta/openai/", "https://generativelanguage.googleapis.com/v1beta/openai"),
    ):
        assert openai.OpenaiImage._normalize_base_url(path) == expected
    for invalid in ("https://user:password@relay.example/v1", "https://relay.example/v1?key=secret", "/"):
        with pytest.raises(ValueError):
            openai.OpenaiImage._normalize_base_url(invalid)
    assert openai.is_openai_host("https://eu.api.openai.com/v1")
    assert not openai.is_openai_host("https://notapi.openai.com/v1")


def test_incomplete_and_echoed_images_are_not_completed_results() -> None:
    provider = openai.OpenaiImage("fake-key")
    encoded = base64.b64encode(image_bytes()).decode("ascii")
    url = "data:image/png;base64," + encoded
    for payload in (
        {"status": "expired", "data": [{"b64_json": encoded}]},
        {"code": 401, "data": [{"b64_json": encoded}]},
        {"choices": [{"message": {"role": "user", "content": url}}]},
        {"choices": [{"finish_reason": "length", "message": {"content": url}}]},
        {"data": [{"type": "preview", "url": url}]},
        {"role": "user", "data": [{"b64_json": encoded}]},
        {"output": [{"type": "input_image", "image_url": url}]},
        {"output": [{"type": "image_generation_call", "status": "failed", "result": encoded}]},
        {"output": [{"type": "message", "content": [{"type": "input_image", "url": url}]}]},
        {"type": "image_generation.partial_image", "b64_json": encoded},
    ):
        with pytest.raises(errors.ProviderError) as failure:
            asyncio.run(provider._extract_images_auto(payload))
        assert not failure.value.allow_fallback and not failure.value.retryable
    response = {"data": [{"type": "preview", "url": url}, {"b64_json": encoded}]}
    assert asyncio.run(provider._extract_images_auto(response)) == [image_bytes()]


@pytest.mark.parametrize("status,body,unknown", [
    (200, {"task_id": "job-1", "status": "queued", "image_url": "https://not-a-result.invalid"}, True),
    (200, {"id": "job-1", "status": "running"}, True),
    (200, {"task_id": "job-1"}, True),
    (200, {"data": {"taskId": "job-2", "status": "pending"}}, True),
    (200, {"code": 202, "data": {"taskId": "job-3"}}, True),
    (200, {"status": "cancelled"}, False),
    (200, "{", False),
    (200, "", False),
    (202, {"id": "job-1"}, True),
    (202, {"task_id": "job-1", "error": {"code": "content_filter"}}, False),
    (202, "", True),
    (400, {"error": {"code": "unsupported_endpoint"}, "task_id": "job-1"}, True),
    (400, {"error": {"code": "unsupported_endpoint"}, "data": {"jobId": "job-2"}}, True),
    (400, {"error": {"code": "unsupported_endpoint"}, "usage": {"image_count": 2}}, True),
    (429, {"error": {"code": "rate_limit"}, "usage": {"total_tokens": 113}}, True),
    (400, {"error": {"code": "content_filter"}, "usage": {"total_tokens": 17}}, False),
    (400, {"error": {"code": "unsupported_endpoint", "message": "任务已提交，请在记录中查看"}}, True),
    (401, {"error": {"code": "invalid_api_key"}}, False),
    (403, {"error": {"code": "permission_denied"}}, False),
    (404, "Not Found", False),
    (413, "Payload Too Large", False),
    (422, {"error": {"code": "invalid_model"}}, False),
    (429, {"error": {"code": "insufficient_quota"}}, False),
    (500, "Server error", True),
    (504, {"error": {"code": "task_timeout"}}, True),
])
def test_generation_only_runs_once_across_unconfirmed_responses_and_http_errors(
    unused_tcp_port: int, status: int, body: Any, unknown: bool,
) -> None:
    async def run() -> None:
        paths: List[str] = []

        async def handle(request: web.Request) -> web.Response:
            paths.append(request.path)
            assert request.headers["Authorization"] == "Bearer test-token"
            if request.method == "GET":
                return web.json_response({"data": []})
            assert request.method == "POST" and request.content_type == "application/json"
            await request.read()
            if isinstance(body, str):
                return web.Response(status=status, text=body)
            return web.json_response(body, status=status)

        async with server(handle, unused_tcp_port) as base:
            provider = openai.OpenaiImage("test-token", base, "auto")
            with pytest.raises(errors.ProviderError) as failure:
                await provider.generate_images("birds", "gateway-image")
        assert paths == ["/v1/models", "/v1/images/generations"]
        assert failure.value.outcome_unknown is unknown
        if isinstance(body, dict) and body.get("error", {}).get("code") == "content_filter":
            assert failure.value.rejected
        if unknown or status < 300:
            assert not failure.value.retryable and not failure.value.allow_fallback

    asyncio.run(run())


def test_compatibility_probe_preserves_source_order_and_caches_edit_endpoint_only(unused_tcp_port: int) -> None:
    async def run() -> None:
        png = image_bytes()
        other = BytesIO()
        Image.new("RGB", (140, 80), "#368597").save(other, "JPEG")
        jpeg = other.getvalue()
        sources = [jpeg, png]
        paths: List[str] = []
        encoded = base64.b64encode(png).decode("ascii")

        async def handle(request: web.Request) -> web.Response:
            paths.append(request.path)
            assert request.headers["Authorization"] == "Bearer test-token"
            if request.path == "/v1/models":
                return web.json_response({"data": [{"id": "image-draw", "supported_endpoint_types": [
                    "OpenAI", "image-generation",
                ]}]})
            if request.path == "/v1/images/edits":
                parts = await request.multipart()
                uploaded: List[bytes] = []
                async for part in parts:
                    if part.filename:
                        assert part.name == "image[]"
                        uploaded.append(bytes(await part.read()))
                assert uploaded == sources
                return web.json_response({"error": {"code": "unsupported_endpoint"}}, status=405)
            if request.path == "/v1/chat/completions":
                body = await request.json()
                assert "contents" not in body and body["stream"] is False
                parts = body["messages"][0]["content"]
                assert parts[0] == {"type": "text", "text": "combine"}
                assert [p["image_url"]["url"] for p in parts[1:]] == [
                    "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii"),
                    "data:image/png;base64," + encoded,
                ]
                return web.json_response({"choices": [{"message": {"role": "assistant", "images": [
                    {"image_url": {"url": "data:image/png;base64," + encoded}},
                ]}}]})
            assert request.path == "/v1/images/generations"
            assert (await request.json())["prompt"] == "sky"
            return web.json_response({"data": [{"b64_json": encoded}]}, status=201)

        async with server(handle, unused_tcp_port) as base:
            provider = openai.OpenaiImage("test-token", base, "auto")
            for _ in range(2):
                assert await provider.edit_images("combine", "image-draw", sources) == [png]
            assert await provider.generate_images("sky", "image-draw") == [png]
        assert paths == ["/v1/models", "/v1/images/edits", "/v1/chat/completions",
                         "/v1/chat/completions", "/v1/images/generations"]

    asyncio.run(run())


def test_endpoint_list_is_shared_only_by_models_in_one_instance(
    unused_tcp_port: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实规划会传入已经合并的反向词。并发任务应共用本实例的免费模型目录。"""
    async def run() -> None:
        clock = 100.0
        probes: List[str] = []
        generated: List[str] = []
        raw = image_bytes()
        monkeypatch.setattr(openai, "time", SimpleNamespace(monotonic=lambda: clock))

        async def handle(request: web.Request) -> web.Response:
            if request.path == "/v1/models":
                probes.append(request.headers["Authorization"])
                await asyncio.sleep(0)
                return web.json_response({"data": [
                    {"id": name, "supported_endpoint_types": ["image-generation"]}
                    for name in ("one-image", "two-image")
                ]})
            assert request.path == "/v1/images/generations"
            generated.append((await request.json())["prompt"])
            return web.json_response({"data": [{"b64_json": base64.b64encode(raw).decode()}]})

        async with server(handle, unused_tcp_port) as base:
            settings = config.DrawpicConfig()
            settings.openai.enabled = False
            settings.openai.instances = [
                config.OpenAICompatibleInstanceConfig(
                    name=account, api_key=account, base_url=base, default_openai_compatibility_mode="auto",
                    models=f"{account}-a=one-image,{account}-b=two-image",
                )
                for account in ("alpha", "beta")
            ]
            router = routing.ProviderRouter(settings)

            async def draw(model: str, prompt: str) -> None:
                provider, _ = router.require_platform_for_model(model, "auto", prepared_negative_prompt="")
                assert await provider.generate_images(prompt, model) == [raw]

            await asyncio.gather(draw("alpha-a", "sun"), draw("alpha-b", "rain"), draw("alpha-a", "wind"))
            await draw("beta-a", "snow")
            clock += 299
            await draw("alpha-b", "sand")
            assert probes == ["Bearer alpha", "Bearer beta"]
            clock += 2
            await draw("alpha-a", "cloud")
            router = routing.ProviderRouter(settings)
            await draw("alpha-a", "moon")
            assert probes == ["Bearer alpha", "Bearer beta", "Bearer alpha", "Bearer alpha"]
            assert sorted(generated) == sorted(["sun", "rain", "wind", "snow", "sand", "cloud", "moon"])

    asyncio.run(run())


def test_cancelled_endpoint_probe_releases_waiters_without_caching_an_empty_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        entered = asyncio.Event()
        probes = 0

        async def fetch(_provider: Any) -> Dict[str, List[str]]:
            nonlocal probes
            probes += 1
            if probes == 1:
                entered.set()
                await asyncio.Event().wait()
            return {"one-image": ["image-generation"]}

        monkeypatch.setattr(openai.OpenaiImage, "_fetch_model_endpoint_types", fetch)
        settings = config.DrawpicConfig()
        settings.openai.base_url = "https://gateway.example/v1"
        settings.openai.models = ["one-image"]
        settings.openai.api_key = "test"
        router = routing.ProviderRouter(settings)

        async def resolve() -> List[str]:
            provider, _ = router.require_platform_for_model("one-image", "auto", prepared_negative_prompt="")
            return await provider.provider._resolve_request_modes("one-image", "draw")

        async with asyncio.timeout(3):
            first = asyncio.create_task(resolve())
            await entered.wait()
            second = asyncio.create_task(resolve())
            await asyncio.sleep(0)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert (await second)[0] == (await resolve())[0] == "images_api"
            assert probes == 2

    asyncio.run(run())
