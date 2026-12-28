"""在插件生命周期中组装与释放工作台资源。"""

from pathlib import Path
from typing import Any, List
import asyncio

from ...infrastructure.observability.logging import WorkspaceLogStore
from ...infrastructure.concurrency import run_owned_thread, wait_owned
from .service import WorkspaceService
from .tasks import WorkspaceTaskService
from ...interfaces.chat.message_images import _evict_expired_source_image_cache, clear_source_image_cache
from ..drawing import DrawService
from ...infrastructure.storage.platforms import WorkspaceConfigStore, host_config
from ...infrastructure.storage.results import ImageResultStore


_CLEANUP_INTERVAL_SECONDS = 600


def active_services(plugin: Any) -> List[DrawService]:
    with plugin._service_lifecycle_lock:
        return list(plugin._draw_services)


async def prepare_workspace(plugin: Any, config_path: Path) -> None:
    raw = plugin.get_plugin_config_data()
    store = WorkspaceConfigStore(plugin.ctx.paths.data_dir, config_path)
    recovery_backup = await run_owned_thread(store.initialize, raw)
    if recovery_backup is not None:
        plugin.ctx.logger.warning(
            "已备份并移除已知升级错误生成的 TOML 默认配置，继续使用工作台 JSON；backup=%s", recovery_backup
        )
    plugin._redactor.add(await asyncio.to_thread(store.secrets))
    plugin._platform_store = store
    plugin._effective_config = await asyncio.to_thread(store.effective_config, raw)
    plugin._result_store = ImageResultStore(
        plugin.ctx.paths.data_dir,
        runtime_dir=plugin.ctx.paths.runtime_dir,
        protected_tasks=lambda: {
            task.get_name().removeprefix("maimai-drawpic:")
            for service in active_services(plugin)
            for task in tuple(service.background_tasks)
        },
    )
    limits = plugin.config.plugin
    await run_owned_thread(plugin._result_store.configure_limits, limits.image_cache_max_mb, limits.upload_cache_max_mb)
    plugin.set_plugin_config(host_config(raw))


async def refresh_runtime(plugin: Any) -> None:
    plugin._redactor.add(await asyncio.to_thread(plugin._platform_store.secrets))
    plugin._redactor.add_config(plugin.get_plugin_config_data())
    previous = plugin.config.general
    plugin._effective_config = await asyncio.to_thread(
        plugin._platform_store.effective_config, plugin.get_plugin_config_data()
    )
    current = plugin.config.general
    limits = plugin.config.plugin
    if (
        not limits.enabled or previous.group_access_mode != current.group_access_mode
        or previous.private_access_mode != current.private_access_mode
        or previous.group_access_ids != current.group_access_ids
        or previous.private_access_ids != current.private_access_ids
    ):
        clear_source_image_cache()
    await run_owned_thread(
        plugin._result_store.configure_limits, limits.image_cache_max_mb, limits.upload_cache_max_mb
    )
    if plugin._workspace_service is not None:
        workspace = plugin._workspace_service
        await run_owned_thread(workspace.logs.configure_limit, limits.log_max_mb)
        protected = {
            task.get_name().removeprefix("maimai-drawpic:")
            for service in active_services(plugin)
            for task in tuple(service.background_tasks)
        }
        async with workspace.tasks.lock:
            await run_owned_thread(workspace.tasks.cleanup_storage, protected)
    await run_owned_thread(plugin._refresh_services)


async def attach_workspace(plugin: Any) -> None:
    async def apply_settings(values):
        del values
        await refresh_runtime(plugin)

    pending_log_store = asyncio.create_task(asyncio.to_thread(
        WorkspaceLogStore, plugin.ctx.paths.data_dir, plugin.ctx.logger, plugin._redactor.known_values,
        plugin.config.plugin.log_max_mb,
    ))
    try:
        log_store = await asyncio.shield(pending_log_store)
    except asyncio.CancelledError:
        log_store = await wait_owned(pending_log_store)
        await run_owned_thread(log_store.close)
        raise
    tasks = WorkspaceTaskService(
        ctx=plugin.ctx,
        data_dir=plugin.ctx.paths.data_dir,
        task_store=plugin._task_store,
        results=plugin._result_store,
        get_config=lambda: plugin.config,
        get_service=plugin._require_draw_service,
        submit_chat=plugin._start_background_image_request,
        active_services=lambda: active_services(plugin),
        require_ready=lambda revision: plugin._workspace().require_submission_ready(revision),
    )
    try:
        await run_owned_thread(tasks.initialize)
    except BaseException:
        await run_owned_thread(log_store.close)
        raise
    plugin._workspace_service = WorkspaceService(
        ctx=plugin.ctx,
        store=plugin._platform_store,
        tasks=tasks,
        logs=log_store,
        get_config=lambda: plugin.config,
        apply_settings=apply_settings,
        refresh=lambda: refresh_runtime(plugin),
    )

    for warning in plugin._platform_store.configuration_warnings:
        plugin.ctx.logger.warning("%s", warning)
    for repair in plugin._platform_store.identifier_repairs:
        plugin.ctx.logger.warning("已自动修复旧模型配置：%s。原配置备份位于插件数据目录下的 migration_backups 文件夹。", repair)
    plugin._workspace_cleanup_task = asyncio.create_task(maintain_workspace(plugin), name="drawpic-storage-cleanup")


async def maintain_workspace(plugin: Any) -> None:
    while True:
        await asyncio.sleep(_CLEANUP_INTERVAL_SECONDS)
        _evict_expired_source_image_cache()
        workspace = plugin._workspace_service
        if workspace is None:
            return
        protected = {
            task.get_name().removeprefix("maimai-drawpic:")
            for service in active_services(plugin)
            for task in service.background_tasks
        }
        try:
            async with workspace.tasks.lock:
                counts = await run_owned_thread(workspace.tasks.cleanup_storage, protected)
            if any(counts.values()):
                plugin.ctx.logger.debug("已清理过期运行产物: inputs=%s results=%s", counts["inputs"], counts["results"])
        except (OSError, ValueError):
            plugin.ctx.logger.exception("清理运行产物失败")


def stop_workspace_admissions(plugin: Any) -> None:
    """关闭注册和接单，立即通知所有在途提交及绘图，不等待慢速配置事务。"""
    with plugin._service_lifecycle_lock:
        plugin._closing = True
        services = list(plugin._draw_services)
    if plugin._workspace_service is not None:
        plugin._workspace_service.close_admission()
    for service in services:
        service.close_admission()
    clear_source_image_cache()


async def close_workspace(plugin: Any, *, persist: bool = False) -> None:
    if not plugin._closing:
        stop_workspace_admissions(plugin)
    services = active_services(plugin)
    if plugin._workspace_service is not None:
        await plugin._workspace_service.close()
    if plugin._workspace_cleanup_task is not None:
        plugin._workspace_cleanup_task.cancel()
        await asyncio.gather(plugin._workspace_cleanup_task, return_exceptions=True)
        plugin._workspace_cleanup_task = None
    # 一项服务等待本地工作线程时，也要立即通知其余服务停止。所有服务
    # 退出后才能保存任务和额度；仍有活动任务则保留所有权，交由宿主重试。
    submissions = await asyncio.gather(*(item.cancel_submissions() for item in services), return_exceptions=True)
    drawings = await asyncio.gather(*(item.cancel_background_tasks() for item in services), return_exceptions=True)
    failures: List[Exception] = []
    for result in (*submissions, *drawings):
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, Exception):
            failures.append(result)
    if len(failures) == 1:
        raise failures[0]
    if failures:
        raise ExceptionGroup("绘图服务尚未全部退出", failures)
    release_logs = True
    try:
        # 所有收尾写入完成后再关闭日志，初始化失败时绝不写回尚未读完的数据。
        if persist:
            await run_owned_thread(plugin._save_runtime_state)
    except Exception:
        # 已知终态仅在内存中时保留工作台查询、诊断和重试能力。
        release_logs = not await asyncio.to_thread(plugin._task_store.has_pending_terminal)
        raise
    finally:
        if release_logs and plugin._workspace_service is not None:
            await run_owned_thread(plugin._workspace_service.logs.close)
            plugin._workspace_service = None
