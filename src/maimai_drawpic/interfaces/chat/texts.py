from __future__ import annotations

from .image_reply import ReplyTextSpan
from ...application.routing import ProviderRouter
from ...domain.styles import StylePromptResolver
from ...domain.task_errors import public_status
from ...infrastructure.storage.tasks import DrawTaskRecord
from ...domain.models.openai_profiles import normalize_openai_mode


def format_openai_mode(mode: str) -> str:
    """统一显示 RinkoAI 与 New API 聊天绘图模式名称。"""

    normalized = normalize_openai_mode(mode)
    if normalized == "rinkoai":
        return "RinkoAI 兼容（rinkoai）"
    if normalized == "chat_completions":
        return "Chat Completion 绘图兼容（New API）"
    return normalized


def build_command_usage_text() -> str:
    """构建基础命令用法文本。"""

    return "\n".join(
        [
            "可用子命令",
            "/绘图 模型",
            "查看从 1 开始编号的可用模型列表。",
            "/绘图 模型 <平台名称/模型名称或索引>，例如 /绘图 模型 OpenAI_Compatible/gpt-image-2.6-flare 或 /绘图 模型 1。",
            "",
            "/绘图 状态",
            "查看当前会话首选模型、备选模型、兼容模式、额度与绘图任务。",
            "",
            "/绘图 兼容模式",
            "查看或设置 OpenAI 兼容模式，仅对 OpenAI 提供商生效。",
            "",
            "/绘图 文生图 <正向提示词> [--反向 <反向提示词>]",
            "强制发起后台文生图；如果同条消息附带或引用图片，会提示改用图生图。",
            "",
            "/绘图 图生图 <正向提示词> [--反向 <反向提示词>]",
            "强制发起后台图生图，需在同一条消息中附带或引用至少一张图片，支持多张。",
            "",
            "/绘图 风格 <风格名称> <正向提示词> [--反向 <反向提示词>]",
            "指定绘图预设，填写 none 可跳过预设。附图、引用图片或选中参考图时使用图生图。",
            "",
            "/绘图 nai",
            "查看 NAI 模型、Anime/Furry/Background mode、画师标签、参数与绘图用法。",
            "",
            "/绘图 添加/减少/设置 群聊/用户 群ID/用户ID 数量",
            "管理员调整群聊或用户当前周期剩余绘图次数。",
            "例如：/绘图 设置 用户 12345678 10",
        ]
    )


def _default_model(router: ProviderRouter) -> str:
    configured = router.config.general.default_model.strip()
    if configured and not router.get_model_provider(configured):
        return configured
    return router.resolve_default_model() if router.get_all_models() else ""


def _model_label(router: ProviderRouter, model: str) -> str:
    if not model:
        return "未配置"
    return model if router.get_model_provider(model) else f"{model}（当前不可用）"


def _fallback_label(router: ProviderRouter, primary: str) -> str:
    enabled = " → ".join(router.resolve_fallback_models(primary)) or "未启用"
    reason = router.get_fallback_model_unavailable_reason(primary)
    return f"{enabled}（{reason}）" if reason else enabled


def build_model_text(router: ProviderRouter, session_preference: dict[str, str]) -> str:
    """构建模型列表文本。"""

    models = router.get_all_models()
    current_model = session_preference["model"] or _default_model(router)
    fallback_model_text = _fallback_label(router, current_model)
    lines = [
        f"当前首选模型：{_model_label(router, current_model)}",
        f"生图备选模型：{fallback_model_text}",
        "使用 /绘图 模型 <平台名称/模型名称> 或 /绘图 模型 <索引> 切换。",
        "索引以当前列表为准，增删模型或启停平台后请重新查看列表。",
        "",
    ]
    lines.extend(f"{index}. {model}" for index, model in enumerate(models, 1))
    if not models:
        lines.append("暂无可用模型，请在工作台添加并启用绘图平台。")
    return "\n".join(lines)


def build_session_status_text(
    router: ProviderRouter,
    session_preference: dict[str, str],
    latest_task: DrawTaskRecord | None,
    *,
    quota_text: str,
) -> str:
    """构建当前会话的绘图状态文本。"""

    default_model = _default_model(router)
    model_name = session_preference["model"] or default_model
    lock_status = "已锁定" if session_preference["model"] else "未锁定，跟随默认首选模型"
    openai_mode_text = format_openai_mode(session_preference["openai_compatibility_mode"]) or "未锁定，跟随模型配置"
    _, novelai = router.novelai_selection(session_preference["model"])
    novelai_mode_text = session_preference.get("novelai_mode") or novelai.default_mode
    novelai_artist_tags = session_preference.get("novelai_artist_tags") or novelai.default_artist_tags.strip()
    task_text = _format_task(latest_task)
    fallback_model_text = _fallback_label(router, model_name)
    return "\n".join(
        [
            f"当前首选模型：{_model_label(router, model_name)}",
            f"会话首选模型状态：{lock_status}",
            f"生图备选模型：{fallback_model_text}",
            f"OpenAI 兼容模式：{openai_mode_text}（仅对 OpenAI 提供商生效）",
            f"NovelAI 模式：{novelai_mode_text}（仅对 NAI 提供商生效）",
            f"NovelAI 画师标签：{novelai_artist_tags or '未配置'}（仅对 NAI 提供商生效）",
            f"默认首选模型：{_model_label(router, default_model)}",
            f"当前绘图任务：{task_text}",
            f"用户次数：{quota_text}",
        ]
    )


def build_style_text(resolver: StylePromptResolver) -> str:
    """构建全平台风格模板说明。"""

    return "\n".join("".join(span.text for span in line) for line in build_style_reply_lines(resolver))


def build_style_reply_lines(
    resolver: StylePromptResolver,
) -> list[list[ReplyTextSpan]]:
    """构建风格列表的富文本行，描述使用弱化样式。"""

    details = resolver.get_style_details()
    lines: list[list[ReplyTextSpan]] = [
        [ReplyTextSpan(f"默认风格：{resolver.config.default_style.strip() or '未配置（保持普通绘图）'}")],
        [ReplyTextSpan("")],
        [ReplyTextSpan("可用风格：" if details else "可用风格：未配置")],
    ]
    for detail in details:
        style_line = [ReplyTextSpan(f"· {detail.name}")]
        if detail.description:
            style_line.append(
                ReplyTextSpan(
                    f" —— {detail.description}",
                    style="muted",
                )
            )
        lines.append(style_line)
    lines.extend(
        [
            [ReplyTextSpan("")],
            [ReplyTextSpan("用法：/绘图 风格 <风格名称> <正向提示词> [--反向 <反向提示词>]")],
            [ReplyTextSpan("同一条消息附带或引用图片时自动执行图生图，否则执行文生图。")],
            [ReplyTextSpan("插件风格适用于所有平台，只处理提示词模板，不会修改 NovelAI mode。")],
        ]
    )
    return lines


def build_novelai_text(router: ProviderRouter, session_preference: dict[str, str]) -> str:
    """构建 NovelAI 子命令状态与用法。"""

    model, config = router.novelai_selection(session_preference["model"])
    mode = session_preference.get("novelai_mode") or config.default_mode
    session_artist_tags = session_preference.get("novelai_artist_tags", "")
    artist_tags = session_artist_tags or config.default_artist_tags.strip()
    return "\n".join(
        [
            f"当前 NAI 模型：{model or '未配置'}",
            f"当前 NAI mode：{mode}",
            f"当前 NAI 画师标签：{artist_tags or '未配置'}（{'会话设置' if session_artist_tags else '插件默认配置'}）",
            f"采样参数：sampler={config.sampler}，steps={config.steps}，scale={config.scale}，seed={config.seed}",
            f"图生图参数：strength={config.img2img_strength}，noise={config.img2img_noise}",
            f"可用 NAI 模型：{'、'.join(router.get_novelai_models()) or '未配置'}",
            "",
            "/绘图 nai 模式 [anime|furry|background|跟随]",
            "/绘图 nai 画师 [画师标签|跟随]",
            "/绘图 nai 模型 [平台名称/NAI模型名]",
            "/绘图 nai 参数",
            "/绘图 nai 文生图 <正向提示词> [--反向 <反向提示词>]",
            "/绘图 nai 图生图 <正向提示词> [--反向 <反向提示词>]",
            "/绘图 nai <正向提示词> [--反向 <反向提示词>]（有源图时自动图生图）",
            "/绘图 nai furry <提示词>（仅本次使用指定 mode；anime/background 同理）",
        ]
    )


def build_compatible_mode_text(current_mode: str) -> str:
    """构建兼容模式说明。"""

    mode_text = format_openai_mode(current_mode) or "未锁定，跟随模型配置"
    return "\n".join(
        [
            f"当前 OpenAI 兼容模式：{mode_text}",
            "该设置仅对 OpenAI 提供商生效。",
            "",
            "可选模式：",
            "auto：自动选择，推荐默认使用",
            "images_api：OpenAI 标准 Images API",
            "rinkoai：RinkoAI 兼容，仅用于 api.rinko.ai 的 NAI 系列文生图",
            "chat_completions：Chat Completion 绘图兼容（New API），支持文生图与图生图",
            "",
            "不设置会话兼容模式时，会跟随当前模型所属实例的默认兼容模式。",
            "使用 /绘图 兼容模式 跟随 可清空会话设置。",
            "示例：/绘图 兼容模式 images_api",
        ]
    )


def build_quota_adjust_text(action_label: str, scope_label: str, target_id: str, remaining: int) -> str:
    """构建次数调整结果文本。"""

    return f"已{action_label}{scope_label} {target_id} 的当前周期剩余绘图次数。\n当前剩余：{remaining} 次"


def _format_task(record: DrawTaskRecord | None) -> str:
    if record is None:
        return "无"
    status_map: dict[str, str] = {
        "pending": "等待中",
        "running": "进行中",
        "completed": "已完成",
        "failed": "失败",
        "rejected": "审核拦截",
        "cancelled": "已取消",
        "unconfirmed": "生成状态未确认",
    }
    status = public_status(record.status, record.error)
    status_text = status_map.get(status, status)
    if record.delivery == "unconfirmed" and status != "unconfirmed":
        status_text = "已取消等待，送达未确认" if status == "cancelled" else "已生成，送达未确认"
    elif record.delivery == "partial":
        status_text = f"已生成，仅发送 {record.sent_count}/{record.expected_delivery_count} 张"
    elif record.error and record.error["code"] == "DELIVERY_FAILED":
        status_text = "已生成，投递失败"
    return f"{status_text}，task_id={record.task_id}，模型={record.model}，更新时间={record.updated_at:%m-%d %H:%M}"
