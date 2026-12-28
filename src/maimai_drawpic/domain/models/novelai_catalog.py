"""NovelAI 普通图片生成预设；不混入需要遮罩的 inpainting 专用模型。"""

from typing import Any, Dict

from ..parameters import validate_character_slots


# 官方未公开普通绘图模型目录接口，不能把文本模型接口当作图片目录。
# 2026-12-27 对照 https://docs.novelai.net/en/image/models/ 核对模型系列，V5 优先。
NOVELAI_DEFAULT_MODELS = (
    "nai-diffusion-5-full",
    "nai-diffusion-5-curated",
)
NOVELAI_PRESET_MODELS = NOVELAI_DEFAULT_MODELS + (
    "nai-diffusion-4-5-full",
    "nai-diffusion-4-5-curated",
    "nai-diffusion-4-full",
    "nai-diffusion-4-curated-preview",
    "nai-diffusion-3",
    "nai-diffusion-furry-3",
)
NOVELAI_PRESET_HINT = (
    "NovelAI 官方模型预设（2026-12-27 核对），不是在线接口结果。"
    "包含 V5、V4.5、V4、V3，实际权限以账号为准。可在同一列表中手动添加兼容服务的模型 ID。"
)


def validate_character_prompts(model: str, options: Dict[str, Any], *, include_negative: bool = True) -> None:
    """按模型校验正反向角色槽位，避免超限配置逐个触发提示词改写。"""
    normalized = model.strip().casefold()
    if normalized.startswith("nai-diffusion-5"):
        limit = 22
    elif normalized.startswith("nai-diffusion-4"):
        limit = 6
    elif normalized in {"nai-diffusion-3", "nai-diffusion-furry-3"}:
        limit = 0
    else:
        return

    keys = ("v4_prompt", "v4_negative_prompt") if include_negative else ("v4_prompt",)
    for key in keys:
        if key not in options or (key == "v4_negative_prompt" and options[key] is None):
            continue
        count = validate_character_slots(key, options[key])
        if not limit and count:
            raise ValueError("NovelAI V3 不支持独立角色提示词，请改用 V4 或 V5")
        if count > limit:
            raise ValueError(f"扩展参数 {key} 超出当前 NovelAI 模型的 {limit} 个角色上限")
