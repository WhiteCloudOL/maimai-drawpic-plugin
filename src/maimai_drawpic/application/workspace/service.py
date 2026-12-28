"""绘图工作台的配置、模型、会话和预设业务边界。"""

from maibot_sdk.config import generate_plugin_config_schema
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, TypeVar
import asyncio

from ...domain.configuration.models import DrawpicConfig, StylePresetConfig
from ...domain.configuration.types import is_generation_task
from ...domain.task_errors import TaskRequestError
from ...domain.configuration.references import ReferenceWorkspaceSchema
from ...domain.configuration.tool_prompts import ToolPromptWorkspaceSchema
from ...domain.configuration.review_templates import REVIEW_FORMAT
from ...domain.models.novelai_catalog import NOVELAI_PRESET_HINT, NOVELAI_PRESET_MODELS
from ...domain.models.minimax_profiles import MINIMAX_MODELS, MINIMAX_PRESET_HINT
from ...infrastructure.concurrency import run_owned_thread
from ...infrastructure.storage.platforms import (
    PLATFORM_DEFAULT_NAMES,
    PLATFORM_NAMES,
    WorkspaceConfigStore,
    _mask_secrets,
    _validate_fields,
    parse_json_object,
)
from ..access import require_integration_api
from .tasks import WorkspaceTaskService
from ...infrastructure.storage.settings import merge_workspace_settings, workspace_config
from ...infrastructure.providers.model_discovery import DISCOVERY_HINTS, DISCOVERY_KINDS, discovery_origin, fetch_models


T = TypeVar("T")


def _browser_integers(value: Any) -> Any:
    """通过十进制字符串传递超出 JavaScript 安全范围的配置整数。"""
    if type(value) is int and abs(value) > 9007199254740991:
        return str(value)
    if isinstance(value, dict):
        return {key: _browser_integers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_browser_integers(item) for item in value]
    return value


class WorkspaceService:
    def __init__(
        self,
        *,
        ctx: Any,
        store: WorkspaceConfigStore,
        tasks: WorkspaceTaskService,
        logs: Any,
        get_config: Callable,
        apply_settings: Callable,
        refresh: Callable,
    ) -> None:
        self.ctx, self.store, self.tasks, self.logs = ctx, store, tasks, logs
        self.get_config, self.apply_settings, self.refresh = get_config, apply_settings, refresh
        self.lock = asyncio.Lock()
        self._transaction: asyncio.Task | None = None
        self._closing = False
        self.runtime_refresh_pending = False
        self._active_revision = store.revision

    def require_integration(self, operation: str) -> None:
        # 关闭联动一经保存就生效。重新开启须等运行时也已切换到新配置。
        require_integration_api(
            self.get_config().general, self.ctx.logger, operation,
            saved_enabled=self.store.settings.values["general"]["integration_api_enabled"],
        )

    def require_submission_ready(self, revision: Optional[int] = None) -> int:
        """提交前再次确认采用的模型、审核和权限仍然属于同一次配置。"""
        if self.runtime_refresh_pending or self._active_revision != self.store.revision:
            raise TaskRequestError(
                "CONFIG_REFRESH_PENDING", "绘图设置尚未生效，请稍后重试。若仍无法绘图，请重新加载插件", retry_submit=True,
            )
        if revision is not None and self._active_revision != revision:
            raise TaskRequestError(
                "CONFIG_REVISION_CONFLICT", "绘图设置已更新，请确认后重新提交", retry_submit=True,
            )
        if not self.get_config().plugin.enabled:
            raise ValueError("绘图插件已停用，请先启用插件")
        return self._active_revision

    async def _run_transaction(self, operation: Callable[[], Awaitable[T]], *, integration: str = "") -> T:
        # Acquire before spawning: cancelled waiters never become detached writes,
        # and at most one transaction owns the lock and worker lifecycle.
        await self.lock.acquire()
        if self._closing:
            self.lock.release()
            raise RuntimeError("工作台正在关闭，不能保存配置")

        async def complete() -> T:
            try:
                if integration:
                    self.require_integration(integration)
                return await operation()
            finally:
                self.lock.release()

        task = asyncio.create_task(complete(), name="drawpic-config-commit")
        self._transaction = task

        def settled(done):
            if self._transaction is done:
                self._transaction = None
            # A caller may have left. Always retrieve and report failures without
            # leaking exception contents or claiming an uncommitted write saved.
            if not done.cancelled() and done.exception() is not None:
                self.ctx.logger.warning("配置事务失败: error_type=%s", type(done.exception()).__name__)

        task.add_done_callback(settled)
        return await asyncio.shield(task)

    async def reload_host_configuration(self, save_preferences: Callable[[], None]) -> None:
        """宿主热重载与工作台保存共用刷新顺序和卸载边界。"""
        async def reload() -> None:
            self.runtime_refresh_pending = True
            await self.refresh()
            await run_owned_thread(save_preferences)
            self._active_revision = self.store.revision
            self.runtime_refresh_pending = False

        await self._run_transaction(reload)

    def close_admission(self) -> None:
        self._closing = True

    async def close(self) -> None:
        """停止接收新的保存请求，等待已受理事务完成。"""
        self.close_admission()
        task = self._transaction
        if task is not None:
            await asyncio.shield(asyncio.gather(task, return_exceptions=True))

    def models(self) -> Dict[str, Any]:
        router = self.tasks.get_service().router
        default_model, default_model_error = "", ""
        names = router.get_all_models()
        if names:
            try:
                default_model = router.resolve_default_model()
            except ValueError as exc:
                default_model_error = str(exc)
        models = []
        for model in names:
            draw = router.evaluate_model_task_capability(model, "draw")
            edit = router.evaluate_model_task_capability(model, "edit_image")
            api_edit_reason = edit.reason
            if edit.allowed:
                try:
                    router.validate_local_source_images(model)
                except ValueError as exc:
                    api_edit_reason = str(exc)
            maximum = router.get_max_source_images(model) if edit.allowed else 0
            models.append({
                **router.describe_model(model),
                "draw": draw.allowed,
                "draw_reason": draw.reason,
                "edit_image": edit.allowed,
                "edit_reason": edit.reason,
                "api_edit_image": edit.allowed and not api_edit_reason,
                "api_edit_reason": api_edit_reason,
                "max_source_images": min(8, maximum) if maximum is not None else 8,
            })
        return {
            "models": models,
            "default_model": default_model,
            "default_model_error": default_model_error,
        }

    async def _llm_tasks(self) -> List[str]:
        """只在加载工作台时获取任务组，绘图时直接按保存的任务名调用。"""
        try:
            async with asyncio.timeout(2):
                names = await self.ctx.llm.get_available_models()
        except Exception as exc:
            self.ctx.logger.warning("无法读取 MaiBot 模型任务组: error_type=%s", type(exc).__name__)
            return []
        return list(dict.fromkeys(name for name in names if isinstance(name, str) and is_generation_task(name)))

    async def bootstrap(self) -> Dict[str, Any]:
        llm_tasks = await self._llm_tasks()
        # 保存过程中允许查询进度。这类响应始终标记为过渡状态。
        if self._transaction is not None:
            return await asyncio.to_thread(self._build_snapshot, llm_tasks, True)
        # 同一份工作台数据中的平台、运行时路由和图库必须来自同一轮配置。
        async with self.lock:
            return await run_owned_thread(self._build_snapshot, llm_tasks, False)

    def _build_snapshot(self, llm_tasks: List[str], updating: bool) -> Dict[str, Any]:
        snapshot = self.store.public_snapshot()
        config = snapshot["settings"]
        config.pop("plugin", None)
        defaults = workspace_config(DrawpicConfig().model_dump(mode="json"))
        defaults.pop("plugin", None)
        schema = self.store.schema()
        schema["sections"].pop("plugin", None)
        schema["sections"].pop("proxy", None)
        reference_schema = generate_plugin_config_schema(ReferenceWorkspaceSchema)["sections"]
        prompt_schema = generate_plugin_config_schema(ToolPromptWorkspaceSchema)["sections"]
        bindings = reference_schema["bindings"]["fields"]["reference_bindings"]
        schema["sections"]["style"]["fields"]["presets"]["item_fields"]["reference_bindings"].update(
            item_type="object", item_fields=bindings["item_fields"],
        )
        return _browser_integers({
            **snapshot,
            "llm_tasks": llm_tasks,
            "config_update_pending": updating,
            "runtime_refresh_pending": self.runtime_refresh_pending or updating,
            "settings": config,
            "defaults": _mask_secrets(defaults),
            "schema": schema,
            "reference_fields": reference_schema["references"]["fields"],
            "tool_prompt_fields": prompt_schema["tool_prompts"]["fields"],
            "review_output_format": REVIEW_FORMAT["zh-CN"].strip(),
            "reference_assets": self.tasks.references.snapshot(),
            "catalog": [
                {
                    "kind": key,
                    "name": name,
                    "default_name": PLATFORM_DEFAULT_NAMES[key],
                    "model_discovery": key in DISCOVERY_KINDS,
                    "model_discovery_hint": DISCOVERY_HINTS.get(key, ""),
                    "model_presets": list(NOVELAI_PRESET_MODELS) if key == "novelai" else list(MINIMAX_MODELS) if key == "minimax" else [],
                    "model_presets_hint": NOVELAI_PRESET_HINT if key == "novelai" else MINIMAX_PRESET_HINT if key == "minimax" else "",
                    "defaults": _mask_secrets(self.store.platform_model(key)().model_dump(mode="json")),
                }
                for key, name in PLATFORM_NAMES.items()
            ],
            **self.models(),
            "presets": config["style"]["presets"],
            "proxy_password_set": bool(self.get_config().proxy.password),
        })

    async def _refresh_committed(self, values: Dict[str, Any] | None = None) -> Dict[str, Any]:
        status = {"saved": True, "revision": self.store.revision, "recovery_pending": self.store.recovery_pending}
        warnings = []
        if self.store.recovery_pending:
            warnings.append("配置已保存，文件同步尚未完成；下次保存或重新加载插件时将先恢复已提交事务")
        self.runtime_refresh_pending = True
        try:
            if values is None:
                await self.refresh()
            else:
                await self.apply_settings(values)
        except Exception as exc:
            # 持久化已经成功。不得让运行时刷新故障把成功提交误报为保存失败。
            status["runtime_refresh_pending"] = True
            warnings.append("配置已保存，但运行时刷新未完成，请重新加载插件后检查")
            self.ctx.logger.warning("配置已保存但运行时刷新失败: error_type=%s", type(exc).__name__)
        else:
            self._active_revision = self.store.revision
            self.runtime_refresh_pending = False
        if warnings:
            status["warning"] = "；".join(warnings)
        return status

    async def discover_models(self, provider_json: str) -> Dict[str, Any]:
        payload = parse_json_object(provider_json)
        async with self.lock:
            values = await asyncio.to_thread(self.store.model_discovery_config, payload)
            kind = payload["kind"]
            draft = payload.get("config", {})
            if (kind in DISCOVERY_KINDS and payload.get("id") and "base_url" in draft
                    and values.get("api_key") and not draft.get("api_key", "").strip()):
                saved = await asyncio.to_thread(
                    self.store.model_discovery_config, {"id": payload["id"], "kind": kind},
                )
                if discovery_origin(kind, values) != discovery_origin(kind, saved):
                    raise ValueError("服务地址已变更，请填写新地址的 API Key 或确认保存平台后再获取模型")
        proxy = self.tasks.get_service().router._get_proxy_settings(kind)
        return await fetch_models(kind, values, proxy)

    async def save_provider(self, provider_json: str, revision: int) -> Dict[str, Any]:
        return await self._run_transaction(lambda: self._save_provider(provider_json, revision))

    async def delete_provider(self, provider_id: str, revision: int) -> Dict[str, Any]:
        return await self._run_transaction(lambda: self._delete_provider(provider_id, revision))

    async def set_provider_enabled(self, provider_id: str, enabled: bool, revision: int) -> Dict[str, Any]:
        return await self._run_transaction(lambda: self._set_provider_enabled(provider_id, enabled, revision))

    async def save_settings(self, config_json: str, revision: int) -> Dict[str, Any]:
        return await self._run_transaction(lambda: self._save_settings(config_json, revision))

    async def presets(self, operation: str = "list", name: str = "", preset_json: str = "",
                      confirm_multi_reference: bool = False) -> Dict[str, Any]:
        if not isinstance(operation, str) or not isinstance(name, str):
            raise ValueError("预设操作和名称必须为文本")
        if operation in {"list", "get"}:
            async with self.lock:
                self.require_integration("drawpic_presets")
                return await self._presets(operation, name, preset_json, confirm_multi_reference)
        return await self._run_transaction(
            lambda: self._presets(operation, name, preset_json, confirm_multi_reference), integration="drawpic_presets",
        )

    async def update_reference(self, operation: str, revision: int, values: Dict[str, Any],
                               raw: Optional[bytes] = None) -> Dict[str, Any]:
        return await self._run_transaction(lambda: self._update_reference(operation, revision, values, raw))

    async def _update_reference(self, operation: str, revision: int, values: Dict[str, Any],
                                raw: Optional[bytes] = None) -> Dict[str, Any]:
        if values.keys() - {"asset_id", "name", "tags", "kind", "position", "prompt"}:
            raise ValueError("参考图片包含未知字段")
        config = await asyncio.to_thread(self.store.effective_config, self.get_config().model_dump(mode="json"))
        referenced = list(config.general.references.self_reference_ids)
        referenced.extend(binding.asset_id for preset in config.style.presets for binding in preset.reference_bindings)
        if operation == "delete":
            await asyncio.to_thread(self.store.require_reference_deletion_safe)
        return await asyncio.to_thread(self.tasks.references.update, operation=operation, revision=revision,
                                       raw=raw, referenced_ids=referenced, **values)

    async def _save_provider(self, provider_json: str, revision: int) -> Dict[str, Any]:
        payload = parse_json_object(provider_json)
        result = await asyncio.to_thread(self.store.save_provider, payload, revision)
        result.update(await self._refresh_committed())
        self.ctx.logger.info("平台配置已保存: platform_id=%s kind=%s", result["id"], payload["kind"])
        return result

    async def _delete_provider(self, provider_id: str, revision: int) -> Dict[str, Any]:
        await asyncio.to_thread(self.store.delete_provider, provider_id, revision)
        status = await self._refresh_committed()
        self.ctx.logger.info("平台配置已移除: platform_id=%s", provider_id)
        return {"deleted": True, **status}

    async def _set_provider_enabled(self, provider_id: str, enabled: bool, revision: int) -> Dict[str, Any]:
        await asyncio.to_thread(self.store.set_provider_enabled, provider_id, enabled, revision)
        status = await self._refresh_committed()
        self.ctx.logger.info("平台启用状态已保存: platform_id=%s enabled=%s", provider_id, enabled)
        return {"enabled": enabled, **status}

    async def _save_settings(self, config_json: str, revision: int) -> Dict[str, Any]:
        values = parse_json_object(config_json)
        # 旧页面可能仍回传宿主字段；明确忽略这些已移出工作台的字段，避免阻止绘图设置保存。
        if values.keys() - {"plugin", "proxy", "general", "style", "clear_proxy_password", "clear_deepseek_api_key"}:
            raise ValueError("工作台配置包含未知分类")
        clear_key = values.pop("clear_deepseek_api_key", False)
        if type(clear_key) is not bool:
            raise ValueError("清除 DeepSeek 密钥必须为布尔值")
        values = workspace_config(values)
        if revision != self.store.revision:
            raise ValueError("配置已更新，请刷新后保存")
        # 上次配置可能已写盘但运行时未刷新。以本次修订对应的持久配置为准。
        current = await asyncio.to_thread(self.store.settings_snapshot)
        if clear_key or "references" in values.get("general", {}):
            references = values.setdefault("general", {}).setdefault("references", {})
            if not isinstance(references, dict):
                raise ValueError("参考设置必须为对象")
            saved_refs = current["general"]["references"]
            if "self_reference_ids" in references and references["self_reference_ids"] != saved_refs["self_reference_ids"]:
                references.setdefault("multi_reference_confirmed", False)
            supplied_key = references.get("deepseek_api_key", "")
            if not isinstance(supplied_key, str) or len(supplied_key) > 512:
                raise ValueError("DeepSeek API Key 必须为 512 字符以内的文本")
            if clear_key:
                references["deepseek_api_key"] = ""
            elif not supplied_key.strip():
                references.pop("deepseek_api_key", None)
            else:
                references["deepseek_api_key"] = supplied_key.strip()
        checked = DrawpicConfig.model_validate(merge_workspace_settings(current, values))
        await self._validate_reference_assets(checked)
        updated = await asyncio.to_thread(self.store.save_common, values, current, revision)
        status = await self._refresh_committed(updated)
        review = updated["general"]
        self.ctx.logger.info("绘图设置已保存: revision=%s runtime_refresh_pending=%s", self.store.revision, self.runtime_refresh_pending)
        if any(current["general"][key] != value for key, value in review.items()
               if key.startswith(("prompt_review_", "image_review_"))):
            self.ctx.logger.debug(
                "审核配置已保存: revision=%s runtime_refresh_pending=%s "
                "prompt_enabled=%s prompt_model=%s prompt_timeout_seconds=%s prompt_retry_count=%s "
                "image_enabled=%s image_model=%s image_timeout_seconds=%s image_retry_count=%s",
                self.store.revision, self.runtime_refresh_pending,
                review["prompt_review_enabled"], review["prompt_review_model"],
                review["prompt_review_timeout_seconds"], review["prompt_review_retry_count"],
                review["image_review_enabled"], review["image_review_model"],
                review["image_review_timeout_seconds"], review["image_review_retry_count"],
            )
        if current["general"]["sync_generated_images_to_history"] != review["sync_generated_images_to_history"]:
            self.ctx.logger.info(
                "生成图片历史同步设置已保存: revision=%s runtime_refresh_pending=%s enabled=%s",
                self.store.revision, self.runtime_refresh_pending, review["sync_generated_images_to_history"],
            )
        access_fields = (
            "integration_api_enabled", "group_access_mode", "group_access_ids",
            "private_access_mode", "private_access_ids",
        )
        if any(current["general"][key] != review[key] for key in access_fields):
            self.ctx.logger.info(
                "联动与会话访问设置已保存: revision=%s runtime_refresh_pending=%s api_enabled=%s "
                "group_mode=%s group_count=%s private_mode=%s private_count=%s",
                self.store.revision, self.runtime_refresh_pending, review["integration_api_enabled"],
                review["group_access_mode"], len(review["group_access_ids"]),
                review["private_access_mode"], len(review["private_access_ids"]),
            )
        return status

    async def _validate_reference_assets(self, config: DrawpicConfig) -> None:
        refs = config.general.references
        names = [preset.name.strip().casefold() for preset in config.style.presets]
        if len(names) != len(set(names)) or any(not name or len(name) > 80 for name in names) or len(names) > 100:
            raise ValueError("预设名称必须非空、唯一且不超过 80 字符，最多 100 条")
        for name, kind in ((config.style.default_style, "text_to_image"),
                           (config.style.default_image_edit_preset, "image_to_image")):
            if name:
                preset = next((preset for preset in config.style.presets if preset.name.casefold() == name.casefold()), None)
                if preset is None or not preset.enabled or preset.preset_type != kind:
                    raise ValueError("默认预设不存在、已停用或类型不符，请重新选择")
        if len(refs.self_reference_ids) > 8:
            raise ValueError("自我参考最多选择 8 张图片")
        if refs.self_reference_enabled and len(refs.self_reference_ids) > 1 and not refs.multi_reference_confirmed:
            raise ValueError("请先确认所用模型支持自我多图配置")

        def bindings(values: DrawpicConfig) -> Dict[Tuple[str, str], bool]:
            own = values.general.references
            used = {(key, "self"): own.self_reference_enabled for key in own.self_reference_ids}
            for preset in values.style.presets:
                active = values.style.image_edit_presets_enabled and preset.enabled
                for binding in preset.reference_bindings:
                    key = (binding.asset_id, "preset")
                    used[key] = active or used.get(key, False)
            return used

        # 仅检查新增绑定和刚启用的图片。关闭功能、修改无关设置不应因旧文件损坏而被阻断。
        baseline = (DrawpicConfig.model_validate(await asyncio.to_thread(self.store.settings_snapshot))
                    if self.runtime_refresh_pending else self.get_config())
        previous = bindings(baseline)
        changed = {key: active for key, active in bindings(config).items()
                   if key not in previous or active and not previous[key]}
        if changed:
            await asyncio.to_thread(self.tasks.references.validate_bindings, changed)

    async def _presets(self, operation: str = "list", name: str = "", preset_json: str = "",
                       confirm_multi_reference: bool = False) -> Dict[str, Any]:
        if type(confirm_multi_reference) is not bool or confirm_multi_reference and operation != "save":
            raise ValueError("多图确认仅用于保存预设，且必须为布尔值")
        if operation not in {"list", "get", "save", "delete"} or len(name) > 80:
            raise ValueError("预设操作或名称无效")
        snapshot = await asyncio.to_thread(self.store.public_snapshot)
        current = snapshot["settings"]
        presets = current["style"]["presets"]
        target = next((item for item in presets if item["name"].casefold() == name.casefold()), None)

        def listed() -> Dict[str, Any]:
            return {"presets": presets, "default_style": current["style"]["default_style"],
                    "image_edit_presets_enabled": current["style"]["image_edit_presets_enabled"],
                    "default_image_edit_preset": current["style"]["default_image_edit_preset"]}

        if operation == "list":
            return listed()
        if operation == "get":
            if target is None:
                raise ValueError("预设不存在")
            return {"preset": target}
        if operation == "delete":
            if target is None:
                raise ValueError("预设不存在")
            presets.remove(target)
            if current["style"]["default_style"].casefold() == name.casefold():
                current["style"]["default_style"] = ""
            if current["style"]["default_image_edit_preset"].casefold() == name.casefold():
                current["style"]["default_image_edit_preset"] = ""
        else:
            incoming = parse_json_object(preset_json)
            combined = {**(target or {}), **incoming}
            if confirm_multi_reference:
                combined["multi_reference_confirmed"] = True
            old_bindings = target["reference_bindings"] if target else []
            new_bindings = combined.get("reference_bindings", [])
            if not isinstance(new_bindings, list):
                raise ValueError("参考图片必须为列表")
            confirmed = combined.get("multi_reference_confirmed", False)
            if not confirm_multi_reference and ((confirmed and (not target or not target["multi_reference_confirmed"])) or new_bindings != old_bindings and (len(new_bindings) > 1 or confirmed)):
                raise TaskRequestError("MULTI_REFERENCE_CONFIRMATION_REQUIRED", "请先确认所用模型支持此多图配置")
            preset = _validate_fields(StylePresetConfig, combined)
            if not preset["name"].strip() or len(preset["name"]) > 80 or len(presets) >= 100 and target is None:
                raise ValueError("预设名称必须为 1～80 个字符，最多保存 100 个预设")
            if target is not None:
                if any(
                    item is not target and item["name"].casefold() == preset["name"].casefold() for item in presets
                ):
                    raise ValueError("已有同名预设")
                if current["style"]["default_style"].casefold() == target["name"].casefold():
                    current["style"]["default_style"] = preset["name"]
                if current["style"]["default_image_edit_preset"].casefold() == target["name"].casefold():
                    current["style"]["default_image_edit_preset"] = preset["name"]
                presets[presets.index(target)] = preset
            else:
                if any(item["name"].casefold() == preset["name"].casefold() for item in presets):
                    raise ValueError("已有同名预设")
                presets.append(preset)
        await self._validate_reference_assets(DrawpicConfig.model_validate(current))
        updated = await asyncio.to_thread(self.store.save_common, {"style": current["style"]}, current, snapshot["revision"])
        status = await self._refresh_committed(updated)
        return {**listed(), **status}

    async def streams(self, platform: str = "qq") -> Dict[str, Any]:
        if not isinstance(platform, str) or not platform.strip() or len(platform) > 80:
            raise ValueError("平台标识无效")
        raw = await self.ctx.chat.get_all_streams(platform=platform)
        # SDK 返回当前宿主序列化的真实聊天流，不构造资源归属 ID。
        from ..chat import ChatStreamService

        streams = ChatStreamService._unwrap_stream_list_result(raw)
        if not isinstance(streams, list):
            raise ValueError("宿主返回的聊天流列表格式不正确")
        items = []
        for stream in streams:
            if not isinstance(stream, dict):
                raise ValueError("宿主返回了不支持的聊天流结构")
            session_id = str(stream.get("session_id") or stream.get("stream_id") or "")
            name = stream.get("group_name") or stream.get("session_name") or stream.get("name")
            if not name:
                name = f"{stream.get('user_cardname') or stream.get('user_nickname') or stream.get('user_id') or '用户'}的私聊"
            if session_id:
                items.append({"id": session_id, "name": name, "platform": platform})
        return {"streams": items}
