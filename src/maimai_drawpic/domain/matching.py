"""预设与自我图库共用的标签匹配。只处理字面证据，不推断人物身份。"""

from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Tuple
import re

from .references import normalize_tag

# 不给汉字加 \b，否则“画一只水彩猫”中的“水彩”不会命中。
_NEGATIVE = re.compile(
    r"(?:不要|(?<![分特])别(?:再)?(?:用|画成|画)|不用|不想要|不想用|不要用|不使用|不加|避免|去掉|去除|排除|改掉|取消|不画|无须|不需要|不带|不是|删掉|"
    r"\b(?:no|not|without|avoid|exclude|remove|instead of)\b)[\s:：、]*(?:画成|使用|采用|添加|加上|有|带|加|用|画|任何|再|the\b|a\b|an\b|use\b|\s)*$"
)
_NEGATIVE_SUFFIX = re.compile(r"^\s*(?:(?:不要|不用|去掉)(?=了|吧|换|改|[,.!?\s。]|$)|なし|[はを]使わない|を除く|(?:은|는|을|를)?\s*(?:제외|빼고))")
_NEGATIVE_LIST = re.compile(
    r"(?:不要|(?<![分特])别(?:再)?(?:用|画成|画)|不用|不使用|避免|去掉|排除|不需要|\b(?:without|avoid|exclude|remove)\b)"
    r"(?:使用|再用|用|加入)?[^,.!?;。，；但而换改用要]{1,24}(?:和|及|或|与|、|\b(?:and|or)\b)\s*$"
)
_SPACES = re.compile(r"\s+")


def _normalize(value: str) -> str:
    return _SPACES.sub(" ", normalize_tag(value))


def _word(character: str) -> bool:
    return character.isascii() and character.isalnum()


@dataclass(frozen=True)
class TagMatch:
    tags: Tuple[str, ...] = ()
    excluded: bool = False

    @property
    def score(self) -> Tuple[int, int]:
        return len(self.tags), sum(map(len, self.tags))


class TagMatcher:
    """同一段请求只查找每个 tag 一次。重叠的长短标签不重复加分。"""

    def __init__(self, text: str) -> None:
        self.text = _normalize(text)
        self._positions: Dict[str, Tuple[int, bool]] = {}

    def _locate(self, tag: str) -> Tuple[int, bool]:
        if tag in self._positions:
            return self._positions[tag]
        # 同一标签被更正时，以最后一次独立提及为准。
        start = self.text.rfind(tag)
        excluded = False
        while start >= 0:
            end = start + len(tag)
            if not ((start and _word(tag[0]) and _word(self.text[start - 1]))
                    or (end < len(self.text) and _word(tag[-1]) and _word(self.text[end]))):
                prefix = self.text[max(0, start - 32):start]
                excluded = bool(_NEGATIVE.search(prefix) or _NEGATIVE_LIST.search(prefix)
                                or _NEGATIVE_SUFFIX.match(self.text[end:end + 12]))
                if excluded:
                    start = -1
                break
            start = self.text.rfind(tag, 0, end - 1)
        self._positions[tag] = start, excluded
        return start, excluded

    def match(self, tags: Iterable[str]) -> TagMatch:
        found: List[str] = []
        intervals: List[Tuple[int, int]] = []
        excluded = False
        for tag in sorted(set(map(_normalize, tags)), key=lambda s: (-len(s), s)):
            if not tag:
                continue
            start, negative = self._locate(tag)
            excluded |= negative
            if start < 0:
                continue
            end = start + len(tag)
            if any(start < right and end > left for left, right in intervals):
                continue
            intervals.append((start, end))
            found.append(tag)
        return TagMatch(tuple(found), excluded)


def select_tagged(
    groups: Iterable[Iterable[str]], text: str, *, explicit: Iterable[str] = (), context: str = "",
) -> Optional[int]:
    """显式选图标签优先于原话，原话优先于创作描述；完全同分保留配置顺序。"""
    requested = set(map(_normalize, explicit)) - {""}
    original = TagMatcher(text)
    additional = TagMatcher(context) if context and context != text else None
    winner = None
    best = (0, 0, 0)
    for index, tags in enumerate(groups):
        normalized = set(map(_normalize, tags)) - {""}
        direct = requested & normalized
        if direct:
            score = (3, len(direct), sum(map(len, direct)))
        else:
            match = original.match(normalized)
            if match.excluded:
                continue
            if match.tags:
                score = (2, *match.score)
            elif additional is not None and (other := additional.match(normalized)).tags and not other.excluded:
                score = (1, *other.score)
            else:
                continue
        if score > best:
            best, winner = score, index
    return winner
