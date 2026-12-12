"""解析搜索正文里的 HTML、Markdown 和直链，只保留可下载的图片候选。"""

from html import unescape
from html.parser import HTMLParser
from typing import Dict, List, Optional, Tuple
from urllib.parse import unquote, urljoin, urlsplit
import re

IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".avif")
_MARKDOWN = re.compile(r'!\[([^\]\n]{0,500})\]\(\s*<?([^\s<>)]{1,4096})>?(?:\s+["\'][^)\n]*["\'])?\s*\)')
_INLINE = re.compile(r"""https?://[^\s<>"'()\\]{1,4096}?\.(?:png|jpe?g|webp|gif|avif)(?:\?[^\s<>"'()\\]*)?(?=[\s<>"'()\\,;]|$)""", re.I)
_DECORATION = re.compile(r"(?:^|[/_.-])(?:favicon|avatar|sprite|spacer|pixel|beacon|tracking|placeholder|loading|badge|qrcode|icon)(?:[/_.-]|$)", re.I)


def public_link(value: str, base: str = "") -> str:
    value = value.strip()
    if not value or len(value) > 4096 or value.startswith("#") or "\\" in value or any(ord(c) < 32 for c in value):
        return ""
    try:
        parts = urlsplit(urljoin(base, value))
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
            return ""
        _ = parts.port
        return parts._replace(fragment="").geturl()
    except ValueError:
        return ""


class ImageLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.items: List[Tuple[str, str, int]] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        values = {k: v.strip() for k, v in attrs if v}
        if tag == "meta":
            key = (values.get("property") or values.get("name", "")).lower()
            if key in {"og:image", "og:image:secure_url", "og:image:url", "twitter:image", "twitter:image:src"}:
                self.items.append((values.get("content", ""), "", 1))
        elif tag in {"img", "source"}:
            if any(re.fullmatch(r"\d{1,2}(?:px)?", values.get(k, "")) and
                   int(values[k].removesuffix("px")) < 48 for k in ("width", "height")):
                return
            caption = values.get("alt", "") or values.get("title", "")
            for attr in ("data-original", "data-src", "data-lazy-src", "data-actualsrc"):
                if attr in values:
                    self.items.append((values[attr], caption, 0))
            variants = []
            for entry in (values.get("data-srcset") or values.get("srcset", "")).split(","):
                parts = entry.split()
                if len(parts) == 2 and re.fullmatch(r"\d{1,5}(?:\.\d+)?[wx]", parts[1]):
                    variants.append((float(parts[1][:-1]), parts[0]))
            if variants:
                self.items.append((max(variants)[1], caption, 0))
            if tag == "img" and "src" in values:
                self.items.append((values["src"], caption, 1 if variants else 0))


def image_links(content: str, page_url: str, subject: str = "") -> List[str]:
    content = content[:512 * 1024].replace("\\/", "/").replace("\\u0026", "&")
    parser = ImageLinks()
    try:
        parser.feed(content)
        parser.close()
    except (ValueError, AssertionError):
        # 不完整的 HTML 仍可包含有效的 Markdown 图片。
        pass
    items = parser.items
    items.extend((unescape(m[2]), m[1], 0) for m in _MARKDOWN.finditer(content))
    # 仅对标记以外的文本补取裸链，避免再次加入已排除的头像、像素图和缩略图。
    text = re.sub(r"<(?:img|source|meta)\b[^>]{0,8192}>", " ", content, flags=re.I)
    items.extend((unescape(m[0]), "", 2) for m in _INLINE.finditer(text))
    scores: Dict[str, int] = {}
    key = "".join(subject.casefold().split())
    for link, caption, priority in items[:2048]:
        url = public_link(link, page_url)
        if not url:
            continue
        parts = urlsplit(url)
        path = unquote(parts.path).lower()
        if path.endswith((".svg", ".ico")) or _DECORATION.search(path):
            continue
        if parts.hostname in {"github.githubassets.com", "opengraph.githubassets.com", "img.shields.io"}:
            continue
        if key and key in "".join((caption + path).casefold().split()):
            priority -= 3
        scores[url] = min(scores.get(url, priority), priority)
    return sorted(scores, key=scores.get)[:12]
