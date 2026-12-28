"""通过回环服务检验五个平台的真实 HTTP 编码与付费提交边界。"""

from aiohttp import ClientSession, web
from io import BytesIO
from PIL import Image
from typing import Any, Dict, List, Tuple
import asyncio
import base64
import json
import pytest

from test_model_discovery import server
from test_references import image_bytes, module
from test_workspace import DrawpicConfig

requests = module("infrastructure.providers.requests")
errors = module("domain.errors")
TaskRequestError = module("domain.task_errors").TaskRequestError
ProviderRouter = module("application.routing").ProviderRouter
PLATFORMS = [
    ("aliyun", "qwen-image-3.0-pro"),
    ("siliconflow", "Kwai-Kolors/Kolors"),
    ("volcengine", "doubao-seedream-5-0-flash-260915"),
    ("zhipu", "glm-image"),
    ("minimax", "MiniMax-H3-Image"),
]


@pytest.mark.parametrize(("kind", "model"), [
    ("aliyun", "qwen-image-max"),
    ("volcengine", "doubao-seedream-5-0-lite-260128"),
    ("siliconflow", "stabilityai/stable-diffusion-3-5-large"),
])
def test_retired_public_models_are_preserved_and_stopped_before_transmission(
    monkeypatch: pytest.MonkeyPatch, kind: str, model: str,
) -> None:
    async def no_network(*args: Any, **kwargs: Any) -> None:
        pytest.fail("已下线型号不得发起请求")

    monkeypatch.setattr(ClientSession, "_request", no_network)
    config = DrawpicConfig()
    platform = getattr(config, kind)
    platform.api_key = "test-key"
    platform.models = [model]
    router = ProviderRouter(config)
    for operation in ("draw", "edit_image"):
        capability = router.evaluate_model_task_capability(model, operation)
        assert not capability.allowed and "下线" in capability.reason
    provider = getattr(router, f"create_{kind}_provider")()
    with pytest.raises(ValueError, match="下线"):
        asyncio.run(provider.generate_images("海边", model))
    assert platform.models == [model]


def _make_local_provider(
    monkeypatch: pytest.MonkeyPatch, base: str, kind: str, model: str, *, plan: bool = False,
) -> Any:
    """只允许回环测试服务，客户端重定向和下载也不能离开测试端口。"""

    original = ClientSession._request

    async def local_only(client: ClientSession, method: str, url: Any, **kwargs: Any) -> Any:
        assert str(url).startswith(base + "/"), "禁止将测试请求发送到外部"
        assert kwargs.get("allow_redirects") is False
        return await original(client, method, url, **kwargs)

    monkeypatch.setattr(ClientSession, "_request", local_only)
    config = DrawpicConfig()
    config.general.skip_image_url_ip_check = True
    config.aliyun.base_url = base + "/api/v1"
    config.volcengine.base_url = base + ("/api/plan/v3" if plan else "/api/v3")
    config.minimax.base_url = base + "/v1"
    platform = getattr(config, kind)
    platform.api_key = "test-key"
    platform.models = [model]
    provider = getattr(ProviderRouter(config), f"create_{kind}_provider")()
    if kind in ("siliconflow", "zhipu"):
        monkeypatch.setattr(provider, "_BASE_URL", base)
    return provider


def _source_image(index: int) -> Tuple[bytes, str]:
    """用颜色和格式不同的内存图片验证次序、MIME 和实际传输字节。"""

    fmt = "JPEG" if index % 2 else "PNG"
    buffer = BytesIO()
    with Image.new("RGB", (384, 384), (index * 42, 91, 140)) as source:
        source.save(buffer, format=fmt)
    raw = buffer.getvalue()
    return raw, f"data:image/{fmt.lower()};base64," + base64.b64encode(raw).decode("ascii")


@pytest.mark.parametrize(("kind", "model", "endpoint", "count"), [
    ("aliyun", "qwen-image-3.0", "/api/v1/services/aigc/multimodal-generation/generation", 2),
    ("aliyun", "qwen-image-3.0-pro", "/api/v1/services/aigc/multimodal-generation/generation", 0),
    ("aliyun", "qwen-image-2.1-pro", "/api/v1/services/aigc/multimodal-generation/generation", 4),
    ("aliyun", "qwen-image-2.0-pro", "/api/v1/services/aigc/multimodal-generation/generation", 1),
    ("aliyun", "z-image-turbo", "/api/v1/services/aigc/multimodal-generation/generation", 0),
    ("aliyun", "kling/kling-v4-image-generation", "/api/v1/services/aigc/image-generation/generation", 2),
    ("aliyun", "vidu/vidu-i2.5-fos_reference2image", "/api/v1/services/aigc/image-generation/generation", 2),
    ("siliconflow", "Kwai-Kolors/Kolors", "/v1/images/generations", 0),
    ("siliconflow", "Qwen/Qwen-Image-Edit-2509", "/v1/images/generations", 3),
    ("siliconflow", "OpenMOSS-Team/MOSS-Image", "/v1/images/generations", 0),
    ("volcengine", "doubao-seedream-5-0-flash-260915", "/api/v3/images/generations", 2),
    ("volcengine", "doubao-seedream-4-0-260415", "/api/v3/images/generations", 0),
    ("volcengine", "doubao-seedream-5-5-261028", "/api/v3/images/generations", 1),
    ("volcengine", "doubao-seedream-5.0-pro", "/api/plan/v3/images/generations", 2),
    ("volcengine", "doubao-seedream-5.5", "/api/plan/v3/images/generations", 0),
    ("zhipu", "glm-image", "/api/paas/v4/images/generations", 0),
    ("zhipu", "cogview-4", "/api/paas/v4/images/generations", 0),
    ("minimax", "MiniMax-H3-Image", "/v1/images/edits", 2),
    ("minimax", "MiniMax-H3-Image-Highspeed", "/v1/images/generations", 0),
    ("minimax", "image-01", "/v1/image_generation", 1),
    ("minimax", "image-01-live", "/v1/image_generation", 0),
])
def test_platform_submission_and_download(
    unused_tcp_port: int, monkeypatch: pytest.MonkeyPatch, kind: str, model: str, endpoint: str, count: int,
) -> None:
    async def run() -> None:
        raw = image_bytes()
        sources = [_source_image(i) for i in range(count)]
        source_data = [item[0] for item in sources]
        inline = [item[1] for item in sources]
        assert raw not in source_data and len(set(source_data)) == count
        source_urls = [f"https://example.invalid/source-{i}.png" for i in range(count)]
        is_async = kind == "aliyun" and model.startswith(("kling/", "vidu/"))
        sent: List[Dict[str, Any]] = []
        visits: List[str] = []

        async def handle(request: web.Request) -> web.Response:
            visits.append(request.path)
            if request.path == "/result.png":
                assert "Authorization" not in request.headers
                return web.Response(body=raw, content_type="image/png")
            assert request.headers["Authorization"] == "Bearer test-key"
            if request.method == "POST":
                assert request.path == endpoint and request.content_type == "application/json"
                wire = await request.read()
                assert len(wire) == request.content_length and b"test-key" not in wire
                sent.append(json.loads(wire.decode("utf-8")))
                if is_async:
                    assert request.headers["X-DashScope-Async"] == "enable"
                    return web.json_response({"output": {"task_id": "test-task", "task_status": "PENDING"}})
            else:
                assert is_async and request.path == "/api/v1/tasks/test-task"
            url = base + "/result.png"
            if kind == "aliyun":
                choice = {"message": {"role": "assistant", "content": [{"image": url}]}}
                return web.json_response({
                    "output": {"task_status": "SUCCEEDED", "choices": [choice]},
                    "usage": {"input_image_count": count, "output_image_count": 1},
                })
            if kind == "minimax" and model.startswith("image-01"):
                return web.json_response({"data": {"image_urls": [url]}, "base_resp": {"status_code": 0}})
            return web.json_response({"images" if kind == "siliconflow" else "data": [{"url": url}]})

        def disabled() -> None:
            raise TaskRequestError("SOURCE_DISABLED", "参考来源已关闭")

        def cancelled() -> None:
            raise asyncio.CancelledError()

        async with server(handle, unused_tcp_port) as base:
            provider = _make_local_provider(monkeypatch, base, kind, model, plan="/plan/" in endpoint)

            async def submit() -> List[bytes]:
                if is_async:
                    return await provider.edit_images_with_urls("海边", model, source_data, source_urls)
                if count:
                    return await provider.edit_images("海边", model, source_data)
                return await provider.generate_images("海边", model)

            with requests.submission_scope(disabled, 20), pytest.raises(TaskRequestError, match="参考来源已关闭"):
                await submit()
            with requests.submission_scope(None, 0), pytest.raises(TaskRequestError, match="准备图片参数已超时"):
                await submit()
            with requests.submission_scope(cancelled, 20), pytest.raises(asyncio.CancelledError):
                await submit()
            assert not visits
            checks: List[bool] = []
            with requests.submission_scope(lambda: checks.append(True), 20):
                assert await submit() == [raw]
            assert checks == [True]
        assert visits == [endpoint] + (["/api/v1/tasks/test-task"] if is_async else []) + ["/result.png"]
        assert len(sent) == 1 and sent[0]["model"] == model
        body = sent[0]
        if kind == "aliyun":
            content = body["input"]["messages"][0]["content"]
            assert [part["text"] for part in content if "text" in part] == ["海边"]
            assert [part["image"] for part in content if "image" in part] == (source_urls if is_async else inline)
            assert body["input"]["messages"][0]["role"] == "user"
            assert content[0 if is_async else -1] == {"text": "海边"}
            if model.startswith("qwen-image-3.0"):
                assert body["parameters"] == {
                    "size": "2048*2048", "watermark": False, "n": 1, "seed": 0,
                    "prompt_extend": True, "prompt_extend_mode": "direct", "enable_thinking": True,
                }
            return
        assert body["prompt"] == "海边"
        if kind == "siliconflow" and count:
            assert body["images"] == [{"url": image} for image in inline] and "image_size" not in body
        elif kind == "volcengine" and count:
            assert body["image"] == (inline[0] if count == 1 else inline)
        elif kind == "minimax" and count:
            if model == "image-01":
                assert body["subject_reference"] == [{"type": "character", "image_file": inline[0]}]
            else:
                assert body["images"] == [{"image_url": image} for image in inline]
        else:
            assert not {"image", "images", "subject_reference"} & body.keys()
        if kind == "volcengine":
            assert body["size"] == "2K" and body["response_format"] == "url" and not body["watermark"]
            assert not {"tools", "seed", "guidance_scale", "stream", "n"} & body.keys()
        elif kind == "siliconflow":
            assert body["num_inference_steps"] == 20 and "batch_size" not in body
            if not count:
                assert body["image_size"] == "1024x1024"
        elif kind == "zhipu":
            assert body == {"prompt": "海边", "model": model, "size": "1280x1280", "watermark_enabled": True}
        elif model.startswith("MiniMax-H3"):
            assert body["size"] == "auto" and body["output_format"] == "jpeg"
            assert body["n"] == 1 and body["response_format"] == "url" and body["output_compression"] == 95
            assert ("disable_prompt_enhanced" in body) == (count == 0)

    asyncio.run(run())


@pytest.mark.parametrize(("kind", "model"), PLATFORMS)
@pytest.mark.parametrize("status", [400, 401, 403, 404, 408, 409, 413, 422, 425, 429, 500, 502, 503, 504])
def test_platform_error_status_and_no_blind_resubmission(
    unused_tcp_port: int, monkeypatch: pytest.MonkeyPatch, kind: str, model: str, status: int,
) -> None:
    async def run() -> None:
        calls: List[str] = []

        async def handle(request: web.Request) -> web.Response:
            calls.append(request.method)
            if status == 413:
                return web.Response(status=status, content_type="text/html", text="<h1>413</h1>")
            message = "Bearer test-key https://example.invalid/path?token=private-signature"
            code = "service_unavailable" if status >= 500 else "invalid_input"
            if status == 429:
                code = "1302" if kind == "zhipu" else "rate_limit_exceeded"
            detail = {"code": code, "message": message}
            body = detail if kind in ("aliyun", "siliconflow") else {"error": detail}
            return web.json_response(body, status=status)

        async with server(handle, unused_tcp_port) as base:
            provider = _make_local_provider(monkeypatch, base, kind, model)
            with pytest.raises(errors.ProviderRequestError) as caught:
                await provider.generate_images("海边", model)
        failure = caught.value
        assert calls == ["POST"] and failure.status == status
        assert "test-key" not in str(failure) and "private-signature" not in str(failure)
        assert failure.retryable == (status == 429)
        if status in (408, 409, 425) or status >= 500:
            assert failure.outcome_unknown and not failure.allow_fallback

    asyncio.run(run())


@pytest.mark.parametrize(("kind", "model"), PLATFORMS)
@pytest.mark.parametrize("receipt", ["task_id", "usage", "result"])
def test_platform_throttle_with_acceptance_evidence_is_not_retried(
    unused_tcp_port: int, monkeypatch: pytest.MonkeyPatch, kind: str, model: str, receipt: str,
) -> None:
    async def run() -> None:
        calls: List[str] = []

        async def handle(request: web.Request) -> web.Response:
            calls.append(request.method)
            body: Dict[str, Any] = {"error": {"code": "rate_limit_exceeded", "message": "限流"}}
            if receipt == "task_id":
                body["task_id"] = "paid-job"
            elif receipt == "usage":
                body["usage"] = {"generated_images": 1}
            elif kind == "aliyun":
                body["output"] = {"choices": [{"message": {"content": [{"image": base + "/result.png"}]}}]}
            else:
                body["images" if kind == "siliconflow" else "data"] = [{"url": base + "/result.png"}]
            return web.json_response(body, status=429)

        async with server(handle, unused_tcp_port) as base:
            provider = _make_local_provider(monkeypatch, base, kind, model)
            with pytest.raises(errors.ProviderError) as caught:
                await provider.generate_images("海边", model)
        failure = caught.value
        assert calls == ["POST"] and not failure.allow_fallback and not failure.retryable
        assert failure.outcome_unknown and not failure.rejected

    asyncio.run(run())


@pytest.mark.parametrize(("kind", "model"), PLATFORMS)
@pytest.mark.parametrize("shape", ["empty", "non_json", "null", "list", "missing", "invalid_base64", "rejected", "mixed"])
def test_platform_200_invalid_or_rejected_never_redraws(
    unused_tcp_port: int, monkeypatch: pytest.MonkeyPatch, kind: str, model: str, shape: str,
) -> None:
    async def run() -> None:
        calls: List[str] = []

        async def handle(request: web.Request) -> web.Response:
            calls.append(request.method)
            if shape == "empty":
                return web.Response(body=b"")
            if shape == "non_json":
                return web.Response(body=b"{not-a-json-response")
            if shape == "null":
                return web.json_response(None)
            if shape == "list":
                return web.json_response([])
            if shape == "missing":
                return web.json_response({"input": {"prompt": "private-image-prompt"}})
            if shape == "invalid_base64":
                value = "QUJD!RA=="
                if kind == "aliyun":
                    item = {"image": "data:image/png;base64," + value}
                    return web.json_response({"output": {"choices": [{"message": {"content": [item]}}]}})
                return web.json_response({"images" if kind == "siliconflow" else "data": [{"b64_json": value}]})
            code = {
                "aliyun": "DataInspectionFailed", "siliconflow": "content_filter",
                "volcengine": "OutputImageSensitiveContentDetected", "zhipu": "1301", "minimax": "1027",
            }[kind] if shape == "rejected" else "server_busy"
            body: Dict[str, Any] = {"error": {"code": code, "message": "fixture"}}
            if kind in ("aliyun", "siliconflow"):
                body = body["error"]
            if shape == "mixed":
                url = base + "/should-not-download.png"
                body.update({
                    "data": [{"url": url}], "images": [{"url": url}],
                    "output": {"choices": [{"message": {"content": [{"image": url}]}}]},
                    "prompt": "private-image-prompt",
                })
            return web.json_response(body)

        async with server(handle, unused_tcp_port) as base:
            provider = _make_local_provider(monkeypatch, base, kind, model)
            with pytest.raises(errors.ProviderError) as caught:
                await provider.generate_images("海边", model)
        failure = caught.value
        assert calls == ["POST"] and not failure.allow_fallback and not failure.retryable
        assert failure.rejected == (shape == "rejected")
        assert "private-image-prompt" not in str(failure)

    asyncio.run(run())


@pytest.mark.parametrize(("kind", "model"), [PLATFORMS[0], PLATFORMS[2], PLATFORMS[4]])
def test_zero_generated_count_cannot_deliver_a_placeholder(
    unused_tcp_port: int, monkeypatch: pytest.MonkeyPatch, kind: str, model: str,
) -> None:
    async def run() -> None:
        calls: List[str] = []

        async def handle(request: web.Request) -> web.Response:
            calls.append(request.method)
            url = base + "/placeholder.png"
            if kind == "aliyun":
                return web.json_response({
                    "usage": {"output_image_count": 0},
                    "output": {"choices": [{"message": {"content": [{"image": url}]}}]},
                })
            return web.json_response({"usage": {"generated_images": 0}, "data": [{"url": url}]})

        async with server(handle, unused_tcp_port) as base:
            provider = _make_local_provider(monkeypatch, base, kind, model)
            with pytest.raises(errors.ProviderResultError, match="0 张"):
                await provider.generate_images("海边", model)
        assert calls == ["POST"]

    asyncio.run(run())


@pytest.mark.parametrize("model", [
    "doubao-seedream-5-5-261028", "doubao-seedream-5-0-flash-260915", "doubao-seedream-5.0-pro",
])
def test_volcengine_receipt_reports_fewer_inputs_than_sent(
    unused_tcp_port: int, monkeypatch: pytest.MonkeyPatch, model: str,
) -> None:
    async def run() -> None:
        calls: List[str] = []

        async def handle(request: web.Request) -> web.Response:
            calls.append(request.method)
            payload = await request.json()
            assert len(payload["image"]) == 2
            return web.json_response({"usage": {"input_images": 1}, "data": [{"url": base + "/result.png"}]})

        async with server(handle, unused_tcp_port) as base:
            provider = _make_local_provider(monkeypatch, base, "volcengine", model, plan="." in model)
            with pytest.raises(errors.ProviderResultError, match="参考图数量") as caught:
                await provider.edit_images("海边", model, [_source_image(i)[0] for i in range(2)])
        assert calls == ["POST"] and not caught.value.allow_fallback and not caught.value.retryable

    asyncio.run(run())


@pytest.mark.parametrize(("kind", "model"), PLATFORMS)
def test_platform_discards_preview_and_does_not_download_same_result_twice(
    unused_tcp_port: int, monkeypatch: pytest.MonkeyPatch, kind: str, model: str,
) -> None:
    async def run() -> None:
        calls: List[str] = []
        raw = image_bytes()

        async def handle(request: web.Request) -> web.Response:
            calls.append(request.method)
            if request.method == "GET":
                assert request.path == "/result.png" and "Authorization" not in request.headers
                return web.Response(body=raw, content_type="image/png")
            key = "image" if kind == "aliyun" else "url"
            items = [
                {"type": "preview", key: base + "/preview.png"},
                {"type": "input_image", key: base + "/input.png"},
                {key: base + "/result.png"}, {key: base + "/result.png"},
            ]
            if kind == "aliyun":
                return web.json_response({"output": {"choices": [{"message": {"content": items}}]}})
            return web.json_response({"images" if kind == "siliconflow" else "data": items})

        async with server(handle, unused_tcp_port) as base:
            provider = _make_local_provider(monkeypatch, base, kind, model)
            assert await provider.generate_images("海边", model) == [raw]
        assert calls == ["POST", "GET"]

    asyncio.run(run())


@pytest.mark.parametrize("scenario", [
    "busy_200", "busy_429", "wrong_id", "rejected_after_success", "http_500", "malformed",
    "FAILED", "CANCELED", "CANCELLED", "UNKNOWN", "EXPIRED", "UNRECOGNIZED",
])
def test_aliyun_accepted_id_survives_ambiguous_reply(
    unused_tcp_port: int, monkeypatch: pytest.MonkeyPatch, scenario: str,
) -> None:
    async def run() -> None:
        calls: List[str] = []
        task_id = "job-123"
        model = "kling/kling-v4-image-generation"

        async def handle(request: web.Request) -> web.Response:
            calls.append(request.method)
            output = {"task_id": task_id, "task_status": "PENDING"}
            if request.method == "POST":
                if scenario.startswith("busy_"):
                    return web.json_response({"output": output, "code": "server_busy"}, status=int(scenario[5:]))
                return web.json_response({"output": output})
            assert request.path == "/api/v1/tasks/" + task_id
            if scenario == "wrong_id":
                output.update(task_id="other-job", task_status="SUCCEEDED")
            elif scenario == "rejected_after_success":
                output.update(task_status="SUCCEEDED", code="DataInspectionFailed")
            elif scenario == "malformed":
                return web.Response(body=b"invalid")
            elif scenario == "http_500":
                return web.json_response({"code": "service_unavailable"}, status=500)
            else:
                output["task_status"] = scenario
            return web.json_response({"output": output})

        async with server(handle, unused_tcp_port) as base:
            provider = _make_local_provider(monkeypatch, base, "aliyun", model)
            with pytest.raises(errors.ProviderError) as caught:
                await provider.generate_images("海边", model)
        failure = caught.value
        assert failure.remote_task_id == task_id
        assert failure.rejected == (scenario == "rejected_after_success")
        assert not failure.allow_fallback and not failure.retryable
        assert calls == (["POST"] if scenario.startswith("busy_") else ["POST", "GET"])

    asyncio.run(run())


def test_aliyun_cancel_while_waiting_stops_only_the_poll(
    unused_tcp_port: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        calls: List[str] = []
        polling = asyncio.Event()
        model = "kling/kling-v4-image-generation"

        async def handle(request: web.Request) -> web.Response:
            calls.append(request.method)
            if request.method == "GET":
                polling.set()
            return web.json_response({"output": {"task_id": "job-123", "task_status": "RUNNING"}})

        async with server(handle, unused_tcp_port) as base:
            provider = _make_local_provider(monkeypatch, base, "aliyun", model)
            task = asyncio.create_task(provider.generate_images("海边", model))
            await asyncio.wait_for(polling.wait(), timeout=3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert calls == ["POST", "GET"]

    asyncio.run(run())


@pytest.mark.parametrize("model", ["kling/kling-v4-image-generation", "qwen-image-3.0-pro"])
@pytest.mark.parametrize("mode", ["zero_inputs", "wrong_inputs", "mixed", "echo_only"])
def test_aliyun_reference_receipt_and_remote_echo(
    unused_tcp_port: int, monkeypatch: pytest.MonkeyPatch, model: str, mode: str,
) -> None:
    async def run() -> None:
        calls: List[str] = []
        is_async = model.startswith("kling/")
        raw = image_bytes()
        source = _source_image(0)[0]

        async def handle(request: web.Request) -> web.Response:
            calls.append(request.path)
            if request.path == "/output.png":
                return web.Response(body=raw, content_type="image/png")
            if request.method == "POST":
                body = await request.json()
                content = body["input"]["messages"][0]["content"]
                assert [part["image"] for part in content if "image" in part] == [url]
                if is_async:
                    return web.json_response({"output": {"task_id": "reference-test"}})
            else:
                assert is_async and request.path == "/api/v1/tasks/reference-test"
            received = {"zero_inputs": 0, "wrong_inputs": 2}.get(mode, "1")
            content = [{"image": url + "#fragment"}]
            if mode != "echo_only":
                content.append({"image": base + "/output.png"})
            return web.json_response({
                "output": {"task_status": "SUCCEEDED", "choices": [
                    {"message": {"role": "user", "content": [{"image": base + "/user.png"}]}},
                    {"message": {"role": "assistant", "content": content}},
                ]},
                "usage": {"input_image_count": received}, "request_id": "reference-receipt",
            })

        async with server(handle, unused_tcp_port) as base:
            url = base + "/source.png?signature=private-signature"
            provider = _make_local_provider(monkeypatch, base, "aliyun", model)
            provider.image_input_mode = "url"
            operation = provider.edit_images_with_urls("画海边", model, [source], [url])
            if mode == "mixed":
                assert await operation == [raw]
            else:
                with pytest.raises(errors.ProviderResultError) as caught:
                    await operation
                assert not caught.value.retryable and not caught.value.allow_fallback
                assert "private-signature" not in str(caught.value)
                if mode != "echo_only":
                    assert "参考图数量" in str(caught.value)
                if is_async:
                    assert caught.value.remote_task_id == "reference-test"
        assert len(calls) == 1 + int(is_async) + int(mode == "mixed")
        assert not any(path in {"/source.png", "/user.png"} for path in calls)

    asyncio.run(run())


@pytest.mark.parametrize(("kind", "model"), PLATFORMS)
@pytest.mark.parametrize("state", ["success_false", "expired", "blocked", "running", "preview", "item_failure", "202", "202_empty"])
def test_non_final_replies_cannot_deliver_placeholder(
    unused_tcp_port: int, monkeypatch: pytest.MonkeyPatch, kind: str, model: str, state: str,
) -> None:
    """即使回执含有可下载图片，也先判断是否为已完成的正常输出。"""
    async def run() -> None:
        calls: List[str] = []

        async def handle(request: web.Request) -> web.Response:
            calls.append(request.method)
            if request.method == "GET":
                return web.Response(body=image_bytes(), content_type="image/png")
            if state == "202_empty":
                return web.json_response({}, status=202)
            item: Dict[str, Any] = {"image" if kind == "aliyun" else "url": base + "/placeholder.png"}
            body: Dict[str, Any] = {}
            if state == "success_false":
                body["success"] = False
            elif state == "preview":
                item["is_preview"] = True
            elif state == "item_failure":
                item["status"] = "FAILED"
            elif state != "202":
                body["status"] = state
            if kind == "aliyun":
                body["output"] = {"choices": [{"message": {"content": [item]}}]}
            else:
                body["images" if kind == "siliconflow" else "data"] = [item]
            return web.json_response(body, status=202 if state == "202" else 200)

        async with server(handle, unused_tcp_port) as base:
            provider = _make_local_provider(monkeypatch, base, kind, model)
            with pytest.raises(errors.ProviderError) as caught:
                await provider.generate_images("fixture", model)
        assert calls == ["POST"]
        assert caught.value.rejected == (state == "blocked")
        assert caught.value.outcome_unknown == (state in {"running", "202", "202_empty"})
        assert not caught.value.retryable and not caught.value.allow_fallback

    asyncio.run(run())


@pytest.mark.parametrize(("kind", "model"), [PLATFORMS[2], PLATFORMS[4]])
@pytest.mark.parametrize("status", ["failed", "blocked"])
def test_partial_batch_reads_only_finished_items(
    unused_tcp_port: int, monkeypatch: pytest.MonkeyPatch, kind: str, model: str, status: str,
) -> None:
    async def run() -> None:
        paths: List[str] = []
        raw = image_bytes()

        async def handle(request: web.Request) -> web.Response:
            paths.append(request.path)
            if request.method == "GET":
                return web.Response(body=raw, content_type="image/png")
            return web.json_response({"status": "partial", "data": [
                {"status": status, "url": base + "/failed.png"},
                {"type": "thumbnail", "url": base + "/thumbnail.png"},
                {"status": "succeeded", "url": base + "/final.png"},
            ]})

        async with server(handle, unused_tcp_port) as base:
            provider = _make_local_provider(monkeypatch, base, kind, model)
            assert await provider.generate_images("fixture", model) == [raw]
        assert len(paths) == 2 and paths[1] == "/final.png"

    asyncio.run(run())
