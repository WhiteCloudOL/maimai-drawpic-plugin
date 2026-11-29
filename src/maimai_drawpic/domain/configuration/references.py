"""用户显式开启的自我参考与素材来源设置。"""

from collections.abc import Mapping
from maibot_sdk import Field, PluginConfigBase
from pydantic import field_validator
from typing import Any, List, Literal

from .styles import ReferenceBindingsSchema


DEFAULT_MATERIAL_VISION_TIMEOUT_SECONDS = 60
MIN_MATERIAL_VISION_TIMEOUT_SECONDS = 30
DEFAULT_MATERIAL_VISION_ATTEMPTS = 3


def migrate_legacy_material_timeout(settings: Mapping[str, Any]) -> Mapping[str, Any]:
    """将已保存的旧版短超时迁移到新的最小值，不修改原配置。"""
    general = settings.get("general")
    if not isinstance(general, Mapping):
        return settings
    references = general.get("references")
    if not isinstance(references, Mapping):
        return settings
    seconds = references.get("material_vision_timeout_seconds")
    if not isinstance(seconds, int) or not 5 <= seconds < MIN_MATERIAL_VISION_TIMEOUT_SECONDS:
        return settings
    return {
        **settings,
        "general": {
            **general,
            "references": {**references, "material_vision_timeout_seconds": MIN_MATERIAL_VISION_TIMEOUT_SECONDS},
        },
    }


DEFAULT_SELF_REFERENCE_PROMPT = (
    "请参考图片保持图中人物的身份和辨识度，例如五官、发色、耳朵和尾巴。"
    "按本次绘图要求重新设计构图、姿势、镜头和场景，用户指定的服装或外观变化优先。"
    "没有明确版式要求时，生成一幅完整的新插画，"
    "仅在用户明确要求时使用三视图、设定稿或拼图布局。"
)


class ReferenceConfig(PluginConfigBase):
    self_reference_enabled: bool = Field(default=False, description="允许识别并描绘机器人自身", json_schema_extra={"label": "启用自我参考"})
    self_reference_prompt: str = Field(
        default=DEFAULT_SELF_REFERENCE_PROMPT,
        max_length=16000,
        description="实际使用自我参考图时加入绘图请求的通用提示词",
        json_schema_extra={
            "label": "自我参考提示词",
            "input_type": "textarea",
            "rows": 5,
            "hint": "使用自我参考图时加入，可指定需要保留的角色特征和构图要求。留空停用这段提示词。",
        },
    )
    self_names: List[str] = Field(default=["麦麦"], max_length=32, description="当前机器人的名称和别称，用于原始请求中的自身指向识别", json_schema_extra={"label": "机器人称呼"})
    self_keywords: List[str] = Field(default=["自拍", "画", "绘图"], max_length=32, description="宿主进入本轮规划后用于绘图提醒的关键词；不直接触发回复、绘图或自我参考", json_schema_extra={"label": "触发关键词", "hint": "例如：自拍、画、绘图。命中后提醒判断是否绘图，自身形象仍按语义识别。回车或逗号添加，留空关闭提醒。"})
    self_reference_ids: List[str] = Field(default=[], max_length=8, description="明确选择的相容自我图片；留空时按 tag 选一张", json_schema_extra={"label": "自我参考图片", "hint": "留空时按图库 tag 选择一张，未命中则使用默认图；需要固定形象时再选择图片。"})
    multi_reference_confirmed: bool = Field(default=False, description="已通过对话框确认当前配置与多图合用方式；切换模型仍需自行核实", json_schema_extra={"label": "已确认多图参考"})
    material_model: str = Field(default="vlm", min_length=1, max_length=206, description="vlm 或 task:planner/task:replyer/task:vlm 使用宿主任务；model:名称严格指定具体模型", json_schema_extra={"label": "识别模型", "hint": "建议选择快速多模态模型。可跟随 planner、replyer、vlm，或填写 MaiBot 中已配置的模型名称。"})
    material_vision_timeout_seconds: int = Field(
        default=DEFAULT_MATERIAL_VISION_TIMEOUT_SECONDS, ge=MIN_MATERIAL_VISION_TIMEOUT_SECONDS, le=300, strict=True,
        description="候选图单次视觉识别的最长等待时间",
        json_schema_extra={"label": "视觉识别超时（秒）", "hint": "默认 60 秒，可设 30～300 秒。单次识别受素材准备剩余时间限制。"},
    )
    material_vision_attempts: int = Field(
        default=DEFAULT_MATERIAL_VISION_ATTEMPTS, ge=1, le=4, strict=True,
        description="每张候选图视觉识别的总尝试次数，含首次",
        json_schema_extra={"label": "视觉识别尝试次数", "hint": "默认共 3 次，含首次，可设 1～4 次。识别结果不匹配时直接检查下一张。"},
    )
    material_preparation_timeout_seconds: int = Field(
        default=90, ge=30, le=600, strict=True,
        description="单个任务准备参考素材的总时限，包含下载和视觉识别重试",
        json_schema_extra={"label": "素材准备总超时（秒）", "hint": "默认 90 秒，可设 30～600 秒。包含搜索、下载和识别，从准备参考素材时开始计时。"},
    )
    allow_chat_material_search: bool = Field(default=False, description="允许从当前真实聊天流的有限近期记录中查找素材", json_schema_extra={"label": "允许聊天记录取材", "hint": "仅在继续改图、重新生成等明确接续前图的任务中查找。"})
    chat_material_search_limit: int = Field(default=50, ge=1, le=200, strict=True, description="每次任务最多检查的近期聊天消息条数", json_schema_extra={"label": "聊天记录搜索上限（条）", "hint": "推荐 50 条，可设 1～200 条。仅查找当前聊天最近 24 小时内的消息，最多选取 6 张候选图。"})
    allow_web_material_search: bool = Field(default=False, description="允许通过选定搜索服务查找缺少的素材", json_schema_extra={"label": "允许网络素材搜索", "hint": "仅为具体角色、特定物件或明确的参考图请求搜索。"})
    allow_material_multi_reference: bool = Field(
        default=False,
        strict=True,
        description="允许把多张聊天或网络素材用于同一次绘图",
        json_schema_extra={
            "label": "多图参考",
            "hint": "默认最多加入一张自动取得的素材图。开启后可为多个明确需求分别取图，请确认绘图模型支持多图输入。",
        },
    )
    web_search_provider: Literal["maibot", "deepseek"] = Field(default="maibot", description="网络素材检索所用的搜索服务", json_schema_extra={"label": "搜索服务", "hint": "MaiBot 使用宿主已配置的搜索服务；DeepSeek 使用单独填写的 API Key。"})
    deepseek_api_key: str = Field(default="", max_length=512, description="DeepSeek 搜索 API 密钥，仅保存在工作台设置中", json_schema_extra={"label": "DeepSeek API Key", "input_type": "password", "hint": "留空保留已配置的密钥。Search API 返回网页，插件从网页提取候选图片。"})

    @property
    def enabled_material_sources(self) -> List[str]:
        return [
            name for name, enabled in (
                ("chat", self.allow_chat_material_search),
                ("web", self.allow_web_material_search),
            ) if enabled
        ]

    @field_validator("self_names", "self_keywords")
    @classmethod
    def validate_identity_hints(cls, names: List[str]) -> List[str]:
        if any(not name.strip() or len(name) > 80 for name in names):
            raise ValueError("名称、别称和触发关键词必须是 1～80 个字符")
        return list(dict.fromkeys(name.strip() for name in names))

    @field_validator("material_model")
    @classmethod
    def validate_material_model(cls, value: str) -> str:
        if not value.strip() or value.strip() == "model:":
            raise ValueError("识别模型不能为空")
        return value.strip()


class ReferenceWorkspaceSchema(PluginConfigBase):
    """仅生成工作台表单字段，不新增持久配置节。"""

    references: ReferenceConfig = Field(default_factory=ReferenceConfig)
    bindings: ReferenceBindingsSchema = Field(default_factory=ReferenceBindingsSchema)

