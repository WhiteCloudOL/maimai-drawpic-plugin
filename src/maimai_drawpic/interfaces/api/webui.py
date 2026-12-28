"""只供宿主扩展页面绑定的私有 API。"""

from maibot_sdk import API
from typing import Any, Dict, TYPE_CHECKING
import asyncio
import base64
import json

from .base import WorkspaceAPIBase, workspace_endpoint
from ...infrastructure.storage.platforms import parse_json_object

if TYPE_CHECKING:
    from .....plugin import DrawpicPlugin


class WebUIAPIMixin(WorkspaceAPIBase):
    @API("workspace_reference_preview", version="1")
    @workspace_endpoint
    async def workspace_reference_preview(self: "DrawpicPlugin", request_json: str) -> Dict[str, Any]:
        """按已保存的规则预览预设和选图标签，不访问模型、聊天、网络或原图。"""
        from ...application.references.selection import preview_references

        return await asyncio.to_thread(
            preview_references, self._workspace().get_config(), self._workspace().tasks.references, parse_json_object(request_json),
        )

    @API("workspace_references", version="1")
    @workspace_endpoint
    async def workspace_references(self: "DrawpicPlugin") -> Dict[str, Any]:
        return await asyncio.to_thread(self._workspace().tasks.references.snapshot)

    @API("workspace_reference_image", version="1")
    @workspace_endpoint
    async def workspace_reference_image(self: "DrawpicPlugin", asset_id: str) -> Dict[str, Any]:
        from ...infrastructure.storage.results import ImageResultStore

        def preview() -> Dict[str, str]:
            store = self._workspace().tasks.references
            with store.reader() as gallery:
                item = gallery.entries.get(asset_id)
                if item is None:
                    raise ValueError("参考图片不存在")
                image = gallery.read(asset_id, kind=item["kind"])
            raw = ImageResultStore._preview(image.raw, 480, 40000)
            return {"asset_version": image.version, "preview": "data:image/webp;base64," + base64.b64encode(raw).decode("ascii")}

        return await asyncio.to_thread(preview)

    @API("workspace_reference_update", version="1")
    @workspace_endpoint
    async def workspace_reference_update(self: "DrawpicPlugin", operation: str, revision: int, asset_json: str = "{}", source_id: str = "") -> Dict[str, Any]:
        workspace = self._workspace()
        values = parse_json_object(asset_json)
        if values.keys() - {"asset_id", "name", "tags", "kind", "position", "prompt"}:
            raise ValueError("参考图片包含未知字段")

        raw = (await workspace.tasks._sources([source_id], []))[0] if source_id else None
        return await workspace.update_reference(operation, revision, values, raw)

    @API("workspace_provider_models", version="1")
    @workspace_endpoint
    async def workspace_provider_models(self: "DrawpicPlugin", provider_json: str) -> Dict[str, Any]:
        return await self._workspace().discover_models(provider_json)

    @API("workspace_bootstrap", version="1")
    @workspace_endpoint
    async def workspace_bootstrap(self: "DrawpicPlugin") -> Dict[str, Any]:
        return await self._workspace().bootstrap()

    @API("workspace_provider_save", version="1")
    @workspace_endpoint
    async def workspace_provider_save(self: "DrawpicPlugin", provider_json: str, revision: int) -> Dict[str, Any]:
        return await self._workspace().save_provider(provider_json, revision)

    @API("workspace_provider_delete", version="1")
    @workspace_endpoint
    async def workspace_provider_delete(self: "DrawpicPlugin", provider_id: str, revision: int) -> Dict[str, Any]:
        return await self._workspace().delete_provider(provider_id, revision)

    @API("workspace_provider_enabled", version="1")
    @workspace_endpoint
    async def workspace_provider_enabled(self: "DrawpicPlugin", provider_id: str, enabled: bool, revision: int) -> Dict[str, Any]:
        return await self._workspace().set_provider_enabled(provider_id, enabled, revision)

    @API("workspace_settings_save", version="1")
    @workspace_endpoint
    async def workspace_settings_save(self: "DrawpicPlugin", config_json: str, revision: int) -> Dict[str, Any]:
        return await self._workspace().save_settings(config_json, revision)

    @API("workspace_tasks", version="1")
    @workspace_endpoint
    async def workspace_tasks(self: "DrawpicPlugin", page: int = 1, status: str = "", search: str = "") -> Dict[str, Any]:
        return await self._workspace().tasks.tasks(page=page, status=status, search=search)

    @API("workspace_tasks_delete", version="1")
    @workspace_endpoint
    async def workspace_tasks_delete(self: "DrawpicPlugin", task_ids_json: str) -> Dict[str, Any]:
        return await self._workspace().tasks.delete(task_ids_json)

    @API("workspace_task", version="1")
    @workspace_endpoint
    async def workspace_task(self: "DrawpicPlugin", task_id: str) -> Dict[str, Any]:
        return await self._workspace().tasks.detail(task_id, include_prompt=True)

    @API("workspace_image", version="1")
    @workspace_endpoint
    async def workspace_image(self: "DrawpicPlugin", task_id: str, index: int = 0, thumbnail: bool = False) -> Dict[str, Any]:
        return await asyncio.to_thread(self._workspace().tasks.results.preview, task_id, index, thumbnail)

    @API("workspace_original", version="1")
    @workspace_endpoint
    async def workspace_original(self: "DrawpicPlugin", task_id: str, index: int = 0, offset: int = 0) -> Dict[str, Any]:
        return await asyncio.to_thread(self._workspace().tasks.results.original_chunk, task_id, index, offset)

    @API("workspace_source", version="1")
    @workspace_endpoint
    async def workspace_source(self: "DrawpicPlugin", upload_id: str) -> Dict[str, Any]:
        return await self._workspace().tasks.claim_source(upload_id)

    @API("workspace_submit", version="1")
    @workspace_endpoint
    async def workspace_submit(self: "DrawpicPlugin", request_json: str) -> Dict[str, Any]:
        values = parse_json_object(request_json)
        allowed = {"prompt", "model", "negative_prompt", "style", "task_type", "stream_id", "reference_stream_id",
                   "source_ids", "request_id", "reference_options_json"}
        if values.keys() - allowed:
            raise ValueError("绘图请求包含未知参数")
        if not isinstance(values.get("prompt"), str) or not values["prompt"].strip():
            raise ValueError("请填写画面描述")
        options = values.get("reference_options_json")
        if values.get("task_type") == "edit_image" and isinstance(options, str) and options.strip():
            # 工作台输入框就是用户原话，无需在宿主限长的请求里重复传输长提示词。
            reference = parse_json_object(options)
            if reference and "user_request" not in reference:
                reference["user_request"] = values["prompt"]
                values["reference_options_json"] = json.dumps(reference, ensure_ascii=False)
        return await self._workspace().tasks.submit(**values)

    @API("workspace_cancel", version="1")
    @workspace_endpoint
    async def workspace_cancel(self: "DrawpicPlugin", task_id: str) -> Dict[str, Any]:
        return await self._workspace().tasks.cancel(task_id)

    @API("workspace_logs", version="1")
    @workspace_endpoint
    async def workspace_logs(
        self: "DrawpicPlugin", task_id: str = "", level: str = "", limit: int = 120, cursor: str = ""
    ) -> Dict[str, Any]:
        return await asyncio.to_thread(self._workspace().logs.query, task_id, level, limit, cursor)

    @API("workspace_streams", version="1")
    @workspace_endpoint
    async def workspace_streams(self: "DrawpicPlugin", platform: str = "qq") -> Dict[str, Any]:
        return await self._workspace().streams(platform)
