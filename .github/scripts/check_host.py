"""在干净的 MaiBot 源码目录启动真实 Runner，模型、图片服务仅使用测试数据。"""

from importlib.metadata import version
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Dict
from zipfile import ZipFile
from aiohttp import web
from PIL import Image
import asyncio
import base64
import json
import os
import tomllib

from src.plugin_runtime.hook_catalog import register_builtin_hook_specs
from src.plugin_runtime.host.hook_spec_registry import HookSpecRegistry
from src.plugin_runtime.host.supervisor import PluginRunnerSupervisor


PLUGIN = "maimai-drawpic-plugin"


async def check(package: Path) -> None:
    manifest = json.loads(await asyncio.to_thread((package / "_manifest.json").read_text, encoding="utf-8"))
    host = tomllib.loads(await asyncio.to_thread(Path("pyproject.toml").read_text, encoding="utf-8"))
    assert host["project"]["version"] == os.environ["CI_HOST"]
    assert version("maibot-plugin-sdk") == os.environ["CI_SDK"]
    hooks = HookSpecRegistry()
    register_builtin_hook_specs(hooks)
    runner = PluginRunnerSupervisor(plugin_dirs=[package.parent], hook_spec_registry=hooks)
    requests = []
    prompts = []

    async def invoke(name: str, **kwargs: Any) -> Dict[str, Any]:
        response = await runner.invoke_api(PLUGIN, name, kwargs)
        assert not response.error and response.payload.get("success"), (name, response.error, response.payload)
        result = response.payload["result"]
        assert not result.get("__workspace_error__") and not result.get("error"), (name, result)
        return result

    async def llm(plugin_id: str, capability: str, args: Dict[str, Any]) -> Dict[str, Any]:
        assert plugin_id == PLUGIN and capability == "llm.generate"
        requests.append((args["task_name"], args.get("model_name"), args["max_tokens"]))
        return {"success": True, "response": "a cat" if args["max_tokens"] == 4096 else "PASS"}

    async def list_tasks(plugin_id: str, capability: str, args: Dict[str, Any]) -> Dict[str, Any]:
        assert plugin_id == PLUGIN and capability == "llm.get_available_models"
        return {"success": True, "models": ["vlm", "replyer", "planner", "fast_model", "utils", "embedding"]}

    async def generate(request: web.Request) -> web.Response:
        prompts.append((await request.json())["prompt"])
        output = BytesIO()
        Image.new("RGB", (128, 128), "blue").save(output, "PNG")
        return web.json_response({"data": [{"b64_json": base64.b64encode(output.getvalue()).decode("ascii")}]})

    app = web.Application()
    app.router.add_post("/v1/images/generations", generate)
    server = web.AppRunner(app)
    await server.setup()
    runner.capability_service.register_capability("llm.generate", llm)
    runner.capability_service.register_capability("llm.get_available_models", list_tasks)
    try:
        await web.TCPSite(server, "127.0.0.1", 0).start()
        await asyncio.wait_for(runner.start(), timeout=90)
        assert runner.get_loaded_plugin_versions().get(PLUGIN) == manifest["version"], (
            runner.get_plugin_load_failure_reasons()
        )
        snapshot = await invoke("workspace_bootstrap")
        assert {"fast_model", "utils"} <= set(snapshot["llm_tasks"]) and "embedding" not in snapshot["llm_tasks"]
        config = next(item["defaults"] for item in snapshot["catalog"] if item["kind"] == "openai")
        config.update(
            base_url=f"http://127.0.0.1:{server.addresses[0][1]}/v1",
            api_key="local-ci-placeholder",
            models=["gpt-image-1"],
            rewrite_prompt_to_english=True,
            negative_prompt_enabled=False,
        )
        await invoke(
            "workspace_provider_save",
            provider_json=json.dumps({"kind": "openai", "name": "Local", "config": config}),
            revision=snapshot["revision"],
        )
        for mode, expected in (
            ("task", [("fast_model", None, 2048), ("replyer", "planner", 4096), ("utils", None, 1024)]),
            ("model", [("vlm", "fast_model", 2048), ("replyer", "planner", 4096), ("vlm", "utils", 1024)]),
        ):
            requests.clear()
            snapshot = await invoke("workspace_bootstrap")
            settings = snapshot["settings"]
            settings["style"]["presets"] = [
                {"name": "水彩插画", "tags": ["水彩"], "positive_prompt_template": "水彩画 {prompt}"}
            ]
            settings["general"].update(
                prompt_rewrite_model="model:planner",
                prompt_rewrite_max_tokens=4096,
                prompt_review_enabled=True,
                prompt_review_model=f"{mode}:fast_model",
                prompt_review_max_tokens=2048,
                image_review_enabled=True,
                image_review_model=f"{mode}:utils",
                image_review_max_tokens=1024,
            )
            await invoke("workspace_settings_save", config_json=json.dumps(settings), revision=snapshot["revision"])
            assert await runner.reload_plugin(PLUGIN)
            for text, preset in (("水彩的猫", "水彩插画"), ("不要水彩", "")):
                preview = await invoke(
                    "workspace_reference_preview", request_json=json.dumps({"task_type": "draw", "prompt": text}),
                )
                assert preview["preset"] == preset and not preview["self_images"]
            assert not requests, "本地匹配预览不应调用模型"
            request_id = f"ci-drawing-{mode}"
            receipt = await invoke("drawpic_submit", prompt="猫", model="Local/gpt-image-1", request_id=request_id)
            assert receipt["accepted"]
            async with asyncio.timeout(30):
                while True:
                    task = await invoke("drawpic_request", request_id=request_id)
                    if task["status"] not in {"pending", "running"}:
                        break
                    await asyncio.sleep(0.1)
            assert task["task_id"] == receipt["task_id"] and task["status"] == "completed" and task["results_readable"]
            assert requests == expected, requests
        assert prompts == ["a cat", "a cat"], prompts
    finally:
        await runner.stop()
        await server.cleanup()
    assert PLUGIN not in runner.get_loaded_plugin_ids()


if __name__ == "__main__":
    with TemporaryDirectory() as root:
        plugin = Path(root) / "plugins" / PLUGIN
        with ZipFile(os.environ["CI_PLUGIN_ARCHIVE"]) as source:
            source.extractall(plugin)
        asyncio.run(check(plugin))
