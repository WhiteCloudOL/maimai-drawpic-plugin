"""真实事件循环、临时存储、回环 HTTP 和模拟宿主。"""

from aiohttp import web
from datetime import datetime
from typing import Dict, List, Tuple
from unittest.mock import AsyncMock
import asyncio
import base64
import json
import pytest

from test_model_discovery import server
from test_routing_review_fixes import add_provider, module
from test_workspace import image_bytes, make_plugin as make_plugin


def test_simultaneous_accounts_keep_headers_models_delivery_and_quota_separate(
    make_plugin, monkeypatch, unused_tcp_port,
):
    async def run():
        plugin = make_plugin(False)
        await plugin.on_load()
        start = asyncio.Event()
        release = asyncio.Event()
        requests: List[Tuple[str, str, str, str]] = []
        deliveries: List[Tuple[str, bytes]] = []
        streams = [
            {"stream_id": "group", "group_id": "734568", "platform": "qq", "user_id": "999999"},
            {"stream_id": "private", "group_id": "", "platform": "qq", "user_id": "123456"},
            {"stream_id": "other", "group_id": "", "platform": "example", "user_id": "123456"},
        ]
        images = {label: image_bytes(color) for label, color in (
            ("sunset", "red"), ("ocean", "blue"), ("forest", "green"), ("desert", "yellow"),
        )}

        async def handle(request: web.Request) -> web.Response:
            body = await request.json()
            requests.append((request.path, request.headers["Authorization"], body["model"], body["prompt"]))
            if len(requests) == 4:
                start.set()
            await asyncio.wait_for(release.wait(), 10)
            first = body["prompt"].split()[0]
            return web.json_response({"data": [{"b64_json": base64.b64encode(images[first]).decode("ascii")}]})

        async def deliver(image: str, stream_id: str, **kwargs) -> bool:
            deliveries.append((stream_id, base64.b64decode(image, validate=True)))
            return True

        async def invoke(label: str, index: int, model: str, user: str = "") -> Dict:
            stream = streams[index]
            return await plugin.handle_draw(
                prompt=label, model=model, stream_id=stream["stream_id"], chat_id=stream["stream_id"],
                group_id=stream["group_id"], user_id=user or stream["user_id"], platform=stream["platform"],
                reference_options={"material_sources": []}, style="none",
            )

        monkeypatch.setattr(plugin.ctx.chat, "get_all_streams", AsyncMock(return_value={"success": True, "streams": streams}))
        monkeypatch.setattr(plugin.ctx.send, "image", deliver)
        monkeypatch.setattr(plugin.ctx.send, "text", AsyncMock(return_value=True))
        try:
            async with server(handle, unused_tcp_port) as base_url:
                for name, model in [("light", "one"), ("dark", "two")]:
                    await add_provider(
                        plugin, "openai", name, models=[model], api_key="test-" + name,
                        base_url=f"{base_url}/{name}/v1", default_openai_compatibility_mode="images_api",
                    )
                workspace = await plugin.workspace_bootstrap()
                settings = workspace["settings"]
                settings["general"].update(
                    group_quota_enabled=True, group_quota_period="daily", group_default_quota=1,
                    private_quota_enabled=True, private_quota_period="daily", private_default_quota=1,
                    admin_user_ids=["999999"], failure_reason_enabled=False,
                )
                await plugin.workspace_settings_save(json.dumps(settings), workspace["revision"])
                a, b = "light/one", "dark/two"
                # 同一群的两人竞争一个名额，管理员另行提交。跨平台同 ID 的私聊各有一个名额。
                results = await asyncio.gather(
                    invoke("sunset", 0, a, "123456"), invoke("sunset", 0, a, "654321"),
                    invoke("ocean", 0, b, "999999"), invoke("forest", 1, a), invoke("forest", 1, a),
                    invoke("desert", 2, b),
                )
                assert sum(item["success"] for item in results) == 4, results
                assert results[2]["success"] and results[5]["success"]
                assert results[0]["success"] != results[1]["success"]
                assert results[3]["success"] != results[4]["success"]
                await asyncio.wait_for(start.wait(), 5)
                assert not deliveries
                assert set(requests) == {
                    (f"/{name}/v1/images/generations", "Bearer test-" + name, model, label)
                    for name, model, label in [("light", "one", "sunset"), ("dark", "two", "ocean"),
                                               ("light", "one", "forest"), ("dark", "two", "desert")]
                }
                release.set()
                service = plugin._require_draw_service()
                await asyncio.gather(*tuple(service.background_tasks))
                assert not service.has_active_work
                assert len(requests) == len(deliveries) == 4
                assert set(deliveries) == {
                    ("group", images["sunset"]), ("group", images["ocean"]),
                    ("private", images["forest"]), ("other", images["desert"]),
                }
                usage = plugin._usage_store.records
                assert set(usage) == {"qq:group:734568", "qq:user:123456", "example:user:123456"}
                assert all(value.used == 1 and not value.reservation_ids for value in usage.values())
                ids = [result["task_id"] for result in results if result["success"]]
                for task_id in ids:
                    assert plugin._task_store.get_task(task_id).status == "completed"
                await plugin.workspace_tasks_delete(json.dumps(ids))
                assert not plugin._task_store.snapshot()
                restored = module("infrastructure.storage.quotas").UserQuotaStore(plugin._usage_store.path)
                await asyncio.to_thread(restored.load)
                assert restored.records == usage
        finally:
            release.set()
            await plugin.on_unload()

    asyncio.run(run())


@pytest.mark.parametrize("date,week", [
    ("2024-12-29", "2024-W52"), ("2024-12-30", "2025-W01"),
    ("2026-01-01", "2026-W01"), ("2027-01-01", "2026-W53"),
])
def test_local_clock_uses_iso_week_year_and_ordinary_calendar_month(date, week, monkeypatch):
    storage = module("infrastructure.storage.quotas")

    class LocalClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat(date + "T00:00:00")

    monkeypatch.setattr(storage, "datetime", LocalClock)
    key = storage.UserQuotaStore._period_key
    assert key("daily") == date
    assert key("monthly") == date[:7]
    assert key("weekly") == week
    assert key("once") == "once"


def test_tools_and_api_share_capacity_across_refresh_and_reuse_one_request(make_plugin, monkeypatch):
    from test_api_settings import provide_streams

    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        ready, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def generate(self, **kwargs):
            calls.append(kwargs["task_id"])
            if len(calls) == 4:
                ready.set()
            await release.wait()
            return [image_bytes()]

        monkeypatch.setattr(type(plugin._require_draw_service()), "_run_image_request_attempt", generate)
        provide_streams(plugin, monkeypatch)
        monkeypatch.setattr(plugin.ctx.send, "image", AsyncMock(return_value=True))
        monkeypatch.setattr(plugin.ctx.send, "text", AsyncMock(return_value=True))
        try:
            first = plugin._require_draw_service()
            requests = await asyncio.gather(*(
                plugin.drawpic_submit("sky", request_id="same-request-key") for _ in range(8)
            ))
            assert len({item["task_id"] for item in requests}) == 1
            assert sum(item["reused"] for item in requests) == 7
            conflict = await plugin.drawpic_submit("sand", request_id="same-request-key")
            assert conflict["error"]["code"] == "REQUEST_ID_CONFLICT"
            current = await plugin.workspace_bootstrap()
            current["settings"]["general"].update(group_quota_enabled=True, group_default_quota=15)
            await plugin.workspace_settings_save(json.dumps(current["settings"]), current["revision"])
            second = plugin._require_draw_service()
            assert first is not second
            actions = await asyncio.gather(*(
                plugin.handle_draw(prompt=f"cloud {n}", stream_id="actual-stream",
                                   platform="qq", group_id="B" * 32, user_id="A" * 32)
                for n in range(8)
            ))
            assert sum(item["success"] for item in actions) == 3, actions
            assert all("4 个绘图任务" in item["message"] for item in actions if not item["success"])
            await asyncio.wait_for(ready.wait(), 5)
            full = await plugin.drawpic_submit("fifth", request_id="another-request-key")
            assert not full["accepted"] and full["error"]["code"] == "CONCURRENCY_LIMIT"
            assert plugin._task_store.get_task_count() == 4
            release.set()
            await asyncio.gather(*tuple(first.background_tasks), *tuple(second.background_tasks))
            assert len(calls) == len(set(calls)) == 4
            [quota] = plugin._usage_store.records.values()
            assert quota.used == 3 and not quota.reservation_ids
        finally:
            release.set()
            await plugin.on_unload()

    asyncio.run(run())
