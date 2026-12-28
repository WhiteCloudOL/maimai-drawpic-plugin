"""从本次请求确定可用的预设和图库版本，独立于素材访问与识别。"""

from dataclasses import dataclass, field
from hashlib import sha256
from pydantic import BaseModel, ConfigDict, Field
from typing import Any, Dict, List, Literal, Optional, Tuple

from ...domain.configuration.models import DrawpicConfig, StylePresetConfig
from ...domain.matching import TagMatcher
from ...domain.references import ChatReferenceOptions, ReferenceImage, ReferenceOptions
from ...domain.styles import StylePromptResolver
from ...domain.task_errors import TaskRequestError
from ...infrastructure.media.images import MAX_SOURCE_BYTES
from ...infrastructure.storage.reference_assets import ReferenceAssetReader, ReferenceAssetStore
from .intent import addressed_text, direct_self_request, studio_self_mode, web_request


class _PreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    task_type: Literal["draw", "edit_image"]
    prompt: str = Field(max_length=16000)
    style: str = Field(default="", max_length=80)
    self_reference: Literal["off", "auto", "required"] = "off"
    tags: List[str] = Field(default_factory=list, max_length=32)


def preview_references(config: DrawpicConfig, store: ReferenceAssetStore, request: Dict[str, Any]) -> Dict[str, Any]:
    """使用与工作台实际提交相同的匹配规则。自动识别身份的结果只能在执行时确定。"""
    data = _PreviewInput.model_validate(request)
    resolver = StylePromptResolver(config.style)
    preset = resolver.select_for_task(data.style, data.task_type, data.prompt)
    tags = TagMatcher(data.prompt).match(preset.tags).tags if preset and not data.style else ()
    names = []
    refs = config.general.references
    self_mode = "off"
    if data.task_type == "edit_image" and refs.self_reference_enabled:
        self_mode = studio_self_mode(data.prompt, refs.self_names) if data.self_reference == "auto" else data.self_reference
    if self_mode != "off":
        if any(len(tag) > 80 for tag in data.tags):
            raise ValueError("参考图标签最多 80 字")
        with store.reader() as gallery:
            own = {key: item["name"] for key, item in gallery.entries.items() if item["kind"] == "self"}
            if own:
                ids = refs.self_reference_ids or [gallery.select_self(data.tags, data.prompt)]
                names = [own[key] for key in ids if key in own]
    return {
        "preset": preset.name if preset else "", "matched_tags": list(tags),
        "preset_images": len(preset.reference_bindings) if preset else 0,
        "preset_confirmed": bool(preset and preset.multi_reference_confirmed),
        "self_mode": self_mode, "self_images": names, "self_confirmed": refs.multi_reference_confirmed,
    }


@dataclass(frozen=True)
class ReferenceSelection:
    mode: str
    use_self: bool
    text: str
    presets: Dict[str, Optional[StylePresetConfig]]

    def preset(self, mode: str) -> Optional[StylePresetConfig]:
        if mode not in self.presets:
            raise TaskRequestError("TASK_MODE_CONFLICT", "所选绘图预设不适用于实际绘图模式，请调整预设")
        return self.presets[mode]


def select_references(config: DrawpicConfig, options: ReferenceOptions, *, prompt: str, style: str,
                      required_mode: str, has_inputs: bool) -> ReferenceSelection:
    refs = config.general.references
    chat = isinstance(options, ChatReferenceOptions)
    text = addressed_text(options.user_request) if chat else options.user_request
    use_self = options.self_reference == "required" or (
        chat and options.self_reference == "auto" and refs.self_reference_enabled
        and direct_self_request(options.user_request, refs.self_names)
    )
    resolver = StylePromptResolver(config.style)
    mode = required_mode
    explicit = bool(style and style.casefold() not in resolver.DEFAULT_STYLE_ALIASES | resolver.NO_STYLE_ALIASES)
    if mode == "draw" and (has_inputs or options.reference_ids or options.material_sources or use_self):
        raise TaskRequestError("TASK_MODE_CONFLICT", "文生图不能使用会加入图片的参考选项，请改用图生图")
    if not mode and (has_inputs or options.reference_ids or use_self or
                     chat and options.web_reference_subject and "web" in options.material_sources
                     and not web_request(text).optional):
        mode = "edit_image"
    if not mode and explicit and any(
        item.name.strip().casefold() == style.casefold() and item.preset_type == "image_to_image"
        for item in config.style.presets
    ):
        mode = "edit_image"
    if not mode and chat and not explicit and style.casefold() not in resolver.NO_STYLE_ALIASES:
        # 只允许命中带参考图的预设发起无上传图的编辑，不自动套用图生图默认图。
        bound = resolver.matched_preset("draw", text or prompt, context=prompt, allow_bound=True)
        if bound is not None and bound.reference_bindings:
            return ReferenceSelection("edit_image", use_self, text, {"edit_image": bound})
    if not mode and not options.material_sources and not (options.self_reference == "auto" and refs.self_reference_enabled):
        mode = "draw"

    presets: Dict[str, Optional[StylePresetConfig]] = {}
    for candidate in [mode] if mode else ["draw", "edit_image"]:
        try:
            presets[candidate] = resolver.select_for_task(style, candidate, text or prompt, context=prompt)
        except ValueError:
            if mode or candidate == "draw" or not explicit:
                raise
            # 显式文生图预设可仅适用于新图。只有实际需要编辑时才检查该模式。
    return ReferenceSelection(mode, use_self, text, presets)


@dataclass
class FrozenAssets:
    """保留提交时的图片版本。尚不确定是否会采用的分支只在实际选中时报告文件故障。"""

    images: Dict[str, ReferenceImage] = field(default_factory=dict)
    self_ids: List[str] = field(default_factory=list)
    unavailable: Dict[str, Tuple[str, str]] = field(default_factory=dict)

    def capture(self, store: ReferenceAssetReader, identifier: str, *, kind: str, required: bool) -> None:
        try:
            self.images[identifier] = (store.read(identifier, kind="self", subject="bot") if kind == "self"
                                       else store.read(identifier, kind="preset", role="base"))
        except TaskRequestError as exc:
            if required or exc.code not in {"REFERENCE_NOT_FOUND", "REFERENCE_UNAVAILABLE"}:
                raise
            self.unavailable[identifier] = (exc.code, str(exc))

    def image(self, identifier: str) -> ReferenceImage:
        if identifier in self.unavailable:
            raise TaskRequestError(*self.unavailable[identifier])
        return self.images[identifier]


def freeze_assets(store: ReferenceAssetStore, config: DrawpicConfig, options: ReferenceOptions,
                  selection: ReferenceSelection, prompt: str) -> FrozenAssets:
    """在图库的同一修订内选图并读取原图。"""
    refs = config.general.references
    frozen = FrozenAssets()
    wants_self = refs.self_reference_enabled and options.self_reference != "off"
    preset_ids = list(options.reference_ids)
    for preset in selection.presets.values():
        if preset:
            preset_ids.extend(binding.asset_id for binding in preset.reference_bindings)
    if not (wants_self or preset_ids):
        return frozen
    with store.reader() as gallery:
        if wants_self:
            self_ids = options.self_reference_ids or list(refs.self_reference_ids)
            if not self_ids and gallery.default_id:
                self_ids = [gallery.select_self(options.self_reference_tags, selection.text, context=prompt)]
            if len(self_ids) > 1 and not (options.multi_reference_confirmed or
                                          refs.multi_reference_confirmed and self_ids == refs.self_reference_ids):
                raise TaskRequestError("MULTI_REFERENCE_CONFIRMATION_REQUIRED", "请先确认模型支持所选自我参考图片")
            if selection.use_self and not self_ids:
                raise TaskRequestError("SELF_REFERENCE_MISSING", "自我参考图库为空，请先上传参考图片")
            frozen.self_ids = self_ids
            for identifier in self_ids:
                frozen.capture(gallery, identifier, kind="self", required=selection.use_self or bool(options.self_reference_ids))
        for identifier in dict.fromkeys(preset_ids):
            frozen.capture(gallery, identifier, kind="preset",
                           required=selection.mode == "edit_image" or identifier in options.reference_ids)
    return frozen


def check_image_budget(images: List[ReferenceImage]) -> Tuple[Dict[str, ReferenceImage], Dict[str, List[str]]]:
    """按发送顺序去重，一次遍历同时保留同图的有效 URL 和各项用途。"""
    unique: Dict[str, ReferenceImage] = {}
    uses: Dict[str, List[str]] = {}
    for image in images:
        digest = sha256(image.raw).hexdigest()
        if digest not in unique or not unique[digest].url and image.url:
            unique[digest] = image
        label = f"{image.role}: {image.subject}".strip(": ")
        if image.note:
            label += "; " + image.note
        labels = uses.setdefault(digest, [])
        if label not in labels:
            labels.append(label)
    if len(unique) > 8 or sum(len(image.raw) for image in unique.values()) > MAX_SOURCE_BYTES:
        raise TaskRequestError("REFERENCE_LIMIT_EXCEEDED", "合并后的源图最多 8 张、总计 40 MiB")
    return unique, uses
