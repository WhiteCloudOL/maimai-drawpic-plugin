"""参考图在编码、上传等待期间被禁用时，真实传输层必须停止付费提交。"""

from aiohttp import web
from pathlib import Path
from threading import Event
from typing import List
import asyncio
import pytest

from test_comfyui import configured
from test_model_discovery import server
from test_references import image_bytes, module

requests = module("infrastructure.providers.requests")
TaskRequestError = module("domain.task_errors").TaskRequestError


@pytest.mark.parametrize("via_instance", [False, True])
@pytest.mark.parametrize("worker_error", [False, True])
def test_cancellation_waits_for_sdk_and_never_resubmits(via_instance: bool, worker_error: bool) -> None:
    async def run() -> None:
        entered, resume, done = Event(), Event(), Event()
        sent: List[str] = []

        def worker(*args: object) -> List[bytes]:
            try:
                entered.set()
                assert resume.wait(5)
                if worker_error:
                    raise ValueError("SDK aborted")
                requests.validate_submission()
                sent.append("POST")
                return []
            finally:
                done.set()

        planning = module("application.drawing.planning").RequestPlanningMixin()
        provider = module("application.routing.instances").InstanceImageProvider(None, "fake")
        args = (provider._call, worker) if via_instance else (worker,)
        task = asyncio.create_task(planning.run_provider_call(*args, timeout_seconds=10))
        assert await asyncio.to_thread(entered.wait, 5)
        try:
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            resume.set()
        with pytest.raises(asyncio.CancelledError) as result:
            await task
        if worker_error:
            assert isinstance(result.value.__cause__, ValueError)
        assert done.is_set() and not sent

    asyncio.run(run())


def test_late_return_without_timer_callback_cannot_start_a_request() -> None:
    async def run() -> None:
        with requests.submission_scope(None, 0), pytest.raises(TaskRequestError) as failure:
            requests.validate_submission()
        assert failure.value.code == "SUBMISSION_TIMEOUT"
        requests.validate_submission()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["images_api", "chat_completions", "agnes", "gemini", "novelai", "comfyui"])
def test_disabled_reference_cannot_cross_submission_boundary(
    unused_tcp_port: int, tmp_path: Path, kind: str,
) -> None:
    async def run() -> None:
        sent: List[str] = []

        async def handle(request: web.Request) -> web.Response:
            sent.append(request.path)
            return web.json_response({}, status=400)

        def block() -> None:
            raise TaskRequestError("SOURCE_DISABLED", "参考来源已关闭")

        async with server(handle, unused_tcp_port) as base:
            if kind == "gemini":
                provider = module("infrastructure.providers.gemini").GoogleImage("fake-key", base_url=base)
                action = asyncio.to_thread(provider.edit_images, "sky", "gemini-3-pro-image", [image_bytes()])
            else:
                if kind == "comfyui":
                    provider = configured(tmp_path)
                    provider.base_url = base
                elif kind == "novelai":
                    provider = module("infrastructure.providers.novelai").NovelAIImage("fake-key", base_url=base)
                elif kind == "agnes":
                    provider = module("infrastructure.providers.agnes").AgnesImage("fake-key", base_url=base)
                else:
                    provider = module("infrastructure.providers.openai").OpenaiImage(
                        "fake-key", base_url=base, compatibility_mode=kind,
                    )
                action = provider.edit_images("sky", "test-model", [image_bytes()])
            with requests.submission_scope(block, 5), pytest.raises(TaskRequestError) as failure:
                await action
        assert failure.value.code == "SOURCE_DISABLED"
        assert not sent

    asyncio.run(run())


def test_comfy_checks_again_after_upload(tmp_path: Path, unused_tcp_port: int) -> None:
    async def run() -> None:
        sent: List[str] = []

        async def handle(request: web.Request) -> web.Response:
            sent.append(request.path)
            await request.read()
            return web.json_response({"name": "input.png", "type": "input"})

        def check() -> None:
            if sent:
                raise TaskRequestError("SOURCE_DISABLED", "参考来源已关闭")

        async with server(handle, unused_tcp_port) as base:
            provider = configured(tmp_path)
            provider.base_url = base
            with requests.submission_scope(check, 5), pytest.raises(TaskRequestError):
                await provider.edit_images("sky", "test-model", [image_bytes()])
        assert sent == ["/upload/image"]

    asyncio.run(run())
