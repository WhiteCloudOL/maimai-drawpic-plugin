"""网页及实例内插件联动的任务提交、源图和状态查询。"""

from hashlib import sha256
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Set, Tuple
from uuid import uuid4
import asyncio
import base64
import json
import re

from ...infrastructure.concurrency import run_owned_thread
from ...infrastructure.media.images import MAX_SOURCE_BYTES, validate_image_bytes
from ...interfaces.chat.message_images import decode_image_base64
from ...infrastructure.storage.results import ImageResultStore
from ...infrastructure.storage.atomic import write_json_atomically
from ...domain.models.discovery import MAX_MODEL_SELECTOR_LENGTH
from ...domain.references import ReferenceOptions
from ..references.intent import studio_self_mode
from ..references.service import freeze_reference_request
from ...infrastructure.storage.reference_assets import ReferenceAssetStore
from ...infrastructure.storage.settings import read_json_file
from ...infrastructure.storage.tasks import DrawTaskStore
from ...domain.task_errors import TaskRequestError, public_status, task_error, valid_request_id
from ..drawing.admission import MAX_ACTIVE_REQUESTS
from ..access import access_restricted, require_chat_access, require_integration_api
from .preferences import validate_preferences


def validate_task_id(task_id: str) -> None:
    if not isinstance(task_id, str) or not re.fullmatch(r"[a-f0-9]{12}", task_id):
        raise ValueError("任务 ID 格式错误")


class TaskDetail(NamedTuple):
    data: Dict[str, Any]
    request_id: str
    delivery_requested: bool


class WorkspaceTaskService:
    """仅使用当前实例的服务对象和授予目录，不接受任意文件路径。"""

    def __init__(
        self,
        *,
        ctx: Any,
        data_dir: Path,
        task_store: DrawTaskStore,
        results: ImageResultStore,
        get_config: Callable,
        get_service: Callable,
        submit_chat: Callable,
        active_services: Callable,
        require_ready: Callable[[int | None], int],
    ) -> None:
        self.ctx, self.data_dir = ctx, data_dir
        self.task_store, self.results = task_store, results
        self.get_config, self.get_service = get_config, get_service
        self.submit_chat, self.active_services = submit_chat, active_services
        self.require_ready = require_ready
        self.lock = asyncio.Lock()
        self.metadata_path = data_dir / "workspace_tasks.json"
        self.metadata: Dict[str, Dict[str, Any]] = {}
        self.references = ReferenceAssetStore(data_dir)

    def initialize(self) -> None:
        self.references.snapshot()
        if self.metadata_path.exists():
            self.metadata = read_json_file(self.metadata_path)
            if not isinstance(self.metadata, dict) or any(
                not isinstance(value, dict) or
                any(key in value and not isinstance(value[key], str) for key in ("request_id", "signature", "prompt", "origin"))
                for value in self.metadata.values()
            ):
                raise ValueError("网页任务元数据格式错误，已保留原文件")
        # 当前任务记录包含完整幂等映射；只为旧记录保留额外的元数据。
        self.cleanup_storage()
        interrupted = self.task_store.mark_interrupted()
        if interrupted:
            self.ctx.logger.warning("重启后发现未结束的绘图任务，状态待确认，未重新提交: count=%s", interrupted)

    def _prune_legacy_metadata(self) -> None:
        if not self.metadata:
            return
        retained = self.task_store.retained_task_ids()
        if not self.metadata.keys() <= retained:
            remaining = {key: value for key, value in self.metadata.items() if key in retained}
            write_json_atomically(self.metadata_path, remaining)
            self.metadata = remaining

    async def lookup_submission(self, request_id: str) -> Optional[Tuple[str, Dict[str, Any]]]:
        """调用方在提交锁内查询。只有缺少内嵌提交信息的旧记录才信任辅助索引。"""
        record = await asyncio.to_thread(self.task_store.find_request, request_id)
        if record is not None:
            return record["task_id"], record["submission"]
        previous = None
        for task_id, metadata in self.metadata.items():
            if metadata.get("request_id") != request_id:
                continue
            task = self.task_store.get_task(task_id)
            if task is None or task.submission:
                continue
            if previous is not None:
                raise TaskRequestError("REQUEST_ID_CONFLICT", "旧任务中有重复请求编号，请按任务 ID 核对")
            previous = (task_id, metadata)
        return previous

    def _public_record(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """任务诊断可被其他插件读取，不能携带提示词、内部会话键或上游凭证。"""
        record.pop("session_key", None)
        record.pop("stream_id", None)
        record.pop("prompt", None)
        record.pop("submission", None)
        if record["error"] is not None:
            detail = record["error"]
            record["error"] = task_error(
                detail["code"], self.task_store.sanitize_message(detail["message"]),
                retry_query=detail.get("retry_query", False), retry_submit=detail.get("retry_submit", False),
            )
        record["message"] = self.task_store.sanitize_message(record["message"])
        if record.get("persistence_pending"):
            record["message"] += "；终态尚未落盘，请恢复存储后查询以重试保存，不会重新生成或发送"
        return record

    async def claim_source(self, upload_id: str) -> Dict[str, Any]:
        claimed = await self.ctx.webui.claim_upload(upload_id)
        path = Path(claimed["path"])
        identifier, raw = await run_owned_thread(self.results.retention.claim_input, path, claimed["sha256"])
        preview = await asyncio.to_thread(ImageResultStore._preview, raw, 480, 40000)
        return {
            "source_id": identifier,
            "preview": "data:image/webp;base64," + base64.b64encode(preview).decode("ascii"),
        }

    async def _sources(self, source_ids: List[str], source_images: List[str]) -> List[bytes]:
        if not isinstance(source_ids, list) or not isinstance(source_images, list):
            raise ValueError("源图片参数必须为列表")
        if len(source_ids) + len(source_images) > 8:
            raise ValueError("最多提供 8 张源图")
        if not source_ids and not source_images:
            return []

        def read_sources() -> List[bytes]:
            images: Dict[bytes, bytes] = {}
            total = 0

            def add(raw: bytes) -> None:
                nonlocal total
                total += len(raw)
                if total > MAX_SOURCE_BYTES:
                    raise ValueError("源图片总大小不能超过 40 MiB")
                digest = sha256(raw).digest()
                if digest not in images:
                    images[digest] = validate_image_bytes(raw)

            for identifier in source_ids:
                add(self.results.retention.read_input(identifier))
            for encoded in source_images:
                if not isinstance(encoded, str) or len(encoded) > 8 * 1024 * 1024:
                    raise ValueError("接口源图必须是真实 Base64，单张编码最多 8 MiB")
                add(decode_image_base64(encoded))
            return list(images.values())

        return await asyncio.to_thread(read_sources)

    async def submit(
        self,
        *,
        prompt: str,
        model: str = "",
        negative_prompt: str = "",
        style: str = "",
        task_type: str = "draw",
        stream_id: str = "",
        source_ids: List[str] | None = None,
        source_images: List[str] | None = None,
        request_id: str = "",
        origin: str = "webui",
        openai_compatibility_mode: str = "",
        novelai_mode: str = "",
        novelai_artist_tags: str | None = None,
        require_existing_stream: bool = False,
        reference_options_json: str = "",
        reference_stream_id: str = "",
        simple_signature: str = "",
    ) -> Dict[str, Any]:
        if origin == "plugin":
            require_integration_api(self.get_config().general, self.ctx.logger, "submit")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 16000:
            raise ValueError("提示词应为 1～16000 个字符")
        if not all(
            isinstance(value, str) for value in (model, negative_prompt, style, task_type, stream_id, request_id, reference_stream_id)
        ):
            raise ValueError("绘图文本参数必须为字符串")
        if task_type not in {"draw", "edit_image"}:
            raise ValueError("任务类型只能是 draw 或 edit_image")
        if not isinstance(reference_options_json, str) or len(reference_options_json.encode("utf-8")) > 60 * 1024:
            raise ValueError("参考选项必须是 60 KiB 以内的 JSON 文本")
        reference_options = ReferenceOptions.model_validate_json(reference_options_json) if reference_options_json.strip() else ReferenceOptions()
        reference_values = reference_options.model_dump(exclude_defaults=True)
        if reference_stream_id:
            if origin != "webui" or stream_id or "chat" not in reference_options.material_sources:
                raise ValueError("独立的取材会话仅用于工作台本地查看的聊天取材任务")
            if len(reference_stream_id) > 200 or reference_stream_id != reference_stream_id.strip():
                raise ValueError("取材会话无效")
        if len(model) > MAX_MODEL_SELECTOR_LENGTH:
            raise ValueError(f"平台和模型的完整名称不能超过 {MAX_MODEL_SELECTOR_LENGTH} 个字符")
        if len(negative_prompt) > 16000 or len(style) > 80 or len(stream_id) > 200:
            raise ValueError("绘图参数超过长度限制")
        if request_id and not valid_request_id(request_id):
            raise ValueError("request_id 应为 8～80 位字母、数字、下划线或横线")
        if (
            source_ids is not None
            and not isinstance(source_ids, list)
            or source_images is not None
            and not isinstance(source_images, list)
        ):
            raise ValueError("源图片参数必须为列表")
        if len(source_ids or []) + len(source_images or []) > 8:
            raise ValueError("最多提供 8 张源图")
        context = {}
        if stream_id and access_restricted(self.get_config().general):
            context = await self.get_service().stream_service.existing_stream_context(stream_id)
            if not context:
                raise TaskRequestError("STREAM_UNAVAILABLE", "必须提供当前实例中已存在的真实聊天流 ID")
            require_chat_access(self.get_config().general, context, self.ctx.logger)
        options = {"openai_compatibility_mode": openai_compatibility_mode, "novelai_mode": novelai_mode}
        if novelai_artist_tags is not None:
            options["novelai_artist_tags"] = novelai_artist_tags
        options = validate_preferences(options)
        signature_values = [prompt, model, negative_prompt, style, task_type, stream_id, source_ids, source_images]
        # 保留旧请求的签名；只有显式覆盖新参数时才扩展签名，不能让升级破坏幂等恢复。
        if any(options.values()) or novelai_artist_tags is not None:
            signature_values.append(options)
        if reference_values:
            signature_values.append({"reference_options": reference_values})
        if reference_stream_id:
            signature_values.append({"reference_stream_id": reference_stream_id})
        if simple_signature:
            signature_values = ["simple", simple_signature]
        signature = await asyncio.to_thread(
            lambda: sha256(
                json.dumps(
                    signature_values,
                    ensure_ascii=False,
                ).encode()
            ).hexdigest()
        )
        async with self.lock:
            if origin == "plugin":
                require_integration_api(self.get_config().general, self.ctx.logger, "submit")
            if context:
                require_chat_access(self.get_config().general, context, self.ctx.logger)
            if request_id:
                previous = await self.lookup_submission(request_id)
                if previous is not None:
                    if previous[1].get("signature") != signature:
                        raise TaskRequestError("REQUEST_ID_CONFLICT", "相同 request_id 不能用于不同绘图参数")
                    return {"task_id": previous[0], "reused": True}
            revision = self.require_ready(None)
            if sum(len(service.background_tasks) for service in self.active_services()) >= MAX_ACTIVE_REQUESTS:
                raise TaskRequestError(
                    "CONCURRENCY_LIMIT", f"已有 {MAX_ACTIVE_REQUESTS} 个绘图任务正在执行，请等待完成后再提交", retry_submit=True
                )
            images = await self._sources(source_ids or [], source_images or [])
            if task_type == "draw" and images:
                raise ValueError("文生图不能附带源图，请选择图生图")
            service = self.get_service()
            router = service.router
            resolved_model = router.resolve_model_name(model, allow_unknown_model=False)
            capability = router.evaluate_model_task_capability(resolved_model, task_type)
            if not capability.allowed:
                raise ValueError(capability.reason)
            await asyncio.to_thread(router.validate_forced_command_task, resolved_model, task_type)
            if images:
                router.validate_local_source_images(resolved_model)
            config = self.get_config()
            refs = config.general.references
            if (origin == "webui" and task_type == "edit_image" and refs.self_reference_enabled
                    and reference_options.self_reference == "auto"):
                reference_options.self_reference = studio_self_mode(prompt, refs.self_names)
                if reference_options.self_reference == "off":
                    reference_options.self_reference_ids = []
                    reference_options.self_reference_tags = []
            preparation = await freeze_reference_request(
                ctx=self.ctx, config=config, store=self.references, streams=service.stream_service,
                prompt=prompt, style=style, negative=negative_prompt, stream_id=stream_id or reference_stream_id,
                options=reference_options, images=images, urls=[""] * len(images), required_mode=task_type,
                get_config=self.get_config,
            )
            await preparation.validate_known_inputs(router, resolved_model)
            submission = {
                "origin": origin,
                "request_id": request_id or uuid4().hex,
                "signature": signature,
                "prompt": prompt,
                "style": style,
            }
            # 原话参与签名及当前任务的识别，不额外写入本地工作台历史。
            submission["reference_options"] = {key: value for key, value in reference_values.items() if key != "user_request"}
            if simple_signature:
                submission["simple_signature"] = simple_signature
            submission["reference_versions"] = {key: image.version for key, image in preparation.frozen.items()}
            if origin == "plugin":
                require_integration_api(self.get_config().general, self.ctx.logger, "submit")
            if context:
                require_chat_access(self.get_config().general, context, self.ctx.logger)
            if stream_id:
                if require_existing_stream and not context:
                    context = await service.stream_service.existing_stream_context(stream_id)
                    if not context:
                        raise TaskRequestError("STREAM_UNAVAILABLE", "必须提供当前实例中已存在的真实聊天流 ID")
                    require_chat_access(self.get_config().general, context, self.ctx.logger)
                self.require_ready(revision)
                result = await self.submit_chat(
                    prompt=prompt,
                    stream_id=stream_id,
                    requested_model=resolved_model,
                    request_negative_prompt=negative_prompt,
                    style_negative_prompt_template="",
                    requested_openai_compatibility_mode=options["openai_compatibility_mode"],
                    requested_novelai_mode=options["novelai_mode"],
                    requested_novelai_artist_tags=options.get("novelai_artist_tags"),
                    **({"user_id": context["user_id"], "group_id": context["group_id"],
                        "platform_name": context["platform"]} if context else {}),
                    source_image_bytes_list=images,
                    notify_start=False,
                    defer_prompt_review=True,
                    submission=submission,
                    reference_preparation=preparation,
                )
            else:
                self.require_ready(revision)
                result = await service.start_background_image_request(
                    prompt=prompt,
                    stream_id="",
                    resolved_model=resolved_model,
                    resolved_openai_mode=options["openai_compatibility_mode"],
                    novelai_mode=options["novelai_mode"],
                    novelai_artist_tags=options.get("novelai_artist_tags", ""),
                    provider_name=router.get_model_provider(resolved_model),
                    request_negative_prompt=negative_prompt,
                    style_negative_prompt_template="",
                    source_image_bytes_list=images,
                    prompt_reviewed=False,
                    submission=submission,
                    reference_preparation=preparation,
                )
            task_id = result["task_id"]
            return {"task_id": task_id, "reused": False}

    async def task_page(self, *, page: int, status: str, search: str) -> Dict[str, Any]:
        """工作台和联动共用筛选、排序和一次终态重试，不为每一行重复尝试写盘。"""
        if type(page) is not int or not 1 <= page <= 100:
            raise ValueError("分页参数无效")
        statuses = ("pending", "running", "completed", "failed", "rejected", "cancelled", "unconfirmed")
        if not isinstance(status, str) or status and status not in statuses:
            raise ValueError("任务状态无效")
        if not isinstance(search, str) or len(search) > 200:
            raise ValueError("搜索内容应为不超过 200 个字符的文本")
        await run_owned_thread(self.task_store.retry_pending_terminal)
        records = await asyncio.to_thread(self.task_store.summaries)
        # 时间相同的任务按提交顺序倒排，与聊天查询的最近任务一致。
        records.sort(key=lambda item: item["created_at"])
        records.reverse()
        counts = dict.fromkeys(statuses, 0)
        for item in records:
            item["status"] = public_status(item["status"], item["error"])
            counts[item["status"]] += 1
        keyword = search.casefold()
        filtered = [
            item
            for item in records
            if (not status or item["status"] == status)
            and (
                not keyword
                or keyword
                in f"{item['task_id']} {item['model']} {item['provider']} {item['message']}".casefold()
            )
        ]
        active = self._active_ids()
        deletable = [item["task_id"] for item in filtered
                     if item["status"] not in {"pending", "running"}
                     and not item.get("persistence_pending") and item["task_id"] not in active]
        return {
            "items": filtered[(page - 1) * 12 : page * 12], "total": len(filtered), "page": page,
            "page_size": 12, "counts": counts, "deletable_ids": deletable,
        }

    async def tasks(self, *, page: int = 1, status: str = "", search: str = "") -> Dict[str, Any]:
        snapshot = await self.task_page(page=page, status=status, search=search)
        items = snapshot["items"]
        cards = await asyncio.to_thread(self.results.task_cards, [item["task_id"] for item in items])
        for item, card in zip(items, cards, strict=True):
            self._public_record(item)
            if not item["origin"]:
                item["origin"] = self.metadata.get(item["task_id"], {}).get("origin", "chat")
            item.update(card)
        return snapshot

    def _active_ids(self) -> Set[str]:
        return {task_id for service in self.active_services() for task_id in service.active_task_ids}

    async def delete(self, task_ids_json: str) -> Dict[str, Any]:
        """只删除用户确认过的 ID 快照。确认后结束的新任务不会被清空。"""
        if not isinstance(task_ids_json, str) or len(task_ids_json) > 8192:
            raise ValueError("任务列表格式错误")
        try:
            ids = json.loads(task_ids_json)
        except (ValueError, RecursionError):
            raise ValueError("任务列表格式错误") from None
        if not isinstance(ids, list) or not 1 <= len(ids) <= self.task_store.MAX_TASK_RECORDS:
            raise ValueError("请先选择要删除的任务")
        for task_id in ids:
            validate_task_id(task_id)
        selected = set(ids)
        async with self.lock:
            if selected & self._active_ids():
                raise ValueError("任务仍在处理中，请稍后重试")
            try:
                pending = await run_owned_thread(self._delete_finished, selected)
            except OSError as exc:
                self.ctx.logger.exception("删除绘图任务失败: count=%s", len(selected))
                raise ValueError("删除失败，请检查存储权限和文件占用后刷新重试") from exc
        self.ctx.logger.info("已删除绘图任务: count=%s pending_cleanup=%s", len(selected), pending)
        return {"deleted": sorted(selected), "pending_cleanup": pending}

    def _delete_finished(self, selected: Set[str]) -> int:
        self.task_store.validate_deletion(selected)
        remaining = {key: value for key, value in self.metadata.items() if key not in selected}

        def commit() -> None:
            if len(remaining) == len(self.metadata):
                self.task_store.delete_finished(selected)
                return
            write_json_atomically(self.metadata_path, remaining)
            try:
                self.task_store.delete_finished(selected)
            except Exception:
                write_json_atomically(self.metadata_path, self.metadata)
                raise
            self.metadata = remaining

        return self.results.delete_tasks(selected, commit)

    async def detail(self, task_id: str, *, include_prompt: bool = False) -> Dict[str, Any]:
        validate_task_id(task_id)
        await run_owned_thread(self.task_store.retry_pending_terminal)
        detail = await asyncio.to_thread(self.read_detail, task_id, include_prompt=include_prompt)
        return detail.data

    def read_detail(self, task_id: str, *, include_prompt: bool = False) -> TaskDetail:
        """在线程中读取一条快照。公开的请求编号、是否投递和终态取自同一次读取。"""
        record = self.task_store.task_snapshot(task_id)
        if record is None:
            raise TaskRequestError("TASK_NOT_FOUND", "当前实例不存在该任务或记录已淘汰")
        source = record["submission"] or self.metadata.get(task_id, {})
        delivery_requested = bool(record["stream_id"])
        if include_prompt:
            prepared = record["submission"].get("prepared_references")
            if isinstance(prepared, dict):
                record["prepared_references"] = prepared
        self._public_record(record)
        try:
            record["images"] = self.results.images(task_id)
        except TaskRequestError as exc:
            record["images"] = []
            record["error"] = record["error"] or task_error(exc.code, str(exc))
            if include_prompt:
                record["cache_warning"] = str(exc)
        if include_prompt:
            record["status"] = public_status(record["status"], record["error"])
            record["prompt"] = source.get("prompt", "")
        return TaskDetail(record, source.get("request_id", ""), delivery_requested)

    async def cancel(self, task_id: str) -> Dict[str, Any]:
        validate_task_id(task_id)
        # 先从内存确认状态并发出取消信号；详情读取包含文件 IO，不能让其
        # 排在取消之前，否则进度写盘结束后仍可能启动一次新的生成请求。
        record = self.task_store.get_task(task_id)
        if record is None:
            raise ValueError("当前实例不存在该任务")
        if record.status not in {"pending", "running"}:
            raise ValueError("该任务已经结束")
        for service in self.active_services():
            if record.status == "pending" and service.cancel_admission(task_id):
                return {"task_id": task_id, "cancelled": False, "cancel_requested": True,
                        "message": "已请求取消，正在完成任务登记"}
            task = next(
                (task for task in service.background_tasks if task.get_name() == f"maimai-drawpic:{task_id}"), None
            )
            if task is not None:
                if not task.cancel():
                    raise ValueError("该任务已经结束")
                if not await service.wait_cancellation(task_id, task):
                    return {"task_id": task_id, "cancelled": False, "cancel_requested": True,
                            "message": "取消已请求，正在等待任务收尾，不代表上游撤单或停止计费"}
                # Cancellation may lose to a shielded completion/settlement. Never
                # overwrite the actual result just because cancel() was requested.
                settled = self.task_store.get_task(task_id)
                if settled is None or settled.status in {"pending", "running"}:
                    return {"task_id": task_id, "cancelled": False, "cancel_requested": True,
                            "message": "取消已请求，请稍后查询任务状态"}
                if settled.error and settled.error["code"] == "CANCELLED":
                    return {"task_id": task_id, "cancelled": True}
                raise ValueError("该任务已经结束")
        raise ValueError("任务已不在当前执行队列中")

    def cleanup_storage(self, protected: set[str] | None = None) -> dict:
        pending = self.results.recover_deletions(self.task_store.retained_task_ids())
        if pending:
            self.ctx.logger.warning("已删除任务仍有图片目录待清理: count=%s", pending)
        self._prune_legacy_metadata()
        inputs = self.results.retention.prune_inputs()
        results = self.results.cleanup(protected or set())
        return {"inputs": inputs["removed"], "results": results["removed"]}
