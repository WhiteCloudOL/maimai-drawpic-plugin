"""可编辑的绘图意图说明及独立的固定工具规则。"""

from maibot_sdk import Field, PluginConfigBase
from typing import Dict, Optional


PROMPT_DEFAULTS = {
    "zh-CN": {
        "draw": "根据用户需求描述画面主体、场景、动作、构图和风格，结合当前对话中已知的信息创作新图。",
        "edit_image": "用户明确希望接续、修改或重绘已有图时调用。保留无需修改的画面特征。",
        "styled_draw": "需要指定画风或场景预设时调用，结合用户需求选择合适的预设。",
        "draw_styles": "指定风格、场景或询问预设列表时先查询可用预设，结合说明匹配当前需求。",
        "draw_status": "查询后台绘图任务的进度和结果，结合真实任务状态回复用户。",
        "planner_reminder": "结合上下文确认绘图意图，闲聊、否定和引用示例不触发。",
        "self_reminder": "自拍或自画像应使用机器人的自我图库，并结合已知的位置、活动、天气及合适的场景预设创作。缺额外素材时才取材。",
    },
    "en-US": {
        "draw": "Create a new image using the request and known conversation context, describing subjects, scene, action, composition and style.",
        "edit_image": "Call for an explicit continuation, modification or redraw of an existing image. Preserve features that need no changes.",
        "styled_draw": "Call when a particular style or scene preset is appropriate. Match the preset to the requested image.",
        "draw_styles": "List available presets for style or scene requests and match their descriptions to the request.",
        "draw_status": "Check background drawing progress and results. Reply using the actual task state.",
        "planner_reminder": "Confirm drawing intent in context. Skip casual discussion, negation and quoted examples.",
        "self_reminder": "Use the bot's gallery for selfies and self-portraits. Consider known location, activities, weather and suitable scene presets. Fetch references only if extra material is missing.",
    },
    "ja-JP": {
        "draw": "ユーザーの依頼と会話中の既知の情報に基づき、被写体、場面、動作、構図、画風を描写して新規画像を作成します。",
        "edit_image": "既存画像の明確な続き、修正、再描画に使用します。変更不要な特徴は維持します。",
        "styled_draw": "特定の画風や場面のプリセットが必要な場合、依頼に適したプリセットを選択します。",
        "draw_styles": "画風や場面の指定、一覧の問い合わせ時はプリセットを検索し、説明と依頼を照合します。",
        "draw_status": "描画タスクの進捗と結果を確認し、実際の状態に基づいて回答します。",
        "planner_reminder": "文脈で描画の意図を確認し、雑談・否定・引用例では描画しません。",
        "self_reminder": "自撮りや自画像にはボットの参照画像を使用し、既知の場所、活動、天気と適切な場面プリセットを考慮します。追加の素材が不足している場合だけ探します。",
    },
}

FIXED_RULES = {
    "zh-CN": {
        "draw": "提交新图任务，完成后发到当前会话。明确接续或改图时用 edit_image；同一任务只提交一次。",
        "edit_image": "提交图生图任务，源图必须是真实图片；可自动从本条或引用消息取图。缺图或模型不支持图生图时返回原因。",
        "styled_draw": "先用 draw_styles 查询预设，再填写 style 的精确名称。有源图走图生图，否则走文生图。",
        "draw_styles": "按 style_details.description 匹配需求，从 styles 取精确名称，并用 preset_details.available_tasks 核对绘图模式。",
        "draw_status": "查询当前会话的任务。使用真实 task_id，省略时查询最近任务。",
        "planner_reminder": "关键词只作提醒。新图用 draw，明确接续或改图用 edit_image。需要预设时先查 draw_styles。遵循原有回复规则，同一任务只提交一次。",
        "self_reminder": "画面明确包含机器人时设 self_reference=required。只画机器人且无需额外素材时填 material_sources=[]。自我参考及素材来源必须遵守当前开关。",
    },
    "en-US": {
        "draw": "Submit a new drawing task for delivery to the current chat. Use edit_image for continuation or editing. Submit each task once.",
        "edit_image": "Submit image editing with real source images from this or a quoted message. Report missing images or unsupported editing capability.",
        "styled_draw": "First query draw_styles and fill style with its exact name. Use image editing with source images, text-to-image otherwise.",
        "draw_styles": "Match style_details.description, take the exact name from styles and check preset_details.available_tasks.",
        "draw_status": "Query tasks in the current chat. Use a real task_id or omit it for the latest task.",
        "planner_reminder": "Keywords are cues. Use draw for a new image and edit_image for explicit continuation or editing. Query draw_styles for presets. Follow the existing reply policy and submit each task once.",
        "self_reminder": "Set self_reference=required when the bot is explicitly depicted. Set material_sources=[] when no extra materials are needed. Respect current reference and material switches.",
    },
    "ja-JP": {
        "draw": "新規描画を送信し、完了後に現在の会話へ届けます。続きや修正には edit_image を使用し、同じタスクは一度だけ送信します。",
        "edit_image": "実際の元画像を使って画像編集を送信します。現在のメッセージや引用から取得できます。画像不足や非対応の理由を返します。",
        "styled_draw": "先に draw_styles を確認し、style に正確な名称を指定します。元画像があれば画像編集、なければ文生図です。",
        "draw_styles": "style_details.description を照合し、styles の正確な名称を取り、preset_details.available_tasks で対応を確認します。",
        "draw_status": "現在の会話のタスクを確認します。実際の task_id を指定するか、省略して最新のタスクを確認します。",
        "planner_reminder": "キーワードは目安です。新規画像は draw、明確な続きや編集は edit_image を使用します。プリセットは draw_styles を確認します。既存の返信ルールに従い、同じタスクは一度だけ送信します。",
        "self_reminder": "ボットが明確に描かれる場合は self_reference=required を指定します。追加素材が不要なら material_sources=[] を指定します。現在の参照と素材設定に従います。",
    },
}

DRAWING_TOOL_NAMES = ("draw", "edit_image", "styled_draw", "draw_styles", "draw_status")
_DEFAULTS = PROMPT_DEFAULTS["zh-CN"]


def _prompt_field(name: str, label: str):
    return Field(
        default=_DEFAULTS[name], max_length=16000,
        json_schema_extra={"label": label, "input_type": "textarea", "rows": 3,
                           "hint": "固定要求：" + FIXED_RULES["zh-CN"][name]},
    )


class ToolPromptConfig(PluginConfigBase):
    """工作台中可修改的工具行为说明和 Planner 提醒。"""

    __ui_label__ = "提示词设置"
    draw: str = _prompt_field("draw", "新图 · draw")
    edit_image: str = _prompt_field("edit_image", "改图 · edit_image")
    styled_draw: str = _prompt_field("styled_draw", "预设绘图 · styled_draw")
    draw_styles: str = _prompt_field("draw_styles", "查询预设 · draw_styles")
    draw_status: str = _prompt_field("draw_status", "任务状态 · draw_status")
    planner_reminder: str = _prompt_field("planner_reminder", "绘图意图提醒")
    self_reminder: str = _prompt_field("self_reminder", "自我参考提醒")


class ToolPromptWorkspaceSchema(PluginConfigBase):
    tool_prompts: ToolPromptConfig = Field(default_factory=ToolPromptConfig)


def effective_prompt(name: str, overrides: Optional[Dict[str, str]] = None, *, locale: str = "zh-CN") -> str:
    """实际请求先使用当前说明，最后追加不可修改的调用规则。"""
    custom = PROMPT_DEFAULTS[locale][name] if overrides is None else overrides[name]
    return "\n".join(part for part in (custom.strip(), FIXED_RULES[locale][name]) if part)
