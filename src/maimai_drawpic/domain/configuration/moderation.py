"""configuration/moderation.py 的强类型配置定义。"""

from maibot_sdk import Field, PluginConfigBase

from .review_templates import IMAGE_REVIEW, PROMPT_REVIEW


class PromptModerationConfig(PluginConfigBase):
    """提示词审核配置。"""

    __ui_label__ = "提示词审核"
    __ui_order__ = 12

    enabled: bool = Field(
        default=False,
        description="是否启用提示词审核",
        json_schema_extra={
            "label": "启用提示词审核",
            "hint": "启用后，文生图和图生图的提示词会先交给所选模型审核",
            "order": 0,
        },
    )
    review_prompt: str = Field(
        default=PROMPT_REVIEW["zh-CN"],
        description="提示词审核模板，支持 {user_prompt} 占位符",
        json_schema_extra={
            "label": "提示词审核提示词",
            "hint": "默认按全年龄标准审核。用 {user_prompt} 引用绘图描述。请让模型明确返回 PASS 或 REJECT。",
            "input_type": "textarea",
            "order": 1,
        },
    )


class ImageModerationConfig(PluginConfigBase):
    """生成图片审核配置。"""

    __ui_label__ = "生成图片审核"
    __ui_order__ = 13

    enabled: bool = Field(
        default=False,
        description="是否启用生成图片审核",
        json_schema_extra={
            "label": "启用生成图片审核",
            "hint": "启用后，生成完成的图片会先交给所选模型审核，通过后才发送",
            "order": 0,
        },
    )
    review_prompt: str = Field(
        default=IMAGE_REVIEW["zh-CN"],
        description="生成图片审核模板，支持 {user_prompt} 占位符",
        json_schema_extra={
            "label": "生成图片审核提示词",
            "hint": "默认按全年龄标准审核实际画面。可用 {user_prompt} 引用绘图描述。请让模型明确返回 PASS 或 REJECT。",
            "input_type": "textarea",
            "order": 1,
        },
    )
