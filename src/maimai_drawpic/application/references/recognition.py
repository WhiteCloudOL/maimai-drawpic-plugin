"""有界、无状态的主体与候选识别。"""

from io import BytesIO
from PIL import Image, ImageDraw, ImageOps
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple
import asyncio
import base64
import json
import re

from ...domain.configuration.references import DEFAULT_MATERIAL_VISION_ATTEMPTS, DEFAULT_MATERIAL_VISION_TIMEOUT_SECONDS
from ...domain.references import ReferenceImage, normalize_tag
from ...domain.task_errors import TaskRequestError
from ...infrastructure.http import sanitize_provider_text
from ...infrastructure.media.images import check_image_dimensions
from ..llm import generate_with_deadline, llm_output_issue, resolve_llm_route
from .prompts import PROMPTS


class CandidateRecognitionError(TaskRequestError):
    """单张图片无法解码或模型未给出明确判断，不能当成匹配成功。"""


def _comparison_preview(images: List[ReferenceImage]) -> ReferenceImage:
    """一行最多三个带编号的预览，单图视觉模型也能比较。原图只在选择后传给绘图平台。"""
    width = 1024 // len(images)
    sheet = Image.new("RGB", (width * len(images), 512), "#eeeeee")
    for index, candidate in enumerate(images):
        with Image.open(BytesIO(candidate.raw)) as image:
            check_image_dimensions(image)
            # 相机照片可能需要旋转 90 度。先按长边降采样，再按显示方向限制在自己的编号列内。
            image.thumbnail((462, 462), Image.Resampling.LANCZOS)
            preview = ImageOps.exif_transpose(image).convert("RGBA")
            preview.thumbnail((width - 8, 462), Image.Resampling.LANCZOS)
            left = index * width
            sheet.paste(preview, (left + (width - preview.width) // 2, (464 - preview.height) // 2), preview)
            label = Image.new("RGB", (18, 14), "black")
            ImageDraw.Draw(label).text((6, 1), str(index + 1), fill="white")
            sheet.paste(label.resize((54, 42), Image.Resampling.NEAREST), (left + (width - 54) // 2, 466))
    output = BytesIO()
    sheet.save(output, format="JPEG", quality=92)
    return ReferenceImage(output.getvalue(), "comparison")


def _visual_input(raw: bytes) -> Dict[str, str]:
    with Image.open(BytesIO(raw)) as image:
        check_image_dimensions(image)
        image.load()
        fmt = image.format
        # 视觉模型只需画面，移除可能携带位置、作者或工作流的附加信息。
        metadata = image.info.keys() - {"jfif", "jfif_version", "jfif_unit", "jfif_density", "dpi", "transparency"}
        if fmt not in {"PNG", "JPEG"} or max(image.size) > 1024 or len(raw) > 1536 * 1024 or metadata:
            preview = ImageOps.exif_transpose(image)
            preview.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
            output = BytesIO()
            if "A" in preview.getbands() or "transparency" in preview.info:
                clean = preview.convert("RGBA")
                clean.info.clear()
                clean.save(output, "PNG")
                fmt = "PNG"
            else:
                clean = preview.convert("RGB")
                clean.info.clear()
                clean.save(output, "JPEG", quality=90)
                fmt = "JPEG"
            raw = output.getvalue()
    return {"type": "image", "image_format": fmt.lower(), "image_base64": base64.b64encode(raw).decode("ascii")}


def _contains_entity(text: str, entity: str) -> bool:
    """允许间距差异，英文名称、数字型号不能只是另一个词的片段。"""
    compact = "".join(normalize_tag(entity).split())
    if not compact:
        return False
    start = r"(?<![a-z0-9])" if compact[0].isascii() and compact[0].isalnum() else ""
    end = r"(?![a-z0-9])" if compact[-1].isascii() and compact[-1].isalnum() else ""
    return bool(re.search(start + r"\s*".join(map(re.escape, compact)) + end, normalize_tag(text)))


def _unique_fields(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("重复字段")
    return result


class MaterialNeed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    subject: str = Field(min_length=1, max_length=200)
    role: Literal["identity", "clothing", "object"]
    query: str = Field(min_length=1, max_length=100)
    mention: str = Field(min_length=1, max_length=100)
    web_search: bool
    kind: Literal["character", "user", "bot", "object"] = "character"


class MaterialNeeds(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    chat_followup: bool
    needs: List[MaterialNeed] = Field(max_length=3)


class ReferenceRecognizer:
    def __init__(self, ctx: Any, model: str = "vlm", *, vision_timeout_seconds: int = DEFAULT_MATERIAL_VISION_TIMEOUT_SECONDS,
                 vision_attempts: int = DEFAULT_MATERIAL_VISION_ATTEMPTS, task_id: str = "",
                 check_access: Optional[Callable[[], None]] = None) -> None:
        self.ctx = ctx
        self.model = model
        self.vision_timeout_seconds = vision_timeout_seconds
        self.vision_attempts = vision_attempts
        self.task_id = task_id
        self.check_access = check_access

    async def _json(self, prompt: str, image: Optional[ReferenceImage] = None) -> Dict[str, Any]:
        messages: Any = prompt
        if image is not None:
            try:
                part = await asyncio.to_thread(_visual_input, image.raw)
            except (ValueError, OSError, SyntaxError, Image.DecompressionBombError) as exc:
                raise CandidateRecognitionError("REFERENCE_RECOGNITION_FAILED", "参考图片无法解码") from exc
            messages = [{"role": "user", "content": [{"type": "text", "text": prompt}, part]}]
        route = resolve_llm_route(self.model, default_task="vlm")
        timeout = self.vision_timeout_seconds
        # 文本分类只有在传输中断或超时时重试一次。视觉重试沿用工作台的总尝试次数。
        attempts = self.vision_attempts if image is not None else min(2, self.vision_attempts)
        stage = "候选图视觉识别" if image is not None else "参考素材识别模型"
        for attempt in range(1, attempts + 1):
            # 解码缩图和重试退避期间，用户都可能关闭来源。不要把权限错误当成模型故障。
            if self.check_access is not None:
                self.check_access()
            try:
                response = await generate_with_deadline(
                    self.ctx, messages, **route, temperature=0.0, max_tokens=2048, timeout_seconds=timeout,
                )
            except (TimeoutError, ConnectionError) as exc:
                reason = "调用超时" if isinstance(exc, TimeoutError) else "连接中断"
                if attempt == attempts:
                    retries = f"（已重试 {attempt - 1} 次）" if attempt > 1 else ""
                    raise TaskRequestError("REFERENCE_RECOGNITION_FAILED", f"{stage}{reason}{retries}") from exc
            except Exception as exc:
                raise TaskRequestError("REFERENCE_RECOGNITION_FAILED", f"{stage}调用失败（{type(exc).__name__}）") from exc
            else:
                if attempt == attempts or not isinstance(response, dict) or response.get("success") is not False:
                    break
                reason = sanitize_provider_text(response.get("error", ""), max_chars=160)
                transport = re.search(r"(?i)timed?\s*out|超时|连接中断|connection (?:reset|aborted)", reason)
                busy = image is not None and re.search(r"(?i)\b(?:HTTP(?:/[\d.]+)?\s*|status(?:_code)?[= :]+)(408|429|502|503|504)\b", reason)
                if not transport and not busy:
                    break
            self.ctx.logger.warning(
                "%s将重试: task_id=%s model=%s attempt=%s total_attempts=%s timeout_seconds=%s reason=%s",
                stage, self.task_id, self.model, attempt, attempts, timeout, reason,
            )
            await asyncio.sleep(min(0.25 * attempt, 1.0))

        if not isinstance(response, dict) or not isinstance(response.get("success"), bool):
            raise TaskRequestError("REFERENCE_RECOGNITION_FAILED", "宿主返回了无效的参考素材识别状态")
        if not response["success"]:
            detail = response.get("error")
            if not isinstance(detail, str) or not detail.strip():
                detail = "宿主未提供错误原因"
            raise TaskRequestError("REFERENCE_RECOGNITION_FAILED", f"参考素材识别模型调用失败：{sanitize_provider_text(detail.strip())}")

        issue = llm_output_issue(response, max_tokens=2048)
        if issue:
            reason = {"truncated": "返回内容被截断", "refused": "拒绝识别", "invalid": "返回状态异常"}[issue]
            raise TaskRequestError("REFERENCE_RECOGNITION_FAILED", f"{stage}{reason}，未采用未确认的参考图")
        body = response.get("response")
        error = CandidateRecognitionError if image is not None else TaskRequestError
        if not isinstance(body, str) or not body.strip():
            raise error("REFERENCE_RECOGNITION_FAILED", "参考素材识别模型未返回有效文本")
        body = re.sub(r"^<think>.*?</think>\s*", "", body.strip().lstrip("\ufeff"), count=1, flags=re.S | re.I)
        fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", body, re.IGNORECASE | re.DOTALL)
        if fenced:
            body = fenced.group(1)
        try:
            value = json.loads(body, object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError):
            raise error("REFERENCE_RECOGNITION_FAILED", "参考素材识别模型返回了无效 JSON") from None
        if not isinstance(value, dict):
            raise error("REFERENCE_RECOGNITION_FAILED", "参考素材识别结果必须为 JSON 对象")
        return value

    async def self_subject(self, request: str, names: List[str]) -> str:
        value = await self._json(PROMPTS["zh-CN"]["self"].format(request=request, names=json.dumps(names, ensure_ascii=False)))
        if set(value) != {"subject"} or not isinstance(value["subject"], str) or value["subject"] not in {"self", "other", "uncertain"}:
            raise TaskRequestError("REFERENCE_RECOGNITION_FAILED", "自身识别返回了无效分类")
        return value["subject"]

    async def needs(self, request: str, *, source_count: int = 0) -> MaterialNeeds:
        value = await self._json(PROMPTS["zh-CN"]["query_guidance"] + PROMPTS["zh-CN"]["needs"].format(request=request, source_count=source_count))
        if isinstance(value.get("needs"), list):
            for item in value["needs"]:
                if not isinstance(item, dict):
                    continue
                # 模型有时只给出一份名称。只有原文确实包含它，才可复用为检索依据。
                subject = item.get("subject")
                mention = item.get("mention")
                if isinstance(subject, str) and len(subject) <= 100 and not mention and _contains_entity(request, subject):
                    item["mention"] = subject
                if isinstance(item.get("mention"), str):
                    if not item.get("query"):
                        item["query"] = item["mention"]
                    if not subject:
                        item["subject"] = item["mention"]
        try:
            result = MaterialNeeds.model_validate(value)
        except ValidationError:
            raise TaskRequestError("REFERENCE_RECOGNITION_FAILED", "素材需求识别返回了无效结构") from None
        unique = {}
        for need in result.needs:
            mention = "".join(normalize_tag(need.mention).split())
            if not _contains_entity(request, need.mention):
                if len(need.subject) > 100 or not _contains_entity(request, need.subject):
                    raise TaskRequestError("REFERENCE_RECOGNITION_FAILED", "素材检索对象不在用户原始请求中")
                need.mention = need.subject
                mention = "".join(normalize_tag(need.subject).split())
            if not _contains_entity(need.query, need.mention):
                # 模型可能将原话中的绰号替换成猜测的正式名。只用已核对的原词检索。
                need.query = need.mention
                if need.kind not in {"bot", "user"}:
                    need.subject = need.mention
            if (need.kind not in {"bot", "user"} and not _contains_entity(need.subject, need.mention)
                    and not _contains_entity(need.mention, need.subject)):
                need.subject = need.mention
            unique.setdefault((need.kind, need.role, mention), need)
        result.needs = list(unique.values())
        return result

    async def choose(self, images: List[ReferenceImage], need: MaterialNeed) -> Optional[ReferenceImage]:
        """从一批独立的公开候选中选最匹配的一张。无匹配和无法解析分开处理。"""
        if len(images) == 1:
            return images[0] if await self.matches(images[0], need) else None
        if not 2 <= len(images) <= 3:
            raise ValueError("每次比较 1～3 张候选图")
        try:
            preview = await asyncio.to_thread(_comparison_preview, images)
        except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
            raise CandidateRecognitionError("REFERENCE_RECOGNITION_FAILED", "候选图片预览无法解码") from None
        prompt = PROMPTS["zh-CN"]["compare"].format(count=len(images), request=need.model_dump_json())
        value = await self._json(prompt, preview)
        index = value.get("index")
        if set(value) != {"index"} or type(index) is not int or not 0 <= index <= len(images):
            raise CandidateRecognitionError("REFERENCE_RECOGNITION_FAILED", "模型没有返回有效的候选图编号")
        return images[index - 1] if index else None

    async def matches(self, image: ReferenceImage, need: MaterialNeed) -> bool:
        if image.description:
            value = await self._json(PROMPTS["zh-CN"]["description_match"].format(
                request=need.model_dump_json(), description=image.description,
            ))
            if set(value) != {"result"} or value["result"] not in ("match", "mismatch", "uncertain"):
                raise TaskRequestError("REFERENCE_RECOGNITION_FAILED", "图片描述匹配返回了无效分类")
            if value["result"] != "uncertain":
                return value["result"] == "match"
        value = await self._json(PROMPTS["zh-CN"]["match"].format(request=need.model_dump_json()), image)
        if set(value) != {"matches"} or type(value["matches"]) is not bool:
            raise CandidateRecognitionError("REFERENCE_RECOGNITION_FAILED", "候选图片识别返回了无效匹配结果")
        return value["matches"]
