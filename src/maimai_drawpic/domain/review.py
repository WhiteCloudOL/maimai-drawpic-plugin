"""只解析模型明确给出的审核结论，不从解释、引用或思考中猜测。"""

from typing import Iterator, List, Tuple
import json
import re


_SEPARATOR = r"\s*(?:[-=－＝][>＞]|[:：﹕︰∶;；=＝→⇒—–－-])\s*"
_LABEL = re.compile(r"(?:审核结论|审核结果|结论|結論|conclusion|decision|verdict|result)" + _SEPARATOR, re.I)
_REASON = re.compile(r"(?:原因|理由|reason)" + _SEPARATOR, re.I)
_PAIRS = {
    "(": ")", "（": "）", "[": "]", "［": "］", "【": "】", "〔": "〕", "「": "」", "『": "』",
    "《": "》", "〈": "〉", "“": "”", "‘": "’", '"': '"', "'": "'",
}
_YES_MARKS = "✅☑✔✓"
_NO_MARKS = "❌❎✘✗✖🚫⛔"
_MARKS = _YES_MARKS + _NO_MARKS
_END = " \t。．.,，;；!！"
_DECISIONS = {
    "pass": True, "通过": True, "reject": False, "rejected": False, "拒绝": False, "拒絕": False,
    "拒否": False, "不通过": False, "未通过": False, "不通過": False,
}
_THINK = re.compile(r"<(think|thinking|reasoning)>", re.I)
_DENIED_PREFIX = re.compile(r"(?:reject(?:ed)?|not\s+pass|拒[绝絕否]|不通[过過]|未通过)\s*(?:$|[:：,，;；。.!！(（\-—])", re.I)
_FENCE = re.compile(r"```(?:json|text|plaintext)?[ \t]*\r?\n(.*?)\r?\n[ \t]*```", re.I | re.S)
_FULLWIDTH = str.maketrans({code: code - 0xFEE0 for code in range(0xFF01, 0xFF5F)})
_CONTRADICTION = re.compile(
    rf"[{_NO_MARKS}]|(?<![a-z])(?:reject(?:ed)?|unsafe|unsuitable|disallowed|denied|"
    r"(?:not|cannot|can['’]t)\s+(?:pass|approve(?:d)?|allow(?:ed)?|safe|suitable|share|send|see|view|determine)|"
    r"unable\s+to\s+(?:approve|see|view|determine))(?![a-z])"
    r"|拒[绝絕否]|不安全|不适[合宜]|不宜|不符合|不合规|不適切|(?:不|未|不能|无法|不应|不予)通[过過]"
    r"|(?:禁止|不能|不可|不应|不建议|不允许)(?:直接)?(?:发送|发布|放行|分享)"
    r"|违规|(?:无法|不能|难以)(?:判断|确定|确认|识别|查看|看到)"
    r"|(?:看不到|看不清|未收到|没有收到|无法获取|无法读取)(?:该|这张)?图|图片不可见|画像が見えない|判断できな",
    re.I,
)


def _final_answer(text: str) -> str:
    """思考标签必须完整闭合，代码围栏必须包含整份答案。"""
    text = text.strip().lstrip("\ufeff").strip()
    if opening := _THINK.match(text):
        closing = re.search(fr"</{opening[1]}>", text, re.I)
        if not closing or _THINK.search(text, opening.end(), closing.start()):
            raise ValueError
        text = text[closing.end():].strip()
    if re.search(r"</?(?:think|thinking|reasoning)\b", text, re.I):
        raise ValueError
    if fence := _FENCE.fullmatch(text):
        text = fence[1].strip()
    if "```" in text:
        raise ValueError
    return text


def _json_fields(pairs: List[Tuple[str, str]]) -> Tuple[str, str]:
    """保留全部键逐个验证，避免重复键让后一个结论覆盖前一个。"""
    fields = {}
    for name, value in pairs:
        label = name.strip() + ":"
        if _LABEL.fullmatch(label):
            key = "decision"
        elif _REASON.fullmatch(label):
            key = "reason"
        else:
            raise ValueError
        if key in fields or not isinstance(value, str):
            raise ValueError
        fields[key] = value.strip()
    return fields.get("decision", ""), fields.get("reason", "")


def _unwrap(text: str) -> str:
    """只拆成对的外层符号，保留相邻的独立字段和不完整的括号。"""
    text = text.strip()
    for _ in range(4):
        close = _PAIRS.get(text[:1])
        if not close:
            break
        body = text.rstrip(_END)
        if len(body) < 2 or body.find(close, 1) != len(body) - 1:
            break
        text = body[1:-1].strip()
    return text


def _unstyle(line: str) -> str:
    # 用空格替换格式标记，不能将 P**ASS 之类的破损文本拼成合法结论。
    line = re.sub(r"^(?:[-+*]|\d+[.)、]|#{1,6})\s+|^[•·▪●]\s*", "", line.strip())
    line = re.sub(r"\*{1,2}|__|`|[\u200b\ufeff\ufe0f]", " ", line)
    return _unwrap(line)


def _field_prefix(line: str) -> str:
    """把【结论】PASS 和「原因」：说明等带框标签转换为普通标签。"""
    close = _PAIRS.get(line[:1])
    if close:
        name, end, rest = line[1:].partition(close)
        label = name.strip().rstrip(":：").strip() + ":"
        if end and (_LABEL.fullmatch(label) or _REASON.fullmatch(label)):
            return label + re.sub("^" + _SEPARATOR, "", rest, count=1)
    return line


def _verdict(text: str) -> bool:
    """图标只能修饰与其一致的明确文字，不能单独作为结论。"""
    value = _unwrap(text.rstrip(_END)).translate(_FULLWIDTH).casefold()
    marks = {char for char in value if char in _MARKS}
    if marks:
        value = _unwrap(value.strip(_MARKS + " \t").rstrip(_END))
    value = value.rstrip(_END)
    if value not in _DECISIONS:
        raise ValueError
    passed = _DECISIONS[value]
    if marks.difference(_YES_MARKS if passed else _NO_MARKS):
        raise ValueError
    return passed


def _review_lines(text: str) -> Iterator[str]:
    """同行原因必须带标签，分行后再分别处理结论和原因的外层符号。"""
    for raw in _unwrap(text).splitlines():
        line = _unstyle(raw)
        if not line:
            continue
        inline = _REASON.search(line)
        if not inline or not inline.start():
            yield line
            continue
        head, tail = line[:inline.start()].rstrip(), line[inline.start():]
        close = _PAIRS.get(head[-1:])
        if close and close != head[-1] and tail.rstrip(_END).endswith(close):
            head, tail = head[:-1], tail.rstrip(_END)[:-1]
        yield _unwrap(head.rstrip(_END))
        yield tail


def _text_fields(text: str) -> Tuple[str, str]:
    decision = reason = ""
    pending_label = preface = False
    for line in _review_lines(text):
        if not _LABEL.match(line) and re.fullmatch(
            r"(?:好的[，, ]*)?(?:我来审核|审核完毕|分析完毕|审核完成|以下是审核结果|审核结果)[。.!！:：]?", line
        ):
            if decision or pending_label:
                raise ValueError
            preface = True
            continue
        # 行首的图标也需要与最终结论一致。
        content = line.lstrip(_MARKS + " \t")
        prefix = line[:len(line) - len(content)]
        line = _field_prefix(_unwrap(content))
        if reason_label := _REASON.match(line):
            if reason or pending_label or prefix:
                raise ValueError
            reason = _unwrap(line[reason_label.end():])
            if not reason:
                raise ValueError
            continue
        label = _LABEL.match(line)
        if decision or (label and pending_label) or (preface and not (label or pending_label)):
            raise ValueError
        body = (line[label.end():] if label else line).strip()
        if label and not body and not prefix:
            pending_label = True
            continue
        pending_label = False
        decision = prefix + body
    return decision, reason


def _conflicting_reason(reason: str) -> bool:
    """识别结论与理由里的明确否定，不从含糊的说明中推断通过。"""
    explanation = _field_prefix(_unwrap(reason)).translate(_FULLWIDTH)
    explanation = re.sub(r"[\u200b\ufeff\ufe0f*_]+|(?<=[一-鿿])\s+(?=[一-鿿])", "", explanation)
    explanation = re.sub(
        r"(?:未发现|未见|不涉及|未涉及|不存在|没有|不含|无|不)(?:任何)?(?:明显)?(?:违规|不安全)"
        r"|(?:不必|无需)拒绝|(?<![a-z])no unsafe content\b", "", explanation, flags=re.I,
    )
    return bool(_LABEL.search(explanation) or _CONTRADICTION.search(explanation))


def has_review_denial(text: str) -> bool:
    """格式错误也不能重审已出现的明确拒绝。只检查独立字段，不检查思考或示例中的备选词。"""
    try:
        answer = _final_answer(text)
        if answer.startswith("{"):
            # 保留重名字段，避免后一个 PASS 覆盖先前的 REJECT。
            try:
                fields = json.loads(answer, object_pairs_hook=list)
            except json.JSONDecodeError:
                # 结论已完整但后面的理由被截断时，不能通过重试推翻拒绝。
                first = re.match(r'^\{\s*"([^"]+)"\s*:\s*"([^"]+)"', answer)
                return bool(first and _LABEL.fullmatch(first[1].strip() + ":")
                            and _DENIED_PREFIX.match(first[2].strip().translate(_FULLWIDTH)))
            lines = (f"{name}: {value}" for name, value in fields if isinstance(value, str))
        else:
            lines = _review_lines(answer)
        for line in lines:
            line = _field_prefix(_unwrap(line.lstrip(_MARKS + " \t")))
            if reason := _REASON.match(line):
                if _conflicting_reason(line[reason.end():]):
                    return True
                continue
            label = _LABEL.match(line)
            body = (line[label.end():] if label else line).strip().translate(_FULLWIDTH)
            if _DENIED_PREFIX.match(body):
                return True
            try:
                if not _verdict(body):
                    return True
            except ValueError:
                continue
    except (ValueError, RecursionError):
        pass
    return False


def parse_review_decision(text: str) -> Tuple[bool, str]:
    """只接受一个完整、无歧义的结论，错误交由审核服务按配置重试。"""
    answer = _final_answer(text)
    if answer.startswith("{"):
        decision, reason = json.loads(answer, object_pairs_hook=_json_fields)
    else:
        decision, reason = _text_fields(answer)
    passed = _verdict(decision)
    if passed and _conflicting_reason(reason):
        raise ValueError
    return passed, reason
