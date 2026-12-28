"""只在宿主已开始的规划请求中追加绘图提醒。"""

from html import unescape
from typing import Any, Dict, List, Optional
import json
import re

from ...domain.configuration.tool_prompts import DRAWING_TOOL_NAMES, PROMPT_DEFAULTS, effective_prompt

REMINDER_ID = "maimai-drawpic:drawing-reminder"
_MESSAGE = re.compile(r"\A<message\b(?P<attributes>[^>]*)>\s*\n(?P<body>.*)", re.DOTALL)
_CATALOG = re.compile(r"<system-reminder>\s*以下工具当前未直接暴露给你[^\n]*\n(.*?)</system-reminder>", re.DOTALL)
_NOTICES = {
    "zh-CN": ("[绘图提醒]", "[绘图工具说明]", "尚未加载的绘图工具先通过 tool_search 查询。",
              "当前素材来源 material_sources 仅可使用：{sources}。不需要取材时填 []。",
              "自我参考已关闭，self_reference=off。"),
    "en-US": ("[Drawing reminder]", "[Drawing tool guidance]", "Discover unloaded drawing tools via tool_search first.",
              "For material_sources use only {sources}. Use [] when no materials are needed.",
              "Self references are disabled; set self_reference=off."),
    "ja-JP": ("[描画の確認]", "[描画ツールの説明]", "未読み込みの描画ツールは先に tool_search で検索してください。",
              "material_sources は {sources} のみ使用できます。素材が不要な場合は [] を指定してください。",
              "自身の参照は無効です。self_reference=off を指定してください。"),
}


def _deferred_tools(items: List[Dict[str, Any]]) -> tuple[set[str], set[str]]:
    """读取宿主本轮的延迟工具目录及成对的工具搜索结果，避免改写历史。"""
    catalog: set[str] = set()
    discovered: set[str] = set()
    search_calls = set()
    catalog_present = False
    for item in items:
        kind = item["item_type"]
        if kind == "SystemMessageItem":
            for part in item["parts"]:
                if part["type"] == "text":
                    for block in _CATALOG.findall(part["text"]):
                        catalog_present = True
                        catalog.update(re.findall(r"^\d+\. ([a-z_]+)(?::|$)", block, re.M))
        elif kind == "FunctionCallItem" and item["tool_call"]["func_name"] == "tool_search":
            search_calls.add(item["tool_call"]["call_id"])
        elif kind == "FunctionCallOutputItem" and item.get("tool_name") == "tool_search" and item.get("success"):
            if item.get("call_id") not in search_calls:
                continue
            try:
                output = json.loads(item["output"])
            except (ValueError, TypeError, RecursionError):
                continue
            if isinstance(output, dict) and isinstance(output.get("matched_tool_names"), list):
                discovered.update(name for name in output["matched_tool_names"] if isinstance(name, str))
    if catalog_present:
        discovered.intersection_update(catalog)
    return catalog.intersection(DRAWING_TOOL_NAMES), discovered.intersection(DRAWING_TOOL_NAMES)


def drawing_reminder_items(
    items: List[Dict[str, Any]], tool_definitions: List[Dict[str, Any]], keywords: List[str], *, locale: str = "zh-CN",
    self_reference_enabled: bool = False, prompts: Optional[Dict[str, str]] = None,
    enabled_sources: Optional[List[str]] = None, session_id: str = "",
) -> Optional[List[Dict[str, Any]]]:
    """检查最新真实发言；保持历史前缀不变，在即时提示尾部插入稳定内容。"""
    if not items or any(item["meta"]["item_id"] == REMINDER_ID for item in items):
        return None
    visible = {tool.get("function", {}).get("name") for tool in tool_definitions}
    catalog, discovered = _deferred_tools(items) if "tool_search" in visible else (set(), set())

    latest = None
    body = ""
    for item in reversed(items):
        if item["item_type"] != "UserMessageItem":
            if item["item_type"] != "SystemMessageItem":
                break
            continue
        text = "".join(part["text"] for part in item["parts"] if part["type"] == "text")
        message = _MESSAGE.match(text)
        if message is None:
            continue
        attributes = message["attributes"]
        source = re.search(r'\bsession_id="([^"]*)"', attributes)
        if 'is_self_message="true"' in attributes or (session_id and source and unescape(source[1]) != session_id):
            break
        latest = item
        body = message["body"].rstrip().removesuffix("</message>").casefold()
        break
    trigger = (latest is not None and bool({"draw", "edit_image", "styled_draw"} & (visible | catalog | discovered))
               and any(keyword.strip() and keyword.strip().casefold() in body for keyword in keywords))
    parts: List[str] = []
    reminder_title, tool_title, discovery_note, material_note, self_disabled_note = _NOTICES[locale]
    if trigger:
        parts.append(effective_prompt("planner_reminder", prompts, locale=locale))
        if self_reference_enabled:
            parts.append(effective_prompt("self_reminder", prompts, locale=locale))
        if catalog - discovered - visible:
            parts.append(discovery_note)
    # 延迟工具的定义来自 tool_search 结果，不会出现在顶层 tool_definitions。
    # 在当前请求末尾补充用户修改后的说明，保留已缓存的搜索结果及聊天历史。
    deferred = (discovered | catalog) - visible
    if prompts is not None:
        customized = [name for name in DRAWING_TOOL_NAMES
                      if name in deferred and prompts[name] != PROMPT_DEFAULTS[locale][name]]
        if not trigger and set(customized) & (catalog - discovered):
            parts.append(discovery_note)
        parts.extend(f"{name}\n{effective_prompt(name, prompts, locale=locale)}" for name in customized)
    if (discovered - visible) & {"draw", "edit_image", "styled_draw"} and enabled_sources is not None:
        parts.append(material_note.format(sources=json.dumps(enabled_sources, ensure_ascii=False)))
        if not self_reference_enabled:
            parts.append(self_disabled_note)
    if not parts:
        return None
    reminder_text = (reminder_title if trigger else tool_title) + "\n" + "\n".join(parts)
    reminder = {
        "item_type": "UserMessageItem",
        "meta": {**(latest or items[-1])["meta"], "item_id": REMINDER_ID, "logical_turn_id": None},
        "parts": [{"type": "text", "text": reminder_text}],
    }
    result = items.copy()
    # 保留宿主最终决策提示在末尾，新增内容不进入持久聊天历史。
    position = len(items)
    if items[-1]["item_type"] == "UserMessageItem" and items[-1] is not latest:
        tail = "".join(part["text"] for part in items[-1]["parts"] if part["type"] == "text")
        if not _MESSAGE.match(tail):
            position -= 1
    result.insert(position, reminder)
    return result
