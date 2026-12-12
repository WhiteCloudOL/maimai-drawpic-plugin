"""只使用隔离的工作台和图片目录。"""

from unittest.mock import Mock
import asyncio
import json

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
