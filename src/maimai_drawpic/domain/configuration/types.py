"""绘图配置共享的枚举类型。"""

from typing import Literal

NovelAIModelId = Literal[
    "nai-diffusion-5-full",
    "nai-diffusion-5-curated",
    "nai-diffusion-4-5-full",
    "nai-diffusion-4-5-curated",
    "nai-diffusion-4-full",
    "nai-diffusion-4-curated-preview",
    "nai-diffusion-3",
    "nai-diffusion-furry-3",
]

QuotaPeriodMode = Literal["daily", "weekly", "monthly", "once"]

AccessListMode = Literal["blacklist", "whitelist"]

# MaiBot 同时列出语音、向量等不能用于 llm.generate 的专用任务。
_NON_GENERATION_TASKS = {"voice", "tts", "embedding", "image_embedding", "web_search"}


def is_generation_task(name: str) -> bool:
    return (
        name.isidentifier() and not name.startswith("_") and len(name) <= 200 and name not in _NON_GENERATION_TASKS
    )


def validate_llm_selection(value: str) -> str:
    value = value.strip()
    if not value or value == "model:":
        raise ValueError("模型名称不能为空")
    if value.startswith("task:") and not is_generation_task(value[5:]):
        raise ValueError("请选择可用于生成文本的 MaiBot 任务组")
    return value


ProxyScheme = Literal["http", "https"]

CommandReplyMode = Literal["图片", "文本"]

ComfyUIPromptMode = Literal["single_prompt", "positive_negative"]

NovelAIMode = Literal["anime", "furry", "background"]

AliyunImageInputMode = Literal["auto", "base64", "url"]

AliyunPromptExtendMode = Literal["direct", "agent"]

AliyunKlingResultType = Literal["single", "series"]

VolcengineResponseFormat = Literal["url", "b64_json"]

VolcengineSequentialMode = Literal["disabled", "auto"]
