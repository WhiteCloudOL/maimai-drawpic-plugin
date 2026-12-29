"""只使用隔离的工作台和图片目录。"""

from unittest.mock import AsyncMock, Mock
import asyncio
import json
import pytest

from test_workspace import image_bytes, make_plugin


def create(tasks, name, status="completed"):
    submission = {"signature": name, "request_id": name, "origin": "plugin", "prompt": name}
    record = tasks.task_store.create_task(
        session_key="test-session", stream_id="", task_type="draw", prompt=name,
        model=name, provider="test", message="queued", submission=submission,
    )
    tasks.metadata[record.task_id] = submission
    if status != "pending":
        tasks.task_store.update_task(record.task_id, status=status, message="test")
    return record.task_id


@pytest.mark.parametrize("defect", ["invalid", "size", "path", "mime", "thumbnail"])
def test_cache_problem_preserves_receipt_other_tasks_and_delete(make_plugin, defect):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:
            tasks = plugin._workspace().tasks
            first, keep = create(tasks, "broken-123"), create(tasks, "other-123")
            for key in (first, keep):
                tasks.results.save(key, [image_bytes()])
                tasks.task_store.update_task(key, status="completed", message="图片已生成", result_count=1, generated_count=1)
            folder = tasks.results.root / first
            manifest = folder / "manifest.json"
            if defect == "invalid":
                manifest.write_text("{", encoding="utf8")
            elif defect == "size":
                (folder / "0.png").write_bytes(b"short")
            elif defect == "thumbnail":
                (folder / "0.thumb.webp").unlink()
            else:
                payload = json.loads(manifest.read_text(encoding="utf8"))
                payload["images"][0].update({"file":"unknown.png"} if defect == "path" else {"mime":42})
                manifest.write_text(json.dumps(payload), encoding="utf8")
            listing = {item["task_id"]: item for item in (await tasks.tasks())["items"]}
            assert listing[keep]["thumbnail"]
            assert not listing[first]["thumbnail"] and listing[first]["cache_warning"]
            result = await plugin.drawpic_request("broken-123")
            assert result["task_id"] == first and result["status"] == "completed"
            assert result["generation_completed"] and result["results_readable"] == (defect == "thumbnail")
            if defect == "thumbnail":
                assert result["error"] is None and (await plugin.drawpic_image(first))["data"]
            else:
                assert result["error"]["code"] == "RESULT_UNAVAILABLE"
                unavailable = await plugin.drawpic_image(first)
                assert unavailable["task_id"] == first and unavailable["request_id"] == "broken-123"
                assert unavailable["error"]["code"] == "RESULT_UNAVAILABLE"
                assert not unavailable["error"]["retry_submit"]
            assert (await tasks.delete(json.dumps([first])))["deleted"] == [first]
            assert not folder.exists() and tasks.results.images(keep)
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_deletion_uses_filtered_snapshot_and_removes_originals_indexes_and_previews(make_plugin):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:
            tasks = plugin._workspace().tasks
            keep = create(tasks, "remaining")
            active = create(tasks, "batch-active", "pending")
            first = create(tasks, "batch-first")
            second = create(tasks, "batch-second", "failed")
            rejected = create(tasks, "batch-third", "rejected")
            tasks.results.save(first, [image_bytes(), image_bytes()])
            tasks.results.save(keep, [image_bytes()])
            legacy = tasks.results.legacy_root / first
            legacy.mkdir(parents=True)
            (legacy / "0.thumb.jpg").write_bytes(b"legacy")
            snapshot = await plugin.workspace_tasks(search="batch")
            ids = snapshot["deletable_ids"]
            assert set(ids) == {first, second, rejected}
            tasks.task_store.update_task(active, status="completed", message="done")
            result = await plugin.workspace_tasks_delete(json.dumps(ids))
            assert result == {"deleted": sorted(ids), "pending_cleanup": 0}
            assert not legacy.exists() and not (tasks.results.root / first).exists()
            assert tasks.results.original_chunk(keep, 0, 0)["done"]
            tasks.task_store.load()
            assert tasks.task_store.retained_task_ids() == {keep, active}
            assert tasks.task_store.get_latest_task("test-session").task_id == active
            assert tasks.task_store.find_request("batch-first") is None
            assert set(json.loads(tasks.metadata_path.read_text(encoding="utf8"))) == {keep, active}
            assert first not in tasks.metadata
        finally:
            await plugin.on_unload()
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [4, 3])
async def test_equal_creation_times_keep_submission_order_across_pruning_and_reload(make_plugin, limit):
    plugin = make_plugin()
    await plugin.on_load()
    try:
        tasks = plugin._workspace().tasks
        store = tasks.task_store
        ids = [create(tasks, f"same-time-{i}") for i in range(4)]
        # 模拟系统时钟在连续提交之间没有前进，最后一条来自另一条聊天流。
        data = json.loads(store.path.read_text(encoding="utf-8"))
        for row in data["tasks"].values():
            row["created_at"] = "2026-01-01T00:00:00"
        data["tasks"][ids[-1]]["stream_id"] = "other"
        store.path.write_text(json.dumps(data), encoding="utf-8")
        store.MAX_TASK_RECORDS = limit
        store.load()
        expected = list(reversed(ids[-limit:]))
        assert store.retained_task_ids() == set(expected)
        assert store.get_latest_task("test-session").task_id == ids[-1]
        assert store.get_latest_task("test-session", stream_id="").task_id == ids[-2]
        for listing in (await plugin.workspace_tasks(), await plugin.drawpic_tasks()):
            assert [row["task_id"] for row in listing["items"]] == expected
        await plugin.workspace_tasks_delete(json.dumps([ids[-1]]))
        store.load()
        assert store.get_latest_task("test-session").task_id == ids[-2]
        assert [row["task_id"] for row in (await plugin.workspace_tasks())["items"]] == expected[1:]
    finally:
        await plugin.on_unload()


def test_bad_selection_and_write_failure_leave_all_records_and_files(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:
            tasks = plugin._workspace().tasks
            first = create(tasks, "first")
            active = create(tasks, "active", "running")
            tasks.results.save(first, [image_bytes()])
            for invalid in ([], "all", [first, active], [first, "../results"], [123], [first, "a" * 12]):
                assert "__workspace_error__" in await plugin.workspace_tasks_delete(json.dumps(invalid))
            with monkeypatch.context() as patch:
                patch.setattr(tasks.task_store, "save", Mock(side_effect=OSError("disk full")))
                assert "__workspace_error__" in await plugin.workspace_tasks_delete(json.dumps([first]))
            assert tasks.task_store.get_task(first) and tasks.task_store.get_task(active)
            assert tasks.task_store.find_request("first") and first in tasks.metadata
            assert tasks.results.preview(first, 0, True)["data_url"]
            assert not list(tasks.results.root.glob(".deleting-*"))
            assert tasks.task_store.retained_task_ids() == {first, active}
        finally:
            await plugin.on_unload()
    asyncio.run(run())


def test_interrupted_cleanup_recovers_according_to_persisted_tasks(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:
            tasks = plugin._workspace().tasks
            keep = create(tasks, "keep")
            deleted = create(tasks, "remove")
            for key in (keep, deleted):
                tasks.results.save(key, [image_bytes()])
            root = tasks.results.root
            (root / keep).rename(root / f".deleting-{keep}")
            with monkeypatch.context() as patch:
                patch.setattr(tasks.results.retention, "_remove", Mock(side_effect=PermissionError("busy")))
                result = await plugin.workspace_tasks_delete(json.dumps([deleted]))
                assert result["pending_cleanup"] == 1
            tasks.task_store.load()
            tasks.initialize()
            assert tasks.task_store.retained_task_ids() == {keep}
            assert tasks.results.preview(keep)
            assert not list(root.glob(".deleting-*"))
        finally:
            await plugin.on_unload()
    asyncio.run(run())


@pytest.mark.asyncio
async def test_task_prompt_and_origin_do_not_depend_on_secondary_history(make_plugin, monkeypatch):
    plugin = make_plugin()
    await plugin.on_load()
    try:
        tasks = plugin._workspace().tasks
        service = plugin._require_draw_service()
        monkeypatch.setattr(service, "_run_image_request_attempt", AsyncMock(return_value=[image_bytes()]))
        chat = tasks.task_store.create_task(
            session_key="qq:fixture", stream_id="session", task_type="draw", model="fixture", provider="test",
            prompt="do not show assembled prompt", message="pending",
            submission={"request_id": "chat-review-prompt", "signature": "sig", "origin": "chat", "prompt": "chat fixture"},
        )
        tasks.task_store.update_task(chat.task_id, status="completed", message="done")
        created = await plugin.workspace_submit('{"prompt":"web fixture","request_id":"request-web-001"}')
        await asyncio.gather(*tuple(service.background_tasks))
        prompts = {chat.task_id: ("chat fixture", "chat"), created["task_id"]: ("web fixture", "webui")}
        for _ in range(2):
            records = (await plugin.workspace_tasks())["items"]
            assert {item["task_id"]: item["origin"] for item in records} == {k: v[1] for k, v in prompts.items()}
            for task_id, (prompt, _) in prompts.items():
                assert (await plugin.workspace_task(task_id))["prompt"] == prompt
                assert "prompt" not in await plugin.drawpic_task(task_id)
                assert prompt not in json.dumps(records) and prompt not in str(await plugin.drawpic_task(task_id))
            tasks.cleanup_storage()
            if tasks.metadata_path.exists():
                assert not any(key in tasks.metadata_path.read_text("utf-8") for key in prompts)
            tasks.task_store.load()
            tasks.initialize()
        previous = await plugin.workspace_submit('{"prompt":"web fixture","request_id":"request-web-001"}')
        assert previous == {**created, "reused": True}
    finally:
        await plugin.on_unload()


@pytest.mark.asyncio
async def test_legacy_history_can_resolve_request_but_never_shadows_current_record(make_plugin):
    plugin = make_plugin()
    await plugin.on_load()
    try:
        tasks = plugin._workspace().tasks
        legacy = tasks.task_store.create_task(
            session_key="test-session", stream_id="", task_type="draw", prompt="private", model="legacy",
            provider="test", message="queued",
        )
        tasks.task_store.update_task(legacy.task_id, status="completed", message="done")
        current = create(tasks, "current-record")
        records = {
            legacy.task_id: {"origin": "plugin", "request_id": "request-old-001", "signature": "old", "prompt": "旧图"},
            current: {"origin": "webui", "request_id": "unrelated-id", "signature": "old", "prompt": "untrusted"},
        }
        tasks.metadata_path.write_text(json.dumps(records), "utf-8")
        tasks.initialize()
        answer = await plugin.drawpic_request("request-old-001")
        assert answer["task_id"] == legacy.task_id and answer["request_id"] == "request-old-001"
        assert (await plugin.workspace_task(legacy.task_id))["prompt"] == "旧图"
        assert (await plugin.drawpic_request("unrelated-id"))["error"]["code"] == "REQUEST_NOT_FOUND"
        assert (await plugin.workspace_task(current))["prompt"] == "current-record"
        assert (await plugin.drawpic_request("current-record"))["task_id"] == current
        assert (await plugin.drawpic_submit("different", request_id="request-old-001"))["error"]["code"] == "REQUEST_ID_CONFLICT"
        assert (await plugin.workspace_tasks_delete(json.dumps([legacy.task_id])))["deleted"] == [legacy.task_id]
        assert (await plugin.drawpic_request("request-old-001"))["error"]["code"] == "REQUEST_NOT_FOUND"
    finally:
        await plugin.on_unload()


@pytest.mark.asyncio
async def test_task_listing_uses_one_persistence_attempt_and_current_page_only(make_plugin, monkeypatch):
    plugin = make_plugin()
    await plugin.on_load()
    try:
        tasks = plugin._workspace().tasks
        for index in range(14):
            create(tasks, f"sample-model-{index}")
        pending = Mock(wraps=tasks.task_store.retry_pending_terminal)
        images = Mock(wraps=tasks.results.images)
        monkeypatch.setattr(tasks.task_store, "retry_pending_terminal", pending)
        monkeypatch.setattr(tasks.results, "images", images)
        page = await plugin.drawpic_tasks(page=1, status="completed", search="TEST")
        assert page["total"] == 14 and len(page["items"]) == 12
        pending.assert_called_once_with()
        assert images.call_count == 12
        assert all("prompt" not in row and "stream_id" not in row and "submission" not in row for row in page["items"])
        second = await plugin.drawpic_tasks(page=2)
        assert second["total"] == 14 and len(second["items"]) == 2
        assert pending.call_count == 2 and images.call_count == 14
        assert not {item["task_id"] for item in second["items"]} & {item["task_id"] for item in page["items"]}
    finally:
        await plugin.on_unload()
