"""公开绘图任务契约，独立表达受理、生成、缓存和投递结果。"""

from hashlib import sha256
from typing import Any, Dict
import asyncio
import json

from ...domain.task_errors import TaskRequestError, delivery_status, public_status, task_error, valid_request_id
from ...infrastructure.concurrency import run_owned_thread
from ...infrastructure.observability.redaction import validation_message
from .tasks import WorkspaceTaskService, validate_task_id


class IntegrationTaskService:
    def __init__(self, tasks: WorkspaceTaskService) -> None:
        self.tasks = tasks

    def error_response(self, exc: Exception) -> Dict[str, Any]:
        code = exc.code if isinstance(exc, TaskRequestError) else "INVALID_REQUEST"
        if isinstance(exc, PermissionError):
            code = "PERMISSION_DENIED"
        return {
            "task_id": None,
            "status": "not_accepted",
            "images": [],
            "retry_after_ms": 0,
            "error": task_error(
                code,
                self.tasks.task_store.sanitize_message(validation_message(exc)),
                retry_submit=isinstance(exc, TaskRequestError) and exc.retry_submit,
            ),
        }

    async def submit(self, **kwargs: Any) -> Dict[str, Any]:
        try:
            receipt = await self.tasks.submit(**kwargs, origin="plugin", require_existing_stream=True)
        except (ValueError, PermissionError) as exc:
            return {**self.error_response(exc), "accepted": False, "request_id": valid_request_id(kwargs.get("request_id"))}
        return {**await self.task(receipt["task_id"]), **receipt, "accepted": True}

    async def draw(self, *, prompt: str, model: str, style: str, source_image: str, reference_id: str,
                   self_reference: bool, stream_id: str, request_id: str) -> Dict[str, Any]:
        """简易提交只按明确图片和已选预设确定模式，不隐式读取聊天或联网。"""
        if type(self_reference) is not bool or not all(isinstance(value, str) for value in (prompt, model, source_image, reference_id, style, stream_id, request_id)):
            raise ValueError("图片、参考 ID 和预设名称必须为文本，自我参考必须为布尔值")
        if len(source_image) > 8 * 1024 * 1024 or request_id and not valid_request_id(request_id):
            raise ValueError("源图片超过 8 MiB 编码限制，或 request_id 格式无效")
        signature = await asyncio.to_thread(lambda: sha256(json.dumps(
            [prompt, model, style, source_image, reference_id, self_reference, stream_id], ensure_ascii=False,
        ).encode("utf-8")).hexdigest())
        if request_id:
            async with self.tasks.lock:
                previous = await self.tasks.lookup_submission(request_id)
            if previous is not None:
                if previous[1].get("simple_signature") != signature:
                    raise TaskRequestError("REQUEST_ID_CONFLICT", "相同 request_id 不能用于不同绘图参数或提交入口")
                return {**await self.task(previous[0]), "accepted": True, "reused": True}
        options: Dict[str, Any] = {"self_reference": "required" if self_reference else "off"}
        if reference_id:
            snapshot = await asyncio.to_thread(self.tasks.references.snapshot)
            asset = next((item for item in snapshot["assets"] if item["id"] == reference_id), None)
            if asset is None:
                raise TaskRequestError("REFERENCE_NOT_FOUND", "参考图片不存在")
            if asset["kind"] == "self":
                options.update(self_reference="required", self_reference_ids=[reference_id])
            else:
                options["reference_ids"] = [reference_id]
        preset = next((item for item in self.tasks.get_config().style.presets if item.name.casefold() == style.strip().casefold()), None)
        edit = bool(source_image or reference_id or self_reference or preset is not None and preset.preset_type == "image_to_image")
        return await self.submit(prompt=prompt, model=model, style=style, stream_id=stream_id, request_id=request_id,
                                 task_type="edit_image" if edit else "draw", source_images=[source_image] if source_image else [],
                                 reference_options_json=json.dumps(options, ensure_ascii=False), simple_signature=signature)

    async def request(self, request_id: str) -> Dict[str, Any]:
        """只查询持久化请求映射；未找到不证明从未受理，也不能据此自动重画。"""
        if not valid_request_id(request_id):
            return self.error_response(ValueError("request_id 应为 8～80 位字母、数字、下划线或横线"))
        # 与提交共享锁，避免已进入提交持久化阶段的请求被误报为不存在。
        async with self.tasks.lock:
            record = await self.tasks.lookup_submission(request_id)
        if record is None:
            return {
                **self.error_response(TaskRequestError(
                    "REQUEST_NOT_FOUND", "未找到保留期内的请求记录，可能尚未完成受理或已淘汰；不能据此自动重新生成"
                )),
                "request_id": request_id,
            }
        return await self.task(record[0])

    async def task(self, task_id: str) -> Dict[str, Any]:
        try:
            validate_task_id(task_id)
        except ValueError as exc:
            return self.error_response(exc)
        await run_owned_thread(self.tasks.task_store.retry_pending_terminal)
        return await asyncio.to_thread(self._read_task, task_id)

    def _read_task(self, task_id: str) -> Dict[str, Any]:
        try:
            detail, request_id, requested = self.tasks.read_detail(task_id)
        except ValueError as exc:
            return self.error_response(exc)
        status, error = public_status(detail["status"], detail["error"]), detail["error"]
        if error is None and status in {"failed", "rejected"}:
            error = task_error("MODERATION_REJECTED" if status == "rejected" else "EXECUTION_FAILED", detail["message"])
        if status == "completed" and not detail["images"] and error is None:
            error = task_error(
                "RESULT_EXPIRED" if detail["result_count"] else "RESULT_UNAVAILABLE",
                "图片结果已过期、被清理或未能缓存；不会重新生成",
            )
        images = [
            {**image, "task_id": task_id, "format": image["mime"].split("/", 1)[1], "available": True}
            for image in detail["images"]
        ]
        delivery = delivery_status(
            requested=requested, status=status, sent_count=detail["sent_count"],
            expected_count=detail.get("expected_delivery_count", 0),
            unconfirmed=detail.get("delivery_unconfirmed", False), error=error,
        )
        return {
            **detail,
            "status": status,
            "images": images,
            "error": error,
            "request_id": request_id,
            "retry_after_ms": 3000 if status in {"pending", "running"} else 0,
            "generation_completed": detail["status"] == "completed"
            or detail["generated_count"] > 0
            or detail["result_count"] > 0,
            "results_readable": bool(images),
            "delivery": {"requested": requested, "status": delivery, "sent_count": detail["sent_count"]},
        }

    async def image(self, task_id: str, index: int = 0, kind: str = "original", offset: int = 0) -> Dict[str, Any]:
        task = await self.task(task_id)
        if task["task_id"] is None:
            return task

        def error_result(error: Dict[str, Any]) -> Dict[str, Any]:
            # 图片读取拒绝不改变已受理任务；保留调用方继续查询所需的句柄。
            return {"task_id": task_id, "request_id": task["request_id"], "error": error}

        if (
            type(index) is not int
            or index < 0
            or not isinstance(kind, str)
            or kind not in {"original", "preview", "thumbnail"}
        ):
            return error_result(task_error("INVALID_REQUEST", "图片索引或类型无效"))
        if not task["images"]:
            if task["status"] in {"pending", "running"}:
                return error_result(task_error("RESULT_NOT_READY", "任务尚未产生可读取图片", retry_query=True))
            if (task.get("error") or {}).get("code") == "RESULT_UNAVAILABLE":
                return error_result(task["error"])
            return error_result(task_error("RESULT_EXPIRED", "图片结果已过期、被清理或尚未产生"))
        if index >= len(task["images"]):
            return error_result(task_error("INVALID_REQUEST", "图片索引无效"))
        try:
            if kind == "original":
                result = await asyncio.to_thread(self.tasks.results.original_chunk, task_id, index, offset)
            else:
                result = await asyncio.to_thread(self.tasks.results.preview, task_id, index, kind == "thumbnail")
            return {**result, "task_id": task_id, "index": index, "request_id": task["request_id"], "error": None}
        except FileNotFoundError:
            return error_result(task_error("RESULT_EXPIRED", "读取过程中图片被缓存清理"))
        except OSError:
            return error_result(task_error("RESULT_UNAVAILABLE", "本地图片无法读取，请检查缓存权限"))
        except ValueError as exc:
            return error_result(self.error_response(exc)["error"])

    async def cancel(self, task_id: str) -> Dict[str, Any]:
        try:
            validate_task_id(task_id)
        except ValueError as exc:
            return {**self.error_response(exc), "cancel_requested": False, "upstream_cancelled": None}
        # 只读内存记录，发出取消信号前不排队等待工作线程。
        record = self.tasks.task_store.get_task(task_id)
        requested = record is not None and record.status in {"pending", "running"}
        if requested:
            try:
                await self.tasks.cancel(task_id)
            except ValueError:
                # 取消与完成竞争时返回实际终态，不能把已完成的任务改成已取消。
                pass
        task = await self.task(task_id)
        return {**task, "cancel_requested": requested, "upstream_cancelled": None}

    async def listing(self, page: int = 1, status: str = "", search: str = "") -> Dict[str, Any]:
        snapshot = await self.tasks.task_page(page=page, status=status, search=search)
        items = await asyncio.to_thread(lambda: [self._read_task(row["task_id"]) for row in snapshot["items"]])
        return {"items": items, "total": snapshot["total"], "page": page, "page_size": snapshot["page_size"], "error": None}
