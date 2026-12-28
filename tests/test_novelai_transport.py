"""NovelAI 生成协议、受理结果和参数隔离，使用临时 HTTP 服务。"""

from aiohttp import web
from io import BytesIO
from typing import Any, Dict, List
from zipfile import ZipFile
import asyncio
import base64
import json
import pytest

from test_model_discovery import server
from test_references import image_bytes, module

novelai = module("infrastructure.providers.novelai")
errors = module("domain.errors")


def test_novelai_json_and_zip_results_with_model_size_override(unused_tcp_port: int) -> None:
    async def run() -> None:
        raw = image_bytes()
        reference = image_bytes("#21a5b3")
        encoded = base64.b64encode(raw).decode()
        archive = BytesIO()
        with ZipFile(archive, "w") as output:
            output.writestr("image_0.png", raw)
        sent: List[Dict[str, Any]] = []

        async def handle(request: web.Request) -> web.Response:
            assert request.path == "/ai/generate-image" and request.method == "POST"
            assert request.headers["Authorization"] == "Bearer fake-key"
            sent.append(await request.json())
            if len(sent) == 1:
                return web.Response(status=201, body=archive.getvalue(), content_type="application/zip")
            return web.json_response({"images": [{"index": 0, "image": encoded, "seed": 1}]}, status=201)

        model = "nai-diffusion-5-full"
        async with server(handle, unused_tcp_port) as base:
            provider = novelai.NovelAIImage(
                "fake-key", base_url=f"{base}/ai/generate-image/", seed=13, model_size_overrides={model: "1216×832"},
                extra_parameters={"n_samples": 10, "width": 64, "height": 64, "image": "stale"},
            )
            assert await provider.generate_images("evening", model) == [raw]
            assert await provider.edit_images("morning", model, [reference]) == [raw]
            with pytest.raises(ValueError, match="一张"):
                await provider.edit_images("mist", model, [raw, raw])
        assert [body["action"] for body in sent] == ["generate", "img2img"]
        generated, edited = [body["parameters"] for body in sent]
        assert "image" not in generated and base64.b64decode(edited["image"], validate=True) == reference
        assert edited["extra_noise_seed"] == edited["seed"] == 13
        for params in (generated, edited):
            assert (params["width"], params["height"], params["n_samples"]) == (1216, 832, 1)

    asyncio.run(run())


@pytest.mark.parametrize("problem", [
    {"error": "fake-key", "image": "cmVmZXJlbmNl"},
    {"success": False, "images": [{"image": "cmVmZXJlbmNl"}]},
    {"images": [{"error": "fake-key", "url": "https://example.invalid/not-a-result"}]},
    {"images": [{"image": "!!!"}]},
    {"statusCode": 500, "image": "cmVmZXJlbmNl"},
    {"statusCode": "429", "image": "cmVmZXJlbmNl"},
    {"status": "CANCELLED", "image": "cmVmZXJlbmNl"},
    {"status": "failed", "images": [{"image": "cmVmZXJlbmNl"}]},
    {"images": [{"type": "input_image", "image": "cmVmZXJlbmNl"}]},
    {"role": "user", "images": [{"image": "cmVmZXJlbmNl"}]},
    {"images": [{"type": "preview", "image": "cmVmZXJlbmNl"}]},
    {"images": [None]},
])
def test_novelai_never_accepts_an_echoed_reference_or_invalid_result(problem: Dict[str, Any]) -> None:
    provider = novelai.NovelAIImage("fake-key")
    with pytest.raises(errors.ProviderResultError) as failure:
        asyncio.run(provider._extract_images(json.dumps(problem).encode(), "application/json"))
    assert not failure.value.allow_fallback and not failure.value.retryable
    assert "fake-key" not in str(failure.value)


def test_partial_prompt_metadata_keeps_task_prompt_and_does_not_mutate_saved_caption() -> None:
    extra = {"v4_prompt": {"caption": {"char_captions": [{"char_caption": "blue hat"}]}}}
    provider = novelai.NovelAIImage("fake-key", extra_parameters=extra, quality_toggle=False)
    payload = provider._build_payload("winter", "nai-diffusion-5-full", "generate", 1)
    assert payload["parameters"]["v4_prompt"]["caption"]["base_caption"] == "winter"
    assert "base_caption" not in extra["v4_prompt"]["caption"]


@pytest.mark.parametrize(("http_status", "body"), [
    (202, {"id": "nai-task-123"}),
    (200, {"task_id": "nai-task-123"}),
    (200, {"status": "processing", "task_id": "nai-task-123", "image": "cmVm"}),
    (201, {"statusCode": "202", "task_id": "nai-task-123"}),
])
def test_novelai_never_resubmits_pending_task(
    unused_tcp_port: int, http_status: int, body: Dict[str, Any],
) -> None:
    async def run() -> None:
        calls = []

        async def handle(request: web.Request) -> web.Response:
            calls.append((request.method, request.path))
            return web.json_response(body, status=http_status)

        async with server(handle, unused_tcp_port) as base:
            provider = novelai.NovelAIImage("fake-key", base_url=base)
            with pytest.raises(errors.ProviderSubmittedError) as caught:
                await provider.edit_images("winter", "nai-diffusion-5-curated", [image_bytes()])
        assert calls == [("POST", "/ai/generate-image")]
        assert caught.value.remote_task_id == "nai-task-123" and caught.value.outcome_unknown
        assert not caught.value.retryable and not caught.value.allow_fallback

    asyncio.run(run())


def test_novelai_archive_skips_reference_and_thumbnail_entries() -> None:
    source = image_bytes()
    raw = image_bytes("#2bcbdd")
    archive = BytesIO()
    with ZipFile(archive, "w") as output:
        for name in ("reference.png", "input_0.jpg", "__MACOSX/image.png", "preview/image.png", "thumbnail.webp"):
            output.writestr(name, source)
        output.writestr("output/image_0.png", raw)
    provider = novelai.NovelAIImage("fake-key")
    assert asyncio.run(provider._extract_images(archive.getvalue(), "application/octet-stream")) == [raw]
    with pytest.raises(errors.ProviderResultError, match="压缩包"):
        asyncio.run(provider._extract_images(archive.getvalue()[:-64], "application/zip"))


def test_novelai_automatic_size_and_result_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: List[Dict[str, Any]] = []
    provider = novelai.NovelAIImage("fake-key", base_url="https://example.invalid")

    async def capture(url: str, payload: Dict[str, Any]):
        sent.append(payload["parameters"])
        return image_bytes("#ff7889"), "image/png"

    monkeypatch.setattr(provider, "_post_generation", capture)
    for dimensions in ((1536, 1024), (1021, 949)):
        monkeypatch.setattr(provider, "_detect_image_size", lambda _, size=dimensions: size)
        asyncio.run(provider.edit_images("night", "nai-diffusion-5-full", [image_bytes()]))
    assert [(p["width"], p["height"]) for p in sent] == [(1536, 1024), (832, 1216)]
    provider.model_size_overrides = {"nai-diffusion-5-full": "8192x4096"}
    with pytest.raises(ValueError, match="像素"):
        asyncio.run(provider.generate_images("night", "nai-diffusion-5-full"))
    assert len(sent) == 2


@pytest.mark.parametrize(("status", "detail", "unknown", "rejected"), [
    (200, {"error": "fake-key", "image": "cmVmZXJlbmNl"}, False, False),
    (200, {"status": "blocked", "images": []}, False, True),
    (200, {"error": {"code": "content_filter"}, "images": []}, False, True),
    (201, [None], False, False),
    (202, {}, True, False),
    (401, {"statusCode": 401, "message": "fake-key"}, False, False),
    (408, {"message": "timeout"}, True, False),
    (429, {"code": "insufficient_quota"}, False, False),
    (429, {"usage": {"n_samples": 1}}, True, False),
    (503, {"error": "unavailable"}, True, False),
])
def test_novelai_request_failure_classification(
    unused_tcp_port: int, status: int, detail: Any, unknown: bool, rejected: bool,
) -> None:
    async def run() -> None:
        sent: List[Dict[str, Any]] = []

        async def handle(request: web.Request) -> web.Response:
            assert request.path == "/ai/generate-image" and request.content_type == "application/json"
            assert request.headers["Authorization"] == "Bearer fake-key"
            sent.append(await request.json())
            return web.json_response(detail, status=status)

        async with server(handle, unused_tcp_port) as base:
            provider = novelai.NovelAIImage("fake-key", base_url=base)
            with pytest.raises(errors.ProviderError) as failure:
                await provider.generate_images("dawn", "nai-diffusion-5-full")
        assert len(sent) == 1
        params = sent[0]["parameters"]
        assert (params["width"], params["height"], params["steps"], params["scale"]) == (832, 1216, 28, 5)
        assert params["sampler"] == "k_euler_ancestral" and params["noise_schedule"] == "karras"
        assert failure.value.outcome_unknown is unknown and failure.value.rejected is rejected
        assert not failure.value.retryable and "fake-key" not in str(failure.value)
        if unknown or rejected or status < 300:
            assert not failure.value.allow_fallback

    asyncio.run(run())


def test_novelai_same_origin_download_never_forwards_credentials(unused_tcp_port: int) -> None:
    async def run() -> None:
        calls = []
        raw = image_bytes()
        second = image_bytes("#add099")

        async def handle(request: web.Request) -> web.Response:
            calls.append((request.method, request.path))
            if request.method == "POST":
                return web.json_response({"data": {"images": [
                    {"type": "preview", "url": base + "/not-a-result"},
                    {"image_url": base + "/image-1"},
                    {"image": "data:image/png;base64," + base64.b64encode(second).decode("ascii")},
                ]}})
            assert not request.headers.get("Authorization")
            return web.Response(body=raw, content_type="image/png")

        async with server(handle, unused_tcp_port) as base:
            provider = novelai.NovelAIImage("fake-key", base_url=base, max_images=2)
            assert await provider.generate_images("dawn", "nai-diffusion-5-full", n=2) == [raw, second]
        assert calls == [("POST", "/ai/generate-image"), ("GET", "/image-1")]

    asyncio.run(run())


@pytest.mark.parametrize("model,limit", [
    ("nai-diffusion-3", 0), ("nai-diffusion-furry-3", 0),
    ("nai-diffusion-4-5-full", 6), ("nai-diffusion-4-curated-preview", 6),
    ("nai-diffusion-5-curated", 22), ("nai-diffusion-5-full", 22),
])
@pytest.mark.parametrize("field", ["v4_prompt", "v4_negative_prompt"])
def test_novelai_character_slot_limit_matches_the_selected_model(model: str, limit: int, field: str) -> None:
    characters = [{"char_caption": ""}] * limit
    extra = {field: {"caption": {"char_captions": characters}}}
    provider = novelai.NovelAIImage("fake", extra_parameters=extra)
    result = provider._build_payload("harbor", model, "generate", 1)["parameters"]
    if limit:
        assert result[field]["caption"]["char_captions"] == characters
    else:
        assert field not in result
    characters.append({"char_caption": "striped shirt"})
    with pytest.raises(ValueError, match="角色"):
        novelai.NovelAIImage("fake", extra_parameters=extra)._build_payload("harbor", model, "generate", 1)
