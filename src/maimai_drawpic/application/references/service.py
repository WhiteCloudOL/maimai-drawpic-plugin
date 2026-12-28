"""在一个既有后台任务内完成固定的素材准备与预设应用。"""

from dataclasses import replace
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence
import asyncio

from ...domain.references import ChatReferenceOptions, PreparedRequest, ReferenceImage, ReferenceOptions, normalize_tag
from ...domain.configuration.models import StylePresetConfig
from ...domain.styles import StylePromptResolver, merge_prompt_parts
from ...domain.task_errors import TaskRequestError
from ...infrastructure.references.materials import MaterialSource
from ...infrastructure.storage.reference_assets import ReferenceAssetStore
from ..access import ChatAccessDenied, require_chat_access
from .intent import (
    WebRequest, allows_history, allows_web, chat_allows_web, extra_material_cue, portrait_only, previous_author,
    history_forbidden, plain_drawing, repeat_only, validate_public_subject, web_request,
)
from .material_match import MaterialMatcher
from .recognition import MaterialNeed, MaterialNeeds, ReferenceRecognizer
from .selection import FrozenAssets, ReferenceSelection, check_image_budget, freeze_assets, select_references
from .chat import read_chat_materials


class ReferencePreparation:
    def __init__(self, *, ctx: Any, config: Any, options: ReferenceOptions, prompt: str, style: str,
                 negative: str, stream_id: str, required_mode: str, images: List[ReferenceImage],
                 assets: FrozenAssets, streams: Any, selection: ReferenceSelection,
                 get_config: Optional[Callable[[], Any]] = None, requester_id: str = "") -> None:
        self.ctx, self.config, self.options = ctx, config, options
        self.prompt, self.style, self.negative = prompt, style, negative
        self.stream_id, self.required_mode, self.streams = stream_id, required_mode, streams
        self.images, self.assets = images, assets
        self.get_config = get_config
        self.requester_id = requester_id
        self.sources = MaterialSource(ctx, config, check_access=self._check_web_access)
        self.self_reference_used = False
        self._checking_self = False
        self.materials_used: List[str] = []
        self.optional_skipped = False
        self._chat_context: Optional[Dict[str, str]] = None
        self.selection = selection
        self.edit_preset_used = False
        self.stage = "准备参考图片"
        self._on_progress: Optional[Callable[[str], Awaitable[None]]] = None

    async def _progress(self, stage: str) -> None:
        if self.stage == stage:
            return
        self.stage = stage
        if self._on_progress:
            await self._on_progress(stage)
        self.validate_reference_usage()

    @property
    def expected_mode(self) -> str:
        return self.selection.mode

    @property
    def frozen(self) -> Dict[str, ReferenceImage]:
        return self.assets.images

    @property
    def self_ids(self) -> List[str]:
        return self.assets.self_ids

    @property
    def live_config(self) -> Any:
        return self.get_config() if self.get_config is not None else self.config

    @property
    def self_reference_enabled(self) -> bool:
        live = self.live_config
        return (self.config.general.references.self_reference_enabled
                and self.options.self_reference != "off" and live.general.references.self_reference_enabled)

    def validate_self_reference_usage(self) -> None:
        """自我图片提交生成前仍须保持开启。"""
        if self.self_reference_used and not self.self_reference_enabled:
            raise TaskRequestError("SELF_REFERENCE_DISABLED", "自我参考已关闭，本次任务未继续使用自我图片")

    def _check_sources(self, sources: Sequence[str]) -> None:
        live = self.live_config
        refs = live.general.references
        for source in sources:
            if source not in refs.enabled_material_sources:
                raise TaskRequestError("MATERIAL_SOURCE_DISABLED", f"素材来源已关闭：{source}")
        if len(self.materials_used) > 1 and not refs.allow_material_multi_reference:
            raise TaskRequestError("MATERIAL_SOURCE_DISABLED", "素材多图参考已关闭，请重新提交任务")

    def _check_web_access(self) -> None:
        self.validate_reference_usage()
        self._check_sources(["web"])
        if self.live_config.general.references.web_search_provider != self.config.general.references.web_search_provider:
            raise TaskRequestError("MATERIAL_SOURCE_CHANGED", "搜索服务已切换，请重新提交任务")

    def _check_recognition_access(self) -> None:
        if self._checking_self and not self.self_reference_enabled:
            raise TaskRequestError("SELF_REFERENCE_DISABLED", "自我参考已关闭")
        self.validate_reference_usage()
        self._check_sources(self.options.material_sources)

    def validate_reference_usage(self) -> None:
        """配置收紧时，已选中的图片也不能再传给模型。"""
        self.validate_self_reference_usage()
        self._check_sources(self.materials_used)
        if self._chat_context is not None:
            try:
                require_chat_access(self.live_config.general, self._chat_context, self.ctx.logger)
            except ChatAccessDenied as exc:
                raise TaskRequestError("CHAT_ACCESS_DENIED", str(exc)) from exc
        if self.edit_preset_used and not self.live_config.style.image_edit_presets_enabled:
            raise TaskRequestError("EDIT_PRESET_DISABLED", "图生图预设已关闭，请重新提交任务")

    def _preset_images(self, preset: Optional[StylePresetConfig]) -> List[ReferenceImage]:
        images: List[ReferenceImage] = []
        if preset is not None:
            for binding in preset.reference_bindings:
                image = self.assets.image(binding.asset_id)
                images.append(replace(image, role=binding.role, subject=binding.subject_id,
                                      note=merge_prompt_parts((image.note, binding.note))))
        return images

    def _validate_combination(
        self, images: List[ReferenceImage], count: int, preset: Optional[StylePresetConfig],
    ) -> None:
        refs = self.config.general.references
        # 同图去重后仍保留所有来源的约束，不能因上传图覆盖参考图而绕过多图确认。
        sources = {image.source for image in images}
        if count > 1 and sources & {"self", "preset"}:
            if "self" in sources and not (refs.multi_reference_confirmed or self.options.multi_reference_confirmed):
                raise TaskRequestError("MULTI_REFERENCE_CONFIRMATION_REQUIRED", "请先确认所用模型支持自我参考和其他图片合用")
            if preset is not None and preset.reference_bindings and not (preset.multi_reference_confirmed or self.options.multi_reference_confirmed):
                raise TaskRequestError("MULTI_REFERENCE_CONFIRMATION_REQUIRED", "请先确认所用模型支持预设的多图合用方式")
            if self.options.reference_ids and not self.options.multi_reference_confirmed:
                raise TaskRequestError("MULTI_REFERENCE_CONFIRMATION_REQUIRED", "直接使用图库多图时，请先确认模型支持多图参考")

    async def validate_known_inputs(self, router: Any, model: str) -> None:
        """在任务及额度预留前检查已确定的图片，包括聊天自动命中的带图预设。"""
        known = [*self.images, *(self.frozen[key] for key in self.options.reference_ids)]
        if self.selection.use_self:
            known.extend(self.frozen[key] for key in self.self_ids)
        if self.expected_mode == "edit_image":
            known.extend(self._preset_images(self.selection.preset("edit_image")))
        if known:
            unique, _ = await asyncio.to_thread(check_image_budget, known)
            router.validate_source_image_count(model, len(unique))
            if any(not image.url for image in unique.values()):
                router.validate_local_source_images(model)
            self._validate_combination(known, len(unique), self.selection.preset("edit_image"))

    async def _self_images(self, recognizer: ReferenceRecognizer) -> List[ReferenceImage]:
        if not self.self_reference_enabled:
            if self.selection.use_self:
                raise TaskRequestError("SELF_REFERENCE_DISABLED", "自我参考已关闭")
            return []
        if not self.selection.use_self:
            await self._progress("判断是否使用自我参考")
            if not self.self_reference_enabled:
                return []
            self._checking_self = True
            try:
                subject = await recognizer.self_subject(self.selection.text, self.config.general.references.self_names)
            finally:
                self._checking_self = False
            if subject == "uncertain":
                raise TaskRequestError("SELF_SUBJECT_UNCERTAIN", "无法确定要描绘谁，请明确是否描绘机器人自身")
            if subject != "self":
                return []
        if not self.self_ids:
            raise TaskRequestError("SELF_REFERENCE_MISSING", "自我参考图库为空，请先上传图片")
        self.self_reference_used = True
        self.validate_self_reference_usage()
        return [self.assets.image(identifier) for identifier in self.self_ids]

    async def _material_plan(self, recognizer: ReferenceRecognizer, task_id: str, request: WebRequest) -> MaterialNeeds:
        options = self.options
        empty = MaterialNeeds(chat_followup=False, needs=[])
        if not options.material_sources:
            return empty
        text = self.selection.text
        chat = isinstance(options, ChatReferenceOptions)
        history = "chat" in options.material_sources and (allows_history(text) if chat else not history_forbidden(text))
        network = "web" in options.material_sources and allows_web(text)
        if history and previous_author(text) and not network:
            return MaterialNeeds(chat_followup=not self.images, needs=[])
        if not history and not network:
            return empty
        if chat:
            subject = options.web_reference_subject.strip() if network else ""
            # 画自己直接使用图库。即便规划器多填了来源，也不会把机器人形象拿去联网搜。
            if self.self_reference_used and (portrait_only(text) or not extra_material_cue(text) and not subject and not request.minimum):
                return empty
            if repeat_only(text) and not subject:
                return MaterialNeeds(chat_followup=history and not self.images, needs=[])
            if subject and not request.separate:
                if self.self_reference_used and normalize_tag(subject) in {
                    "你", "你自己", "机器人", "自己", "自拍", "自画像",
                    *map(normalize_tag, self.config.general.references.self_names),
                }:
                    return empty
                validate_public_subject(subject)
                query = f"{subject} 参考图" if len(subject) <= 96 else subject
                needs = [MaterialNeed(subject=subject, mention=subject, query=query, role="identity", web_search=True)]
                followup = False
                if history and previous_author(text):
                    followup = not self.images
                elif history:
                    await self._progress("判断是否需要前图")
                    followup = (await recognizer.needs(text, source_count=len(self.images))).chat_followup
                self.ctx.logger.debug("采用聊天工具指定的检索对象: task_id=%s", task_id)
                return MaterialNeeds(chat_followup=followup, needs=needs)
        self.ctx.logger.debug("开始识别素材需求: task_id=%s sources=%s", task_id, options.material_sources)
        await self._progress("识别所需素材")
        plan = await recognizer.needs(text, source_count=len(self.images))
        plan.chat_followup = bool(history and (plan.chat_followup or previous_author(text) and not self.images))
        if not network:
            plan.needs = [need for need in plan.needs if need.kind == "user"]
        return plan

    async def _previous_image(self) -> ReferenceImage:
        context = await self.streams.existing_stream_context(self.stream_id)
        if not context:
            raise TaskRequestError("STREAM_UNAVAILABLE", "继续改图需要可访问的聊天记录")
        self._chat_context = context
        self.validate_reference_usage()
        self._check_sources(["chat"])
        live = self.live_config

        def check_access() -> None:
            self.validate_reference_usage()
            self._check_sources(["chat"])

        try:
            candidates = await read_chat_materials(
                self.ctx, self.stream_id, message_limit=min(
                    self.config.general.references.chat_material_search_limit,
                    live.general.references.chat_material_search_limit,
                ), check_access=check_access, previous_for=self.selection.text, supplied=self.images,
                requester_id=self.requester_id if context.get("group_id") else context.get("user_id") or self.requester_id,
            )
        except TaskRequestError:
            raise
        except Exception as exc:
            raise TaskRequestError("CHAT_MATERIAL_UNAVAILABLE", f"聊天素材读取失败（{type(exc).__name__}）") from exc
        check_access()

        if not candidates:
            raise TaskRequestError("MATERIAL_MISSING", "没有找到要接续的前图，请回复或补充那张图片")
        return candidates[0]

    def _public_needs(self, plan: MaterialNeeds, request: WebRequest) -> List[MaterialNeed]:
        """个人照片和机器人图库不能作为公开检索对象。"""
        refs = self.config.general.references
        names = {normalize_tag(name) for name in refs.self_names}
        public = []
        for need in plan.needs:
            if need.kind == "bot" or (self.self_reference_enabled and need.role == "identity"
                                      and normalize_tag(need.subject) in names):
                if self.self_reference_enabled and not self.self_reference_used:
                    raise TaskRequestError("SELF_REFERENCE_MISSING", "请明确是否使用自我参考，不能用同名网图替代")
                continue
            if need.kind != "user" and need.web_search and "web" in self.options.material_sources:
                public.append(need)
        if request.minimum and not public:
            raise TaskRequestError("MATERIAL_MISSING", "未能确定要查找的公开参考对象，请注明名称或直接补图")
        if request.separate and len(public) < 2:
            raise TaskRequestError("MATERIAL_MISSING", "未能分别确定要查找的对象，请注明各自名称或直接补图")
        if len(public) > 1 and request.minimum > len(public):
            raise TaskRequestError("MATERIAL_MISSING", "请明确每张参考图对应的对象或直接补图")
        return public

    async def _add_materials(self, images: List[ReferenceImage], recognizer: ReferenceRecognizer, task_id: str) -> None:
        sources = self.options.material_sources
        request = web_request(self.selection.text) if "web" in sources else WebRequest()
        if request.minimum > 3:
            raise TaskRequestError("MATERIAL_LIMIT", "一次最多自动查找 3 张网络参考图，请减少数量或直接补图")
        plan = await self._material_plan(recognizer, task_id, request)
        self.validate_reference_usage()
        public = self._public_needs(plan, request)
        if plan.chat_followup:
            await self._progress("查找当前会话的前图")
            images.append(await self._previous_image())
            self.materials_used.append("chat")
        if request.minimum > 1 and not self.config.general.references.allow_material_multi_reference:
            provided = sum(item.source in {"input", "preset"} for item in images)
            if provided + 1 < request.minimum:
                raise TaskRequestError("MATERIAL_LIMIT", "本次需要多张参考图，请开启素材来源的多图参考或直接补图")
        matcher = MaterialMatcher(self.ctx, recognizer, self.sources, check_usage=self.validate_reference_usage,
                                  check_sources=self._check_sources, progress=self._progress)
        selected: List[ReferenceImage] = []
        for need in [item for item in plan.needs if item.kind == "user"] + public:
            required = request.minimum if len(public) == 1 and need.kind != "user" else 1
            multi = (self.config.general.references.allow_material_multi_reference
                     and self.live_config.general.references.allow_material_multi_reference)
            limit = 3 if multi else int(not self.materials_used)
            optional = request.optional and need.kind != "user" and (self.required_mode != "edit_image" or bool(images))
            if (not limit and need.kind != "user" and not request.minimum
                    and not (isinstance(self.options, ChatReferenceOptions) and self.options.web_reference_subject)):
                self.optional_skipped |= optional
                continue
            candidates, added = await matcher.find(
                need, images, required=max(1, required), limit=limit,
                exclude=selected if request.minimum > 1 else (), optional=optional,
            )
            if optional and not candidates:
                self.optional_skipped = True
                self.ctx.logger.debug("无匹配的可选素材: task_id=%s", task_id)
                continue
            self.materials_used.extend(["web"] * added)
            if need.kind != "user":
                selected.extend(candidates)
            # 同一真实图片可承担多个用途，最终仅发送一次。
            images.extend(replace(item, role=need.role, subject=need.subject, note="") for item in candidates)

    async def prepare(
        self, task_id: str, *, on_progress: Optional[Callable[[str], Awaitable[None]]] = None,
    ) -> PreparedRequest:
        self._on_progress = on_progress
        # 配置仅允许收紧在途请求；任务使用已读取的资产和模板版本。
        refs = self.config.general.references
        recognizer = ReferenceRecognizer(
            self.ctx, refs.material_model, task_id=task_id, vision_timeout_seconds=refs.material_vision_timeout_seconds,
            vision_attempts=refs.material_vision_attempts, check_access=self._check_recognition_access,
        )
        self._check_sources(self.options.material_sources)
        images = [*self.images, *(self.frozen[key] for key in self.options.reference_ids)]
        images.extend(await self._self_images(recognizer))
        mode = self.expected_mode or ("edit_image" if images else "draw")
        preset = self.selection.preset(mode)
        self.edit_preset_used = mode == "edit_image" and preset is not None
        self.validate_reference_usage()
        images.extend(self._preset_images(preset))
        await self._add_materials(images, recognizer, task_id)
        actual = "edit_image" if images else "draw"
        if self.required_mode and actual != self.required_mode:
            raise TaskRequestError("SOURCE_IMAGE_REQUIRED" if actual == "draw" else "TASK_MODE_CONFLICT",
                                   "图生图必须有真实源图片" if actual == "draw" else "文生图不能隐式加入参考图，请改用图生图")
        if actual != mode:
            mode = actual
            preset = self.selection.preset(mode)
            self.edit_preset_used = mode == "edit_image" and preset is not None
            images.extend(self._preset_images(preset))
        resolver = StylePromptResolver(self.config.style)
        unique, uses = await asyncio.to_thread(check_image_budget, images)
        sources = {image.source for image in images}
        self._validate_combination(images, len(unique), preset)
        resolved = resolver.resolve(style_name=preset.name if preset is not None else "none", user_prompt=self.prompt,
                                    user_negative_prompt=self.negative, task_type=mode)
        prompt = resolved.positive_prompt
        if self.self_reference_used and refs.self_reference_prompt.strip():
            prompt += "\nSelf-reference guidance:\n" + refs.self_reference_prompt.strip()
        if unique:
            mapping = "\n".join(f"Image {index}: {', '.join(uses[digest])}" for index, digest in enumerate(unique, 1))
            prompt += "\nReference image uses (apply only the listed features):\n" + mapping
        self.ctx.logger.debug("素材准备完成: task_id=%s task_type=%s source_image_count=%s preset=%s",
                             task_id, mode, len(unique), resolved.style_name)
        self.validate_reference_usage()
        return PreparedRequest(prompt, resolved.negative_prompt_template, [image.raw for image in unique.values()],
                               [image.url for image in unique.values()], mode, resolved.style_name,
                               len(unique) > 1 and bool(sources - {"input"}), tuple(dict.fromkeys(i.source for i in images)),
                               optional_skipped=self.optional_skipped)


async def freeze_reference_request(*, ctx: Any, config: Any, store: ReferenceAssetStore, streams: Any,
                                   prompt: str, style: str, negative: str, stream_id: str,
                                   options: ReferenceOptions, images: List[bytes], urls: List[str],
                                   required_mode: str = "", get_config: Optional[Callable[[], Any]] = None,
                                   requester_id: str = "") -> ReferencePreparation:
    style = style.strip()
    config = config.model_copy(deep=True)
    options = options.model_copy(deep=True)
    refs = config.general.references
    if isinstance(options, ChatReferenceOptions):
        text = options.user_request
        if not chat_allows_web(text):
            options.material_sources = [key for key in options.material_sources if key != "web"]
            options.web_reference_subject = ""
        if not allows_history(text):
            options.material_sources = [key for key in options.material_sources if key != "chat"]
        if plain_drawing(text) and not options.web_reference_subject:
            options.material_sources = []
    if options.self_reference == "required" and not refs.self_reference_enabled:
        raise TaskRequestError("SELF_REFERENCE_DISABLED", "自我参考未启用")
    if not refs.self_reference_enabled and (options.self_reference_ids or options.self_reference_tags):
        raise TaskRequestError("SELF_REFERENCE_DISABLED", "自我参考未启用，不能指定自身图片或 tag")
    for source in options.material_sources:
        if not (refs.allow_chat_material_search if source == "chat" else refs.allow_web_material_search):
            raise TaskRequestError("MATERIAL_SOURCE_DISABLED", f"素材来源尚未开启：{source}")
    selection = select_references(config, options, prompt=prompt, style=style, required_mode=required_mode,
                                  has_inputs=bool(images))
    if "chat" in options.material_sources:
        context = await streams.existing_stream_context(stream_id) if stream_id else None
        if not context:
            raise TaskRequestError("STREAM_UNAVAILABLE", "聊天素材搜索需要真实可访问的 stream_id")
        require_chat_access(config.general, context, ctx.logger)
    if get_config is not None and not get_config().general.references.self_reference_enabled:
        if selection.use_self:
            raise TaskRequestError("SELF_REFERENCE_DISABLED", "自我参考已关闭")
        refs.self_reference_enabled = False
    assets = await asyncio.to_thread(freeze_assets, store, config, options, selection, prompt)
    if selection.mode == "edit_image" and not (images or assets.images or assets.self_ids or options.material_sources):
        raise TaskRequestError("SOURCE_IMAGE_REQUIRED", "图生图需要真实源图片，请提供图片或选择已开启的参考来源")
    return ReferencePreparation(ctx=ctx, config=config, options=options, prompt=prompt, style=style,
                                negative=negative, stream_id=stream_id, required_mode=required_mode or selection.mode,
                                images=[ReferenceImage(raw, "input", url=url) for raw, url in zip(images, urls, strict=True)],
                                assets=assets, streams=streams, get_config=get_config, selection=selection,
                                requester_id=requester_id)
