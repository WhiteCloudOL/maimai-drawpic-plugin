"""模型目录的名称边界和展示规则，不根据名称猜测并写入任务能力。"""

import re

from .aliyun_profiles import resolve_aliyun_model_profile

MAX_MODEL_ID_LENGTH = 300
# 实例名最长 80 个字符，完整选择器还包含一个分隔符。
MAX_MODEL_SELECTOR_LENGTH = 80 + 1 + MAX_MODEL_ID_LENGTH


def is_image_candidate(model: str) -> bool:
    """仅用于模型选择器的初始筛选，用户仍可展开接口返回的全部模型。"""
    return (
        re.search(r"image|imagen|seedream|cogview|kolors|flux|dall[-_]e|stable[-_]diffusion|nano[-_ ]?banana|nai[-_]diffusion", model, re.I) is not None
    )


def is_supported_aliyun_image(model: str) -> bool:
    """百炼发现只展示插件已接入的图像家族，不混入万象或视频模型。"""
    profile = resolve_aliyun_model_profile(model)
    return profile.family != "legacy" and (profile.supports_draw or profile.supports_edit)
