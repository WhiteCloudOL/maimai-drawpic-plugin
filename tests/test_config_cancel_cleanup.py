"""Owned configuration commits and failed atomic writes use temporary data only."""
import asyncio
import importlib
from contextlib import contextmanager
from pathlib import Path
from threading import Event

import pytest

from test_workspace import _PACKAGE, make_plugin

atomic = importlib.import_module(f"{_PACKAGE}.src.maimai_drawpic.infrastructure.storage.atomic")


@pytest.mark.parametrize("operation", ["settings", "provider_save", "provider_delete", "preset_save", "preset_delete"])
def test_cancelled_commit_keeps_lock_refresh_and_shutdown_ownership(make_plugin, monkeypatch, operation):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        workspace = plugin._workspace_service
        entered, release = Event(), Event()
        if operation == "preset_delete":
            await workspace.presets("save", preset_json='{"name":"temporary"}')
        revision = workspace.store.revision
        snapshot = workspace.store.public_snapshot()
        if operation == "provider_save":
            method = "save_provider"
            call = lambda: workspace.save_provider('{"kind":"google","name":"new_provider","config":{}}', revision)
        elif operation == "provider_delete":
            method = "delete_provider"
            call = lambda: workspace.delete_provider(snapshot["providers"][0]["id"], revision)
        elif operation == "settings":
            method = "save_common"
            call = lambda: workspace.save_settings('{"general":{"request_retry_count":2}}', revision)
        else:
            method = "save_common"
            call = (lambda: workspace.presets("save", preset_json='{"name":"temporary"}')) if operation == "preset_save" else (lambda: workspace.presets("delete", "temporary"))
        original = getattr(workspace.store, method)
        refreshed = []
        refresh, apply = workspace.refresh, workspace.apply_settings

        async def record_refresh():
            await refresh()
            refreshed.append(True)

        async def record_apply(values):
            await apply(values)
            refreshed.append(True)

        def blocked(*args, **kwargs):
            result = original(*args, **kwargs)
            entered.set()
            assert release.wait(5)
            return result

        monkeypatch.setattr(workspace.store, method, blocked)
        monkeypatch.setattr(workspace, "refresh", record_refresh)
        monkeypatch.setattr(workspace, "apply_settings", record_apply)
        caller = asyncio.create_task(call())
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
            assert workspace.lock.locked()
            assert workspace.store.revision > revision
            pending = await workspace.bootstrap()
            assert pending["config_update_pending"] and pending["runtime_refresh_pending"]
            # A queued caller cancelled before admission must never commit later.
            queued = asyncio.create_task(workspace.save_settings('{}', workspace.store.revision))
            await asyncio.sleep(0)
            queued.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued
            closing = asyncio.create_task(workspace.close())
            await asyncio.sleep(0)
            assert not closing.done()
            release.set()
            await closing
            assert refreshed == [True]
            assert not workspace.lock.locked()
            assert not (await workspace.bootstrap())["runtime_refresh_pending"]
            if operation == "settings":
                assert plugin.config.general.request_retry_count == 2
            with pytest.raises(RuntimeError, match="关闭"):
                await workspace.save_settings('{}', workspace.store.revision)
        finally:
            release.set()
            await workspace.close()
            await plugin.on_unload()
    asyncio.run(run())


def test_cancellation_during_refresh_preserves_serialization_and_pending_failure(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        workspace = plugin._workspace_service
        entered, release = asyncio.Event(), asyncio.Event()

        async def blocked_refresh(values):
            entered.set()
            await release.wait()
            raise OSError("mock refresh failure")

        monkeypatch.setattr(workspace, "apply_settings", blocked_refresh)
        caller = asyncio.create_task(workspace.save_settings('{}', workspace.store.revision))
        try:
            await entered.wait()
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
            assert workspace.lock.locked()
            release.set()
            await workspace.close()
            snapshot = await workspace.bootstrap()
            assert snapshot["runtime_refresh_pending"]
            assert not snapshot["config_update_pending"]
        finally:
            release.set()
            await plugin.on_unload()
    asyncio.run(run())


def test_failed_commit_never_claims_success(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        workspace = plugin._workspace_service
        revision = workspace.store.revision
        def fail(*args):
            raise OSError("mock write failure")
        monkeypatch.setattr(workspace.store, "save_common", fail)
        try:
            with pytest.raises(OSError, match="mock write failure"):
                await workspace.save_settings('{}', revision)
            assert workspace.store.revision == revision
            assert not workspace.lock.locked()
            assert not workspace.runtime_refresh_pending
        finally:
            await plugin.on_unload()
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["dump", "write", "flush", "fsync", "replace"])
def test_atomic_failures_cleanup_and_preserve_destination(tmp_path, monkeypatch, failure):
    target = tmp_path / "state.json"
    target.write_text('{"old": true}')
    def fail(*args, **kwargs):
        raise OSError("original write error")
    if failure == "dump":
        monkeypatch.setattr(atomic.json, "dump", fail)
    elif failure in {"write", "flush"}:
        original_temporary = atomic.tempfile.NamedTemporaryFile

        class FailedFile:
            def __init__(self, handle):
                self.handle = handle

            def __getattr__(self, name):
                return fail if name == failure else getattr(self.handle, name)

        @contextmanager
        def failing_file(*args, **kwargs):
            with original_temporary(*args, **kwargs) as handle:
                yield FailedFile(handle)

        monkeypatch.setattr(atomic.tempfile, "NamedTemporaryFile", failing_file)
    elif failure == "fsync":
        monkeypatch.setattr(atomic.os, "fsync", fail)
    else:
        monkeypatch.setattr(Path, "replace", fail)
    with pytest.raises(OSError, match="original write error"):
        atomic.write_json_atomically(target, {"value": "x" * 1000})
    assert target.read_text(encoding="utf-8") == '{"old": true}'
    assert list(tmp_path.iterdir()) == [target]


def test_atomic_cleanup_failure_preserves_original_error_and_reports(tmp_path, monkeypatch, caplog):
    def fail_write(*args, **kwargs):
        raise OSError("original write error")
    def fail_cleanup(*args, **kwargs):
        raise PermissionError("cleanup error")
    monkeypatch.setattr(atomic.os, "fsync", fail_write)
    monkeypatch.setattr(Path, "unlink", fail_cleanup)
    with pytest.raises(OSError, match="original write error"):
        atomic.write_json_atomically(tmp_path / "state.json", {"value": 1})
    assert "cleanup failed" in caplog.text
    assert "PermissionError" in caplog.text


def test_following_save_waits_for_cancelled_callers_runtime_refresh(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        workspace = plugin._workspace_service
        entered, release = asyncio.Event(), asyncio.Event()
        original_apply = workspace.apply_settings
        refreshes = []

        async def first_refresh(values):
            if not refreshes:
                entered.set()
                await release.wait()
            await original_apply(values)
            refreshes.append(plugin.config.general.request_retry_count)

        monkeypatch.setattr(workspace, "apply_settings", first_refresh)
        first = asyncio.create_task(workspace.save_settings('{"general":{"request_retry_count":1}}', workspace.store.revision))
        try:
            await entered.wait()
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            committed_revision = workspace.store.revision
            second = asyncio.create_task(workspace.save_settings('{"general":{"request_retry_count":2}}', committed_revision))
            await asyncio.sleep(0)
            assert not second.done()
            assert workspace.store.revision == committed_revision
            release.set()
            result = await second
            assert result["saved"]
            assert refreshes == [1, 2]
            assert plugin.config.general.request_retry_count == 2
        finally:
            release.set()
            await workspace.close()
            await plugin.on_unload()
    asyncio.run(run())


def test_periodic_cleanup_remains_owned_until_the_writer_exits(make_plugin, monkeypatch):
    async def run():
        lifecycle = importlib.import_module(f"{_PACKAGE}.src.maimai_drawpic.application.workspace.lifecycle")
        plugin = make_plugin()
        await plugin.on_load()
        initial = plugin._workspace_cleanup_task
        initial.cancel()
        await asyncio.gather(initial, return_exceptions=True)
        tasks = plugin._workspace_service.tasks
        entered, release, finished = Event(), Event(), Event()
        cleanup = tasks.cleanup_storage

        def blocked(protected):
            entered.set()
            assert release.wait(5)
            result = cleanup(protected)
            finished.set()
            return result

        monkeypatch.setattr(tasks, "cleanup_storage", blocked)
        monkeypatch.setattr(lifecycle, "_CLEANUP_INTERVAL_SECONDS", 0)
        plugin._workspace_cleanup_task = asyncio.create_task(lifecycle.maintain_workspace(plugin))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            closing = asyncio.create_task(plugin.on_unload())
            await asyncio.sleep(0.02)
            assert tasks.lock.locked() and not closing.done()
            plugin._workspace_cleanup_task.cancel()
            await asyncio.sleep(0)
            assert tasks.lock.locked() and not closing.done()
            release.set()
            await asyncio.wait_for(closing, 3)
            assert finished.is_set() and not tasks.lock.locked()
        finally:
            release.set()
            if plugin._workspace_service is not None:
                await plugin.on_unload()
    asyncio.run(run())


def test_host_refresh_serializes_with_settings_save_and_is_drained_on_close(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        workspace = plugin._workspace_service
        entered, release = asyncio.Event(), asyncio.Event()
        original = workspace.refresh
        steps = []

        async def blocked():
            entered.set()
            await release.wait()
            await original()
            steps.append("host")

        monkeypatch.setattr(workspace, "refresh", blocked)
        refresh = asyncio.create_task(plugin.on_config_update("self", {}, "isolated"))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            revision = workspace.store.revision
            saving = asyncio.create_task(workspace.save_settings('{"general":{"request_retry_count":2}}', revision))
            await asyncio.sleep(0)
            refresh.cancel()
            with pytest.raises(asyncio.CancelledError):
                await refresh
            assert workspace.lock.locked() and not saving.done()
            assert workspace.store.revision == revision and not steps
            release.set()
            result = await asyncio.wait_for(saving, 5)
            assert result["saved"] and steps == ["host"]
            assert plugin.config.general.request_retry_count == 2 and not workspace.runtime_refresh_pending
            entered.clear()
            release.clear()
            again = asyncio.create_task(plugin.on_config_update("self", {}, "isolated"))
            await asyncio.wait_for(entered.wait(), 3)
            closing = asyncio.create_task(plugin.on_unload())
            await asyncio.sleep(0)
            assert not closing.done()
            release.set()
            await asyncio.wait_for(asyncio.gather(again, closing), 5)
            assert steps == ["host", "host"] and not workspace.lock.locked()
        finally:
            release.set()
            if plugin._workspace_service is not None:
                await plugin.on_unload()
    asyncio.run(run())


def test_log_redaction_never_enters_platform_disk_lock(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        workspace = plugin._workspace_service
        calls = []
        monkeypatch.setattr(workspace.store, "secrets", lambda: calls.append("disk") or [])
        path = plugin.ctx.paths.data_dir
        plugin._redactor.add(["OLD_EXAMPLE_VALUE"])
        plugin._redactor.add(["NEW_EXAMPLE_VALUE"])
        plugin.ctx.logger.warning("isolated log probe OLD_EXAMPLE_VALUE NEW_EXAMPLE_VALUE")
        await plugin.on_unload()
        assert not calls
        logs = "".join(file.read_text(encoding="utf8") for file in path.rglob("*.log"))
        assert "isolated log probe" in logs and "EXAMPLE_VALUE" not in logs

    asyncio.run(run())



@pytest.mark.parametrize("change", ["unload", "access", "disabled"])
def test_late_inbound_images_do_not_repopulate_cache(make_plugin, monkeypatch, change):
    from test_message_image_integrity import attachment, message

    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        images = importlib.import_module(f"{_PACKAGE}.src.maimai_drawpic.interfaces.chat.message_images")
        original = images._index_message_images
        entered, release = Event(), Event()

        def blocked(*args):
            entered.set()
            assert release.wait(5)
            return original(*args)

        packet = message("new", attachment("green"))
        packet["message_info"] = {"user_info": {"user_id": "2345"}}
        try:
            if change == "disabled":
                plugin.config.plugin.enabled = False
                await plugin.handle_source_image_cache(message=packet, stream_id="room")
            else:
                await images.cache_source_image_from_message("room", message("old", attachment("red")))
                monkeypatch.setattr(images, "_index_message_images", blocked)
                pending = asyncio.create_task(plugin.handle_source_image_cache(message=packet, stream_id="room"))
                assert await asyncio.to_thread(entered.wait, 3)
                if change == "unload":
                    await plugin.on_unload()
                else:
                    service = plugin._workspace_service
                    result = await service.save_settings(
                        '{"general":{"private_access_mode":"blacklist","private_access_ids":["2345"]}}',
                        service.store.revision,
                    )
                    assert result["saved"]
                release.set()
                await asyncio.wait_for(pending, 3)
            assert not images.find_all_cached_source_images("room", "new")
            assert not images.find_all_cached_source_images("room", "old")
        finally:
            release.set()
            if plugin._workspace_service is not None:
                await plugin.on_unload()
            images.clear_source_image_cache()

    asyncio.run(run())


def test_persistence_error_does_not_skip_independent_stores_or_leak_logger(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        logs = plugin._workspace_service.logs
        saved = []

        def fail():
            raise OSError("cannot write preferences")

        monkeypatch.setattr(plugin._require_session_store(), "save", fail)
        monkeypatch.setattr(plugin._task_store, "save", lambda: saved.append("tasks"))
        monkeypatch.setattr(plugin._usage_store, "save", lambda: saved.append("quota"))
        try:
            with pytest.raises(OSError, match="cannot write preferences"):
                await plugin.on_unload()
            assert saved == ["tasks", "quota"]
            assert plugin._redactor not in plugin.ctx.logger.filters
            assert logs.queue_handler not in plugin.ctx.logger.handlers
        finally:
            plugin.ctx.logger.removeFilter(plugin._redactor)

    asyncio.run(run())


def test_repeated_unload_cancellation_still_flushes_each_store_once(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        entered, release = Event(), Event()
        saved = []

        def block():
            entered.set()
            assert release.wait(5)
            saved.append("preferences")

        monkeypatch.setattr(plugin._require_session_store(), "save", block)
        monkeypatch.setattr(plugin._task_store, "save", lambda: saved.append("tasks"))
        monkeypatch.setattr(plugin._usage_store, "save", lambda: saved.append("quota"))
        pending = asyncio.create_task(plugin.on_unload())
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            for _ in range(2):
                pending.cancel()
                await asyncio.sleep(0)
                assert not pending.done()
            duplicate = asyncio.create_task(plugin.on_unload())
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(pending, 3)
            await asyncio.wait_for(duplicate, 3)
            await plugin.on_unload()
            assert saved == ["preferences", "tasks", "quota"]
            assert plugin._redactor not in plugin.ctx.logger.filters
            assert plugin._workspace_service is None
        finally:
            release.set()
            plugin.ctx.logger.removeFilter(plugin._redactor)

    asyncio.run(run())


def test_shutdown_timeout_does_not_skip_another_service_or_write_early(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        original = plugin._require_draw_service()
        await plugin._workspace_service.refresh()
        current = plugin._require_draw_service()
        assert current is not original
        steps = []

        async def timeout():
            steps.append("timeout")
            raise RuntimeError("任务结算未完成")

        async def cancel():
            steps.append("cancel")

        with monkeypatch.context() as patch:
            patch.setattr(original, "cancel_submissions", timeout)
            patch.setattr(current, "cancel_background_tasks", cancel)
            patch.setattr(plugin, "_save_runtime_state", lambda: steps.append("persist"))
            with pytest.raises(RuntimeError, match="任务结算未完成"):
                await plugin.on_unload()
            assert steps == ["timeout", "cancel"]
            assert plugin._redactor in plugin.ctx.logger.filters
            assert plugin._workspace_service is not None
        await plugin.on_unload()
        assert plugin._redactor not in plugin.ctx.logger.filters

    asyncio.run(run())


def test_failed_writes_are_all_reported_and_can_be_retried(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()

        def fail_write():
            raise PermissionError("synthetic write failure")

        with monkeypatch.context() as patch:
            patch.setattr(plugin._task_store, "save", fail_write)
            patch.setattr(plugin._usage_store, "save", fail_write)
            with pytest.raises(ExceptionGroup) as failure:
                await plugin.on_unload()
            assert len(failure.value.exceptions) == 2
            assert all(isinstance(item, PermissionError) for item in failure.value.exceptions)
        original = plugin._task_store.save
        calls = []

        def retry():
            calls.append("retried")
            original()

        monkeypatch.setattr(plugin._task_store, "save", retry)
        await plugin.on_unload()
        assert calls == ["retried"]
        assert plugin._redactor not in plugin.ctx.logger.filters

    asyncio.run(run())


def test_workspace_bootstrap_keeps_providers_and_routes_on_one_revision(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin(False)
        await plugin.on_load()
        workspace = plugin._workspace_service
        revision = workspace.store.revision
        entered, release = Event(), Event()
        read = workspace.tasks.references.snapshot

        def pause_gallery():
            entered.set()
            assert release.wait(5)
            return read()

        monkeypatch.setattr(workspace.tasks.references, "snapshot", pause_gallery)
        try:
            reading = asyncio.create_task(workspace.bootstrap())
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                saving = asyncio.create_task(workspace.save_provider(
                    '{"kind":"openai","name":"Example","config":{"api_key":"fixture-key","models":["example"]}}',
                    revision,
                ))
                await asyncio.sleep(0)
                assert workspace.lock.locked() and workspace._transaction is None
            finally:
                release.set()
            first, saved = await asyncio.gather(reading, saving)
            assert first["revision"] == revision and not first["config_update_pending"]
            assert not first["providers"] and not first["models"]
            current = await workspace.bootstrap()
            assert current["revision"] == saved["revision"] > revision
            assert current["providers"][0]["name"] == "Example"
            assert current["models"][0]["name"] == "Example/example"
        finally:
            await plugin.on_unload()

    asyncio.run(run())
