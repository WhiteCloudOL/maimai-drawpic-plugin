"""规划阶段触发、缓存前缀和具体模型路由，不调用收费模型。"""

from copy import deepcopy
from types import SimpleNamespace
import asyncio
import json

import pytest

from test_references import module
from test_workspace import make_plugin


def item(kind, text="", identity="message-1"):
    return {"item_type": kind, "meta": {"item_id": identity, "logical_turn_id": None, "timestamp": "2026-11-14T12:00:00"},
            "parts": [{"type": "text", "text": text}]}


def user(text, identity="message-1", attributes='user="用户"'):
    return item("UserMessageItem", f'<message msg_id="1" time="12:00:00" {attributes}>\n{text}\n</message>', identity)


TOOLS = [{"type": "function", "function": {"name": "draw"}}, {"type": "function", "function": {"name": "edit_image"}}]


@pytest.mark.parametrize("message,keywords,tools,expected", [
    ("发张自拍", ["自拍", "画"], TOOLS, True),
    ("帮我画只猫", ["自拍", "画"], TOOLS, True),
    ("DRAW a cat", ["draw"], TOOLS, True),
    ("下午好", ["自拍", "画"], TOOLS, False),
    ("画只猫", [], TOOLS, False),
    ("画只猫", ["画"], [], False),
    ("画只猫", ["画"], [{"function": {"name": "unrelated"}}], False),
])
def test_reminder_only_for_matching_current_user_and_available_tool(message, keywords, tools, expected):
    planner = module("application.references.planner")
    history = [item("SystemMessageItem", "固定系统提示词", "system"), user(message), item("UserMessageItem", "宿主最终提示", "tail")]
    original = deepcopy(history)
    result = planner.drawing_reminder_items(history, tools, keywords)
    assert (result is not None) is expected
    assert history == original
    if result is not None:
        assert result[:2] == history[:2] and result[-1] == history[-1]
        assert result[2]["meta"]["item_id"] == planner.REMINDER_ID
        assert planner.drawing_reminder_items(result, tools, keywords) is None


@pytest.mark.parametrize("after", [
    item("AssistantMessageItem", "已经回复", "assistant"),
    item("FunctionCallItem", "已提交画图", "call"),
    item("FunctionCallOutputItem", "任务已受理", "output"),
    user("机器人发言里的画", "self", 'user="麦麦" is_self_message="true"'),
    user("今天天气如何", "new"),
])
def test_reminder_does_not_reuse_keywords_from_old_turns_or_bot(after):
    planner = module("application.references.planner")
    history = [user("画一只猫"), after, item("UserMessageItem", "本轮即时提示", "tail")]
    assert planner.drawing_reminder_items(history, TOOLS, ["画"]) is None


def test_reminder_uses_stable_suffix_without_keyword_or_user_content():
    planner = module("application.references.planner")
    a = planner.drawing_reminder_items([user("画秘密角色A")], TOOLS, ["画"])
    b = planner.drawing_reminder_items([user("自拍")], TOOLS, ["自拍"])
    assert a[-1]["parts"] == b[-1]["parts"]
    assert "秘密角色A" not in a[-1]["parts"][0]["text"]
    for locale in ("zh-CN", "en-US", "ja-JP"):
        assert planner.drawing_reminder_items([user("画")], TOOLS, ["画"], locale=locale)[-1]["parts"]


def test_planner_hook_preserves_host_fields_without_starting_models_or_tasks(make_plugin):
    async def run():
        plugin = make_plugin(False)
        # 自我参考默认关闭，但绘图意图提醒可用。
        assert not plugin.config.general.references.self_reference_enabled
        args = dict(items=[user("画只猫")], tool_definitions=TOOLS, item_schema_version=1, session_id="real-session",
                    selected_history_count=1, built_message_count=1, selection_reason="宿主放行")
        result = await plugin.handle_drawing_keyword_reminder(**args)
        changed = result["modified_kwargs"]
        assert changed["session_id"] == "real-session" and changed["selection_reason"] == "宿主放行"
        assert changed["tool_definitions"] == TOOLS and changed["selected_history_count"] == 1
        assert result["action"] == "continue"
        assert "self_reference" not in changed["items"][-1]["parts"][0]["text"]
        plugin.config.general.references.self_keywords = []
        assert "modified_kwargs" not in await plugin.handle_drawing_keyword_reminder(**args)
    asyncio.run(run())


@pytest.mark.parametrize("chat,web,allowed", [
    (False, False, []), (True, False, ["chat"]), (False, True, ["web"]), (True, True, ["chat", "web"]),
])
def test_planner_exposes_only_enabled_material_sources_without_keyword_reminder(make_plugin, chat, web, allowed):
    from jsonschema import Draft202012Validator

    async def run():
        plugin = make_plugin(False)
        refs = plugin.config.general.references
        refs.allow_chat_material_search = chat
        refs.allow_web_material_search = web
        refs.self_keywords = []
        schemas = module("interfaces.tools.schemas")
        tool_definitions = [
            {"type": "function", "function": {"name": name, "parameters": schema}}
            for name, schema in (
                ("draw", schemas.DRAW_TOOL_PARAMETERS_SCHEMA),
                ("edit_image", schemas.EDIT_IMAGE_TOOL_PARAMETERS_SCHEMA),
                ("styled_draw", schemas.STYLED_DRAW_TOOL_PARAMETERS_SCHEMA),
                ("other_tool", schemas.DRAW_TOOL_PARAMETERS_SCHEMA),
            )
        ]
        original = deepcopy(tool_definitions)
        items = [user("帮我画只猫")]
        result = await plugin.handle_drawing_keyword_reminder(
            items=items, tool_definitions=tool_definitions, item_schema_version=1, session_id="real-session",
        )
        kwargs = result.get("modified_kwargs", {})
        assert kwargs.get("items", items) == items
        tools = kwargs.get("tool_definitions", tool_definitions)
        assert tools[-1] == original[-1]
        assert tool_definitions == original
        for tool in tools[:-1]:
            params = tool["function"]["parameters"]
            fields = params["properties"]["reference_options"]["properties"]
            sources = fields["material_sources"]
            assert sources["items"].get("enum", []) == allowed
            assert sources["maxItems"] == len(allowed)
            assert ("用 chat" in sources["description"]) is chat
            assert ("用 web" in sources["description"]) is web
            assert ("web_reference_subject" in fields) is web
            Draft202012Validator.check_schema(params)
            validator = Draft202012Validator(params)
            validator.validate({"prompt": "画猫", "reference_options": {"material_sources": allowed}})
            for disabled in {"chat", "web"} - set(allowed):
                assert not validator.is_valid({"prompt": "画猫", "reference_options": {"material_sources": [disabled]}})

    asyncio.run(run())


@pytest.mark.parametrize("locale", ["zh-CN", "en-US", "ja-JP"])
def test_self_reference_reminder_is_only_injected_when_enabled(locale):
    planner = module("application.references.planner")
    history = [user("@汀芽 自画像")]
    off = planner.drawing_reminder_items(history, TOOLS, ["画"], locale=locale)
    on = planner.drawing_reminder_items(history, TOOLS, ["画"], locale=locale, self_reference_enabled=True)
    assert "self_reference" not in off[-1]["parts"][0]["text"]
    assert "self_reference=required" in on[-1]["parts"][0]["text"]
    assert "material_sources=[]" in on[-1]["parts"][0]["text"]
    assert on[:-1] == off[:-1] == history


def test_planner_hook_respects_chat_access(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin(False)
        plugin.config.general.group_access_mode = "whitelist"
        plugin.config.general.group_access_ids = ["100"]
        async def existing(stream_id):
            assert stream_id == "real-session"
            return {"stream_id": stream_id, "group_id": "200", "user_id": "300", "platform": "qq"}
        monkeypatch.setattr(plugin, "_require_stream_service", lambda: SimpleNamespace(existing_stream_context=existing))
        result = await plugin.handle_drawing_keyword_reminder(
            items=[user("画只猫")], tool_definitions=TOOLS, item_schema_version=1, session_id="real-session")
        assert "modified_kwargs" not in result
    asyncio.run(run())


def test_editable_tool_and_planner_prompts_save_reload_and_keep_protocol(make_plugin):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:
            snapshot = await plugin.workspace_bootstrap()
            values = snapshot["settings"]
            prompts = values["general"]["tool_prompts"]
            config = module("domain.configuration.tool_prompts")
            assert set(snapshot["tool_prompt_fields"]) == set(prompts)
            for name in config.DRAWING_TOOL_NAMES:
                prompts[name] = f"自定义{name}说明"
            prompts["draw_status"] = ""
            prompts["planner_reminder"] = "判断是否真的需要图片"
            prompts["self_reminder"] = "结合天气与正在做的事情"
            values["general"]["references"]["self_reference_prompt"] = "保留角色特征"
            values["general"]["prompt_review_prompt"] = "自定义提示词审核标准"
            values["general"]["image_review_prompt"] = "自定义图片审核标准"
            saved = await plugin.workspace_settings_save(json.dumps(values), snapshot["revision"])
            assert saved["saved"], saved
            schema_module = module("interfaces.tools.schemas")
            tools = [{"type": "function", "function": {
                "name": name, "description": config.effective_prompt(name),
                "parameters": getattr(schema_module, f"{name.upper()}_TOOL_PARAMETERS_SCHEMA"),
            }} for name in config.DRAWING_TOOL_NAMES]
            original = deepcopy(tools)
            history = [user("帮我画自拍")]
            result = await plugin.handle_drawing_keyword_reminder(
                items=history, tool_definitions=tools, item_schema_version=1, session_id="real-session",
            )
            reminder = result["modified_kwargs"]["items"][-1]["parts"][0]["text"]
            assert "判断是否真的需要图片" in reminder and "结合天气与正在做的事情" not in reminder
            for tool in result["modified_kwargs"]["tool_definitions"]:
                function = tool["function"]
                name = function["name"]
                assert function["description"] == config.effective_prompt(name, prompts)
                assert function["description"].endswith(config.FIXED_RULES["zh-CN"][name])
                if name in ("draw", "edit_image", "styled_draw"):
                    assert function["parameters"]["properties"]["reference_options"]["properties"]["material_sources"]["maxItems"] == 0
            assert tools == original and len(history) == 1
            # 工具说明与关键词注入独立，普通请求仍使用已保存的工具说明。
            ordinary = [user("你好")]
            result = await plugin.handle_drawing_keyword_reminder(
                items=ordinary, tool_definitions=tools, item_schema_version=1, session_id="real-session",
            )
            assert result["modified_kwargs"]["items"] == ordinary
            assert result["modified_kwargs"]["tool_definitions"][-1]["function"]["description"] == config.FIXED_RULES["zh-CN"]["draw_status"]
        finally:
            await plugin.on_unload()
        plugin = make_plugin()
        await plugin.on_load()
        try:
            reloaded = (await plugin.workspace_bootstrap())["settings"]["general"]
            assert reloaded["tool_prompts"] == prompts
            assert reloaded["references"]["self_reference_prompt"] == "保留角色特征"
            assert reloaded["prompt_review_prompt"] == "自定义提示词审核标准"
            assert reloaded["image_review_prompt"] == "自定义图片审核标准"
        finally:
            await plugin.on_unload()
    asyncio.run(run())


def test_deferred_tool_prompt_customization_preserves_cached_search_results(make_plugin):
    planner = module("application.references.planner")
    prompts = make_plugin(False).config.general.tool_prompts.model_dump()
    prompts.update(draw="根据当前对话绘制自然场景", self_reminder="关注天气和活动")
    tool_search = [{"function": {"name": "tool_search"}}]
    catalog = item("SystemMessageItem", "<system-reminder>\n以下工具当前未直接暴露给你，但可以通过 tool_search 工具发现并在后续轮次中使用：\n1. draw: 原说明\n2. other: 其他工具\n</system-reminder>", "system")
    history = [catalog, user("画你的自拍")]
    result = planner.drawing_reminder_items(history, tool_search, ["自拍"], prompts=prompts, self_reference_enabled=True)
    assert result[:-1] == history
    assert "根据当前对话绘制自然场景" in result[-1]["parts"][0]["text"]
    assert "关注天气和活动" in result[-1]["parts"][0]["text"] and "self_reference=required" in result[-1]["parts"][0]["text"]
    non_keyword = planner.drawing_reminder_items([catalog, user("你好")], tool_search, ["自拍"], prompts=prompts)
    ordinary_text = non_keyword[-1]["parts"][0]["text"]
    assert ordinary_text.startswith("[绘图工具说明]") and "根据当前对话绘制自然场景" in ordinary_text
    assert "关键词只作提醒" not in ordinary_text and "关注天气和活动" not in ordinary_text
    call = {**item("FunctionCallItem", "", "call"), "tool_call": {"func_name": "tool_search", "call_id": "search"}}
    output = {**item("FunctionCallOutputItem", "", "result"), "call_id": "search", "tool_name": "tool_search",
              "output": json.dumps({"matched_tool_names": ["draw", "other"]}), "success": True}
    history.extend([call, output])
    original = deepcopy(history)
    result = planner.drawing_reminder_items(history, tool_search, ["自拍"], prompts=prompts, enabled_sources=["web"])
    assert result[:-1] == original and history == original
    text = result[-1]["parts"][0]["text"]
    assert "根据当前对话绘制自然场景" in text and '["web"]' in text
    assert "关注天气和活动" not in text and "self_reference=off" in text
    assert planner.drawing_reminder_items(result, tool_search, ["自拍"], prompts=prompts) is None
    unavailable = deepcopy(history)
    unavailable[0]["parts"][0]["text"] = catalog["parts"][0]["text"].replace("1. draw: 原说明\n", "")
    assert planner.drawing_reminder_items(unavailable, tool_search, ["自拍"], prompts=prompts) is None


@pytest.mark.parametrize("model,expected", [
    ("vlm", {"task_name": "vlm"}),
    ("task:vlm", {"task_name": "vlm"}),
    ("task:planner", {"task_name": "planner"}),
    ("task:replyer", {"task_name": "replyer"}),
    ("task:utils", {"task_name": "utils"}),
    ("task:fast_model", {"task_name": "fast_model"}),
    ("utils", {"task_name": "vlm", "model_name": "utils"}),
    ("fast-vision", {"task_name": "vlm", "model_name": "fast-vision"}),
    ("planner", {"task_name": "vlm", "model_name": "planner"}),
    ("model:vlm", {"task_name": "vlm", "model_name": "vlm"}),
])
def test_recognition_routes_task_default_and_strict_configured_names(model, expected):
    async def run():
        from maibot_sdk.capabilities.llm import LLMCapability
        requests = []
        async def rpc(capability, **kwargs):
            assert capability == "llm.generate"
            requests.append(kwargs)
            return {"success": True, "response": json.dumps({"subject": "other"})}
        llm = LLMCapability(SimpleNamespace(call_capability=rpc))
        recognizer = module("application.references.recognition").ReferenceRecognizer(SimpleNamespace(llm=llm), model)
        assert await recognizer.self_subject("画只猫", ["麦麦"]) == "other"
        route = {key: value for key, value in requests[0].items() if key in {"task_name", "model_name"}}
        assert route == expected and requests[0]["model"] == ""
    asyncio.run(run())


def test_planner_uses_current_session_and_preserves_large_prefix_without_copy():
    planner = module("application.references.planner")
    history = [item("SystemMessageItem", "说明", "system"), user("画只猫", attributes='session_id="other"')]
    assert planner.drawing_reminder_items(history, TOOLS, ["画"], session_id="here") is None
    updated = planner.drawing_reminder_items(history, TOOLS, ["画"], session_id="other")
    assert updated is not history and updated[0] is history[0] and updated[1] is history[1]
    assert planner.drawing_reminder_items(history, TOOLS, [" ", "message"]) is None


def test_live_schema_disables_own_gallery_without_mutating_search_catalog(make_plugin):
    plugin = make_plugin(False)
    defaults = module("interfaces.tools.schemas").DRAW_TOOL_PARAMETERS_SCHEMA
    tools = [{"type": "function", "function": {"name": "draw", "parameters": defaults}}]
    args = dict(items=[user("画一张风景")], tool_definitions=tools, item_schema_version=1, session_id="A")
    for enabled in [False, True, False]:
        refs = plugin.config.general.references
        refs.self_reference_enabled = enabled
        refs.allow_web_material_search = True
        response = asyncio.run(plugin.handle_drawing_keyword_reminder(**args))
        updated = response["modified_kwargs"]["tool_definitions"]
        options = updated[0]["function"]["parameters"]["properties"]["reference_options"]
        fields = options["properties"]
        assert bool("self_reference_ids" in fields) is enabled
        assert bool("self_reference_tags" in fields) is enabled
        assert bool("self_reference=required" in fields["material_sources"]["description"]) is enabled
        if not enabled:
            assert fields["self_reference"]["enum"] == ["off"]
        assert "self_reference_tags" in defaults["properties"]["reference_options"]["properties"]
