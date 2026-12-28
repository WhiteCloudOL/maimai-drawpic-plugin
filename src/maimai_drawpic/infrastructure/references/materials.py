"""有界并发检索，逐页收集候选，单张图片不可用不影响其余候选。"""

from contextlib import aclosing
from hashlib import sha256
from io import BytesIO
from itertools import zip_longest
from PIL import Image
from typing import Any, AsyncGenerator, Callable, Coroutine, Dict, List, Optional, Sequence, Set, Tuple, TypedDict, TypeVar
from urllib.parse import urlsplit
import asyncio
import re

from ...domain.errors import ProviderResultError
from ...domain.references import ReferenceImage, normalize_tag
from ...domain.task_errors import TaskRequestError
from ..http import HttpProxySettings, sanitize_provider_text
from ..media.downloads import download_image, fetch_media
from ..media.images import MAX_IMAGE_BYTES, MAX_SOURCE_BYTES, check_image_header, is_static_image
from .deepseek import DeepSeekPageUnavailable, DeepSeekSearch
from .page_links import image_links, public_link, search_images


MAX_CANDIDATES = 6
MAX_PAGES = 3
MAX_PARALLEL = 3
T = TypeVar("T")
ImageLinks = Tuple[str, ...]
PageLinks = Tuple[str, List[ImageLinks]]
MAX_DOWNLOADS = 12
MAX_BYTES = MAX_SOURCE_BYTES


class DownloadOptions(TypedDict):
    base_url: str
    proxy_settings: HttpProxySettings
    timeout_seconds: int
    skip_ip_check: bool


class NoUsableImages(TaskRequestError):
    """搜索已完成，但没有可用于视觉核对的图片。"""


def _decode_candidate(raw: bytes) -> bytes:
    with Image.open(BytesIO(raw)) as image:
        check_image_header(image)
        if min(image.size) < 64:
            raise ValueError("图片尺寸过小")
        image.load()
        if is_static_image(image):
            return raw
        # 动图只使用首帧，避免将其他编码的文件标为 PNG 传入平台。
        output = BytesIO()
        image.convert("RGBA").save(output, "PNG")
        if output.tell() > MAX_IMAGE_BYTES:
            raise ValueError("转码后超过单图限制")
        return output.getvalue()


async def _ready(jobs: Sequence[Coroutine[Any, Any, T]]) -> AsyncGenerator[List[T], None]:
    """先交付已经完成的任务。同一小批内按检索排名排序，提前选中时回收未完成的请求。"""
    tasks = [asyncio.create_task(job) for job in jobs]
    try:
        while tasks:
            _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if pending:
                await asyncio.wait(pending, timeout=0.25)
            ready = [task.result() for task in tasks if task.done()]
            tasks = [task for task in tasks if not task.done()]
            yield ready
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def _web_failed(payload: Dict[str, Any]) -> bool:
    """部分搜索网关在错误回执里仍附上旧结果，不能把这些链接当作本次检索所得。"""
    status = str(payload.get("status", "")).strip().casefold()
    return (
        payload.get("success") is False or bool(payload.get("error"))
        or status in {"failed", "failure", "expired", "blocked", "error", "denied", "cancelled", "canceled"}
        or len(status) == 3 and status.isdecimal() and status[0] in "45"
    )


def _rank_pages(results: List[Any], subject: str) -> List[PageLinks]:
    """优先直接命中，保留来自同一页面的不同图片，避免三个抓取名额被同一站点占满。"""
    key = "".join(normalize_tag(subject).split())
    ranked: List[Tuple[int, str, List[ImageLinks]]] = []
    for item in results[:MAX_CANDIDATES]:
        if not isinstance(item, dict) or _web_failed(item):
            continue
        page = public_link(item.get("url"))
        image = item.get("image")
        if not page:
            page = public_link(item.get("image_url"))
        if not page and isinstance(image, dict):
            page = public_link(image.get("url")) or public_link(image.get("originurl")) or public_link(image.get("thumbnail_url"))
        if not page:
            continue
        caption = str(item.get("title") or "")
        if isinstance(image, dict):
            caption += str(image.get("image_alt") or "")
        priority = int(bool(key) and key not in "".join(normalize_tag(caption).split()))
        ranked.append((priority, page, search_images(item, page, subject)))
    pages: Dict[str, List[ImageLinks]] = {}
    for _, page, links in sorted(ranked, key=lambda row: row[0]):
        pages.setdefault(page, []).extend(links)
    hosts = set()
    first: List[PageLinks] = []
    others: List[PageLinks] = []
    for page, links in pages.items():
        host = urlsplit(page).hostname
        (others if host in hosts else first).append((page, links))
        hosts.add(host)
    return first + others


class _Query:
    """单次查询共享抓取、候选数与总字节预算。同一主体的不同查询共享链接和图片去重记录。"""

    def __init__(self, owner: "MaterialSource", subject: str) -> None:
        self.owner = owner
        self.subject = subject
        self.attempted = self.retained = self.total_bytes = self.failures = 0

    def record(self, stage: str, url: str, exc: Exception) -> None:
        # 地址和网页抓取异常可能包含签名路径，只保留站点、阶段与状态。
        self.failures += 1
        status = re.search(r"\bHTTP(?:/[\d.]+)?\s+(\d{3})\b", str(exc), re.I)
        self.owner.ctx.logger.debug("跳过不可用的素材%s: host=%s reason=%s", stage, urlsplit(url).hostname,
                                    f"HTTP {status[1]}" if status else type(exc).__name__)

    async def collect(self, page: str, links: List[ImageLinks]) -> PageLinks:
        if links:
            return page, links
        self.owner.check_access()
        try:
            async with asyncio.timeout(10):
                result = await self.owner.backend.fetch(page)
        except DeepSeekPageUnavailable as exc:
            self.record("网页", page, exc)
            return page, []
        except TaskRequestError:
            raise
        except Exception as exc:
            self.record("网页", page, exc)
            return page, []
        if not isinstance(result, dict) or _web_failed(result):
            self.record("网页", page, ValueError("网页抓取失败"))
            return page, []
        fetched = public_link(result.get("url", ""), page) or page
        links = await asyncio.to_thread(search_images, result, fetched, self.subject)
        if links:
            return fetched, links
        # 宿主的正文抽取服务可能只返回文字。按相同公网规则读取原网页中的图片标记。
        self.owner.check_access()
        try:
            landing, document = await fetch_media(page, image_content=False, **self.owner.options)
        except ProviderResultError as exc:
            self.record("网页", page, exc)
            return page, []
        # 重定向后的页面目录可能不同，正文中的相对路径和 Referer 都要跟随后者。
        urls = await asyncio.to_thread(
            lambda: image_links(document.decode("utf-8", errors="replace"), landing, self.subject)
        )
        return landing, [(url,) for url in urls]

    async def load(self, page: str, variants: ImageLinks) -> Optional[ReferenceImage]:
        for url in variants:
            if self.attempted >= MAX_DOWNLOADS or (self.subject, url) in self.owner.visited:
                continue
            self.owner.check_access()
            self.owner.visited.add((self.subject, url))
            self.attempted += 1
            try:
                raw = await download_image(url, page_origin=page, **self.owner.options)
                decoded = await asyncio.to_thread(_decode_candidate, raw)
            except (ProviderResultError, ValueError, OSError, SyntaxError, Image.DecompressionBombError) as exc:
                self.record("图片", url, exc)
                continue
            key = self.subject, (await asyncio.to_thread(sha256, decoded)).digest()
            if key in self.owner.contents:
                return None
            self.owner.contents.add(key)
            return ReferenceImage(decoded, "web", url=url if raw is decoded else "")
        return None

    @property
    def exhausted(self) -> bool:
        return self.attempted >= MAX_DOWNLOADS or self.retained >= MAX_CANDIDATES

    async def download(self, groups: List[PageLinks]) -> AsyncGenerator[List[ReferenceImage], None]:
        # 不让同一页的无关图连续占用整批下载名额。
        links: Dict[ImageLinks, str] = {}
        for row in zip_longest(*(items for _, items in groups)):
            for (page, _), variants in zip(groups, row, strict=True):
                # 不同原图可能共用缩略图或已过期的临时链接。只去掉已尝试的地址。
                remaining = tuple(url for url in variants or () if (self.subject, url) not in self.owner.visited)
                if remaining:
                    links.setdefault(remaining, page)
        items = [(page, variants) for variants, page in links.items()]
        while items and not self.exhausted:
            size = min(MAX_PARALLEL, MAX_CANDIDATES - self.retained)
            batch, items = items[:size], items[size:]
            async with aclosing(_ready([self.load(*pair) for pair in batch])) as ready:
                async for results in ready:
                    images = []
                    for image in results:
                        if image is None or self.total_bytes + len(image.raw) > MAX_BYTES:
                            continue
                        self.total_bytes += len(image.raw)
                        images.append(image)
                    self.retained += len(images)
                    self.owner.ctx.logger.debug(
                        "网络素材候选统计: provider=%s pages=%s links=%s downloads=%s images=%s failures=%s",
                        self.owner.provider, len(groups), len(links), self.attempted, self.retained, self.failures,
                    )
                    if images:
                        yield images

    async def batches(self, query: str) -> AsyncGenerator[List[ReferenceImage], None]:
        self.owner.check_access()
        try:
            result = await self.owner.backend.search(query, max_results=MAX_CANDIDATES)
        except TaskRequestError:
            raise
        except Exception as exc:
            detail = sanitize_provider_text(str(exc), self.owner.api_key, max_chars=160)
            raise TaskRequestError("WEB_MATERIAL_UNAVAILABLE", f"网络素材搜索失败：{detail or type(exc).__name__}") from None
        self.owner.check_access()
        if not isinstance(result, dict) or _web_failed(result) or not isinstance(result.get("results"), list):
            raise TaskRequestError("WEB_MATERIAL_UNAVAILABLE", "网络搜索未返回有效结果")
        pages = await asyncio.to_thread(_rank_pages, result["results"], self.subject)
        if result["results"] and not pages:
            raise NoUsableImages("WEB_MATERIAL_UNAVAILABLE", "搜索结果缺少有效的公网链接")
        # 优先为缺少现成图片的结果抓取原网页，所有网页共享抓取预算。
        missing = [item for item in pages if not item[1]][:MAX_PAGES]
        jobs = [self.collect(*item) for item in pages if item[1] or item in missing]
        remaining = len(jobs)
        deferred: List[PageLinks] = []
        async with aclosing(_ready(jobs)) as ready:
            async for groups in ready:
                remaining -= len(groups)
                if remaining:
                    # 快站先出样图，保留名额给稍后完成的站点，再交错处理未检查的链接。
                    depth = 2 if len(groups) == 1 else 1
                    deferred.extend((page, links[depth:]) for page, links in groups if len(links) > depth)
                    deferred.extend((page, links[:depth]) for page, links in groups[MAX_PARALLEL:])
                    groups = [(page, links[:depth]) for page, links in groups[:MAX_PARALLEL]]
                else:
                    groups.extend(deferred)
                async with aclosing(self.download(groups)) as batches:
                    async for images in batches:
                        yield images
                if self.exhausted:
                    break
        if not self.retained and self.failures and not self.exhausted and len(missing) < MAX_PAGES:
            # 搜索服务给的直链全部不可用时，尝试从来源网页找出新链接。图片本身不当作网页。
            sources = [page for page, links in pages if links and all(page not in group for group in links)]
            jobs = [self.collect(page, []) for page in sources[:MAX_PAGES - len(missing)]]
            async with aclosing(_ready(jobs)) as ready:
                async for groups in ready:
                    async with aclosing(self.download(groups)) as batches:
                        async for images in batches:
                            yield images
                    if self.exhausted:
                        break
        if not self.retained:
            if not self.failures:
                raise NoUsableImages("MATERIAL_MISSING", "搜索结果没有新的可用图片")
            reason = f"候选图下载或解码均失败（{self.attempted} 个地址）" if self.attempted else "无法从搜索结果读取图片"
            raise NoUsableImages("WEB_MATERIAL_UNAVAILABLE", reason)


class MaterialSource:
    def __init__(self, ctx: Any, config: Any, *, check_access: Optional[Callable[[], None]] = None) -> None:
        self.ctx = ctx
        self._check_access = check_access
        self.visited: Set[Tuple[str, str]] = set()
        self.contents: Set[Tuple[str, bytes]] = set()
        self._pending: Optional[AsyncGenerator[List[ReferenceImage], None]] = None
        settings = config.proxy
        self.proxy = HttpProxySettings(enabled=settings.enabled, use_system_proxy=settings.use_system_proxy,
                                       scheme=settings.scheme, host=settings.host, port=settings.port,
                                       username=settings.username, password=settings.password)
        # 搜索命中的网页不属于管理员配置的绘图平台，不继承平台的内网访问例外。
        self.options: DownloadOptions = {
            "base_url": "https://reference.invalid", "proxy_settings": self.proxy,
            "timeout_seconds": 10, "skip_ip_check": False,
        }
        refs = config.general.references
        self.provider = refs.web_search_provider
        self.api_key = refs.deepseek_api_key if self.provider == "deepseek" else ""

    def check_access(self) -> None:
        if self._check_access:
            self._check_access()

    @property
    def backend(self) -> Any:
        return DeepSeekSearch(self.api_key, self.proxy) if self.provider == "deepseek" else self.ctx.web

    async def web(self, query: str, *, subject: str = "") -> List[ReferenceImage]:
        """开始本次查询。命中首批时不再下载后面的图片。"""
        await self.close_query()
        self._pending = _Query(self, subject).batches(query)
        return await self.next_batch()

    async def next_batch(self) -> List[ReferenceImage]:
        return await anext(self._pending, []) if self._pending is not None else []

    async def close_query(self) -> None:
        if self._pending is not None:
            await self._pending.aclose()
            self._pending = None
