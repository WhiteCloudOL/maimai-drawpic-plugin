"""有界并发检索，逐页收集候选，单张图片不可用不影响其余候选。"""

from io import BytesIO
from itertools import islice, zip_longest
from PIL import Image
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import unquote, urlsplit
import asyncio

from ...domain.errors import ProviderResultError
from ...domain.references import ReferenceImage
from ...domain.task_errors import TaskRequestError
from ..http import HttpProxySettings, sanitize_provider_text
from ..media.downloads import _download_image, download_image
from ..media.images import MAX_IMAGE_BYTES, check_image_dimensions
from .deepseek import DeepSeekPageUnavailable, DeepSeekSearch
from .page_links import IMAGE_SUFFIXES, image_links, public_link


MAX_CANDIDATES = 6
MAX_DOWNLOADS = 12
MAX_BYTES = 40 * 1024 * 1024


class NoUsableImages(TaskRequestError):
    """搜索已完成，但没有可用于视觉核对的图片。"""


def _decode_candidate(raw: bytes) -> bytes:
    with Image.open(BytesIO(raw)) as image:
        check_image_dimensions(image)
        if min(image.size) < 64:
            raise ValueError("图片尺寸过小")
        image.load()
        if image.format in {"PNG", "JPEG", "WEBP"} and not getattr(image, "is_animated", False):
            return raw
        # 动图只使用首帧，避免将其他编码的文件标为 PNG 传入平台。
        output = BytesIO()
        image.convert("RGBA").save(output, "PNG")
        if output.tell() > MAX_IMAGE_BYTES:
            raise ValueError("转码后超过单图限制")
        return output.getvalue()


class MaterialSource:
    def __init__(self, ctx: Any, config: Any, *, check_access: Optional[Callable[[], None]] = None) -> None:
        self.ctx, self.config = ctx, config
        self._check_access = check_access
        self._visited: Set[Tuple[str, str]] = set()
        self._pending: Optional[AsyncGenerator[List[ReferenceImage], None]] = None

    async def web(self, query: str, *, subject: str = "") -> List[ReferenceImage]:
        """开始本次查询。命中首批时不再下载后面的图片。"""
        self._pending = self._batches(query, subject)
        return await self.next_batch()

    async def next_batch(self) -> List[ReferenceImage]:
        return await anext(self._pending, []) if self._pending is not None else []

    async def close_query(self) -> None:
        if self._pending is not None:
            await self._pending.aclose()
            self._pending = None

    async def _batches(self, query: str, subject: str) -> AsyncGenerator[List[ReferenceImage], None]:
        settings = self.config.proxy
        proxy = HttpProxySettings(enabled=settings.enabled, use_system_proxy=settings.use_system_proxy,
                                  scheme=settings.scheme, host=settings.host, port=settings.port,
                                  username=settings.username, password=settings.password)
        # 搜索命中的网页不属于管理员配置的绘图平台，不继承平台的内网访问例外。
        options = {"base_url": "https://reference.invalid", "proxy_settings": proxy, "timeout_seconds": 10,
                   "skip_ip_check": False}
        refs = self.config.general.references
        backend = DeepSeekSearch(refs.deepseek_api_key, proxy) if refs.web_search_provider == "deepseek" else self.ctx.web
        if self._check_access:
            self._check_access()
        try:
            result = await backend.search(query, max_results=3)
        except TaskRequestError:
            raise
        except Exception as exc:
            detail = sanitize_provider_text(str(exc), refs.deepseek_api_key, max_chars=160)
            raise TaskRequestError("WEB_MATERIAL_UNAVAILABLE", f"网络素材搜索失败：{detail or type(exc).__name__}") from None
        if not isinstance(result, dict) or not isinstance(result.get("results"), list):
            raise TaskRequestError("WEB_MATERIAL_UNAVAILABLE", "网络搜索未返回有效网页结果")
        pages: Dict[str, Dict[str, Any]] = {}
        for item in result["results"][:3]:
            if not isinstance(item, dict) or not isinstance(item.get("url"), str):
                continue
            url = public_link(item["url"])
            if url:
                pages.setdefault(url, item)
        if result["results"] and not pages:
            raise TaskRequestError("WEB_MATERIAL_UNAVAILABLE", "搜索结果缺少有效网页链接")
        ordered = sorted(pages, key=lambda url: subject.casefold() not in str(pages[url].get("title", "")).casefold())
        failures: List[str] = []

        def record(stage: str, url: str, exc: Exception) -> None:
            reason = sanitize_provider_text(str(exc), refs.deepseek_api_key, max_chars=160) or type(exc).__name__
            failures.append(reason)
            self.ctx.logger.debug("跳过不可用的素材%s: host=%s reason=%s", stage, urlsplit(url).hostname, reason)

        async def collect(page_url: str) -> List[str]:
            path = unquote(urlsplit(page_url).path).lower()
            if path.endswith(IMAGE_SUFFIXES) and not any(part in path for part in ("/file:", "/文件:", "/blob/")):
                return [page_url]
            item = pages[page_url]
            content = "\n".join(item[k] for k in ("content", "snippet", "summary") if isinstance(item.get(k), str))
            links = await asyncio.to_thread(image_links, content, page_url, subject)
            if links:
                return links
            if self._check_access:
                self._check_access()
            try:
                async with asyncio.timeout(12):
                    page = await backend.fetch(page_url)
            except DeepSeekPageUnavailable as exc:
                record("网页", page_url, exc)
                return []
            except TaskRequestError:
                raise
            except Exception as exc:
                record("网页", page_url, exc)
                return []
            body = page.get("content") if isinstance(page, dict) else None
            if isinstance(body, str):
                links = await asyncio.to_thread(image_links, body, page_url, subject)
            if not links:
                if self._check_access:
                    self._check_access()
                try:
                    document = await _download_image(page_url, image_content=False, **options)
                except ProviderResultError as exc:
                    record("网页", page_url, exc)
                    return []
                links = await asyncio.to_thread(image_links, document.decode("utf-8", errors="replace"), page_url, subject)
            return links

        groups = await asyncio.gather(*(collect(url) for url in ordered), return_exceptions=True)
        candidates: List[List[Tuple[str, str]]] = []
        for page, group in zip(ordered, groups, strict=True):
            if isinstance(group, BaseException):
                raise group
            candidates.append([(url, page) for url in group])

        async def load_candidate(url: str, page: str) -> ReferenceImage | None:
            try:
                raw = await download_image(url, page_origin=page, **options)
                decoded = await asyncio.to_thread(_decode_candidate, raw)
            except (ProviderResultError, ValueError, OSError, SyntaxError, Image.DecompressionBombError) as exc:
                record("图片", url, exc)
                return None
            return ReferenceImage(decoded, "web", url=url if raw is decoded else "")

        # 交错读取各网页的候选，失败链接只消耗下载额度。
        links: Dict[str, str] = {}
        for row in zip_longest(*candidates):
            for pair in row:
                if pair and (subject, pair[0]) not in self._visited:
                    links.setdefault(*pair)
        remaining = islice(links.items(), MAX_DOWNLOADS)
        retained = 0
        total_bytes = 0
        attempted = 0
        while retained < MAX_CANDIDATES:
            batch = list(islice(remaining, min(3, MAX_CANDIDATES - retained)))
            if not batch:
                break
            images: List[ReferenceImage] = []
            if self._check_access:
                self._check_access()
            attempted += len(batch)
            self._visited.update((subject, url) for url, _ in batch)
            for image in await asyncio.gather(*(load_candidate(*pair) for pair in batch)):
                if image is None or total_bytes + len(image.raw) > MAX_BYTES:
                    continue
                total_bytes += len(image.raw)
                images.append(image)
            retained += len(images)
            self.ctx.logger.debug("网络素材候选统计: provider=%s pages=%s links=%s downloads=%s images=%s failures=%s",
                                  refs.web_search_provider, len(pages), len(links), attempted, retained, len(failures))
            if images:
                yield images
        if not retained:
            if attempted:
                reason = f"候选图下载或解码均失败（{attempted} 张）"
            elif failures:
                reason = "无法从搜索结果读取图片"
            else:
                reason = "搜索结果没有新的可用图片"
            raise NoUsableImages("WEB_MATERIAL_UNAVAILABLE", reason)
