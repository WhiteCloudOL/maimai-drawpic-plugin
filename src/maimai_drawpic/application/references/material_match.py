"""只为缺少的对象取材。识别所用预览与最终提交的原图相互独立。"""

from hashlib import sha256
from typing import Any, Awaitable, Callable, List, Optional, Sequence, Tuple
import asyncio
import re

from ...domain.references import ReferenceImage, normalize_tag
from ...domain.task_errors import TaskRequestError
from ...infrastructure.references.materials import MaterialSource, NoUsableImages
from .intent import validate_public_subject
from .recognition import CandidateRecognitionError, MaterialNeed, ReferenceRecognizer


MAX_VISUAL_CANDIDATES = 12


def search_queries(need: MaterialNeed) -> Tuple[str, ...]:
    """只使用已核对的公开对象，第二轮不重复第一轮的限定词。"""
    validate_public_subject(need.mention)
    validate_public_subject(need.subject)
    validate_public_subject(need.query)
    target = re.sub(r"(?<=[^\W_])\s+(?=[\u3400-\u9fff])", "", need.mention)
    visual = f"{target} 参考图" if len(target) <= 96 else target
    bare = "".join(normalize_tag(need.query).split()) == "".join(normalize_tag(target).split())
    primary = visual if bare else need.query
    alternative = target if normalize_tag(primary) == normalize_tag(visual) else visual
    return tuple(dict.fromkeys((primary, alternative)))


class MaterialMatcher:
    def __init__(self, ctx: Any, recognizer: ReferenceRecognizer, source: MaterialSource, *,
                 check_usage: Callable[[], None], check_sources: Callable[[List[str]], None],
                 progress: Callable[[str], Awaitable[None]]) -> None:
        self.ctx = ctx
        self.recognizer = recognizer
        self.source = source
        self.check_usage = check_usage
        self.check_sources = check_sources
        self.count = 0
        self.progress = progress

    async def find(
        self, need: MaterialNeed, images: List[ReferenceImage], *, required: int = 1, limit: int = 1,
        exclude: Sequence[ReferenceImage] = (), optional: bool = False,
    ) -> Tuple[List[ReferenceImage], int]:
        """先核对已有图片，仅检索缺口。返回已核对的图片及新增加的网图数。"""
        seen = await asyncio.to_thread(lambda: {sha256(image.raw).digest() for image in exclude})
        matches: List[ReferenceImage] = []
        invalid: Optional[CandidateRecognitionError] = None
        unavailable: Optional[NoUsableImages] = None
        checked = web_checked = 0
        task_id = self.recognizer.task_id

        def can_inspect() -> bool:
            if self.count < MAX_VISUAL_CANDIDATES:
                return True
            if optional:
                return False
            raise TaskRequestError("MATERIAL_BUDGET_EXCEEDED", "素材识别已达到本次 12 张次上限，请直接补充参考图")

        async def match(candidates: List[ReferenceImage], *, web: bool) -> bool:
            nonlocal invalid, checked, web_checked
            fresh: List[ReferenceImage] = []
            digests = await asyncio.to_thread(lambda: [sha256(item.raw).digest() for item in candidates])
            for image, digest in zip(candidates, digests, strict=True):
                if digest not in seen:
                    fresh.append(image)
                    seen.add(digest)
            while fresh:
                self.check_usage()
                if not can_inspect():
                    return False
                size = min(3 if web else 1, MAX_VISUAL_CANDIDATES - self.count)
                batch, fresh = fresh[:size], fresh[size:]
                await self.progress("核对网络候选图" if web else "核对已有参考图")
                self.check_sources([image.source for image in batch if image.source in {"web", "chat"}])
                self.count += len(batch)
                try:
                    chosen = await self.recognizer.choose(batch, need)
                except CandidateRecognitionError as exc:
                    invalid = exc
                    self.ctx.logger.warning("候选图判断无效: task_id=%s source=%s count=%s reason=%s",
                                            task_id, batch[0].source, len(batch), exc)
                    continue
                checked += len(batch)
                web_checked += len(batch) if web else 0
                self.ctx.logger.debug("参考图核对完成: task_id=%s source=%s count=%s matched=%s",
                                      task_id, batch[0].source, len(batch), chosen is not None)
                if chosen is not None:
                    matches.append(chosen)
                    if len(matches) >= required:
                        return True
                    # 一次只确认一个编号。明确需要多张时，剩余候选也要单独得到确认。
                    fresh = [item for item in batch if item is not chosen] + fresh
            return False

        personal = need.kind == "user" or normalize_tag(need.subject) in {"用户", "我", "本人", "user"}
        # 机器人图库只承担自身形象。不能把它交给公开对象识别或作为用户照片。
        available = [image for image in images if image.source != "self" and (not personal or image.source == "input")]
        if await match(available, web=False):
            return matches, 0
        if personal:
            raise TaskRequestError("MATERIAL_MISSING", "用户本人形象需要明确提供照片，不能使用同名网图")

        existing = len(matches)
        if required - existing > limit:
            if invalid:
                raise invalid
            if optional:
                return [], 0
            raise TaskRequestError("MATERIAL_LIMIT", "现有图片无法满足要求，请开启素材来源的多图参考或直接补图")

        for index, query in enumerate(search_queries(need), 1):
            self.check_usage()
            self.check_sources(["web"])
            if not can_inspect():
                break
            self.ctx.logger.debug("开始搜索网络素材: task_id=%s round=%s", task_id, index)
            try:
                await self.progress("搜索网络参考图" if index == 1 else "换用第二组搜索词")
                batch = await self.source.web(query, subject=need.mention)
                while batch:
                    if await match(batch, web=True):
                        return matches, len(matches) - existing
                    if not can_inspect():
                        break
                    self.check_sources(["web"])
                    await self.progress("读取候选图片")
                    batch = await self.source.next_batch()
            except NoUsableImages as exc:
                if unavailable is None or exc.code != "MATERIAL_MISSING":
                    unavailable = exc
            except TaskRequestError:
                raise
            except Exception as exc:
                raise TaskRequestError("WEB_MATERIAL_UNAVAILABLE", f"网络素材获取失败（{type(exc).__name__}）") from exc
            finally:
                await self.source.close_query()
        if invalid and (optional or not web_checked):
            raise invalid
        if optional:
            # 只有明确允许不使用网图时，正常的空结果或核对不匹配才能继续。取材故障仍然上报。
            if unavailable and unavailable.code != "MATERIAL_MISSING":
                raise unavailable
            return [], 0
        if unavailable and not web_checked:
            raise unavailable
        if matches:
            raise TaskRequestError("MATERIAL_MISSING", f"需要 {required} 张参考图，仅确认了 {len(matches)} 张，请补充图片")
        raise TaskRequestError("MATERIAL_MISSING", f"已核对 {checked} 张图片，未找到符合「{need.subject}」的参考图，请补图")
