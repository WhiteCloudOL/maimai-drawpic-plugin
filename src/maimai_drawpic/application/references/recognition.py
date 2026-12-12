"""有界、无状态的主体与候选识别。"""

from io import BytesIO
from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from typing import Any, Dict, List, Literal, Optional, Tuple
import asyncio
import base64
import json
import re

from ...domain.configuration.references import DEFAULT_MATERIAL_VISION_ATTEMPTS, DEFAULT_MATERIAL_VISION_TIMEOUT_SECONDS
from ...domain.references import ReferenceImage, normalize_tag
from ...domain.task_errors import TaskRequestError
from ...infrastructure.http import sanitize_provider_text
from ...infrastructure.media.images import check_image_dimensions
from ..llm import generate_with_deadline, resolve_llm_route
from .prompts import PROMPTS


class CandidateRecognitionError(TaskRequestError):
    """单张图片无法解码或模型未给出明确判断，不能当成匹配成功。"""


def _visual_input(raw: bytes) -> Dict[str, str]:
    with Image.open(BytesIO(raw)) as image:
        check_image_dimensions(image)
        image.load()
        fmt = image.format
        if fmt not in {"PNG", "JPEG"} or max(image.size) > 1024 or len(raw) > 1536 * 1024:
            preview = ImageOps.exif_transpose(image)
            preview.thumbnail((1024, 1024), Image.LANCZOS)
            output = BytesIO()
            if "A" in preview.getbands() or "transparency" in preview.info:
                preview.convert("RGBA").save(output, "PNG")
                fmt = "PNG"
            else:
                preview.convert("RGB").save(output, "JPEG", quality=90)
                fmt = "JPEG"
            raw = output.getvalue()
    return {"type": "image", "image_format": fmt.lower(), "image_base64": base64.b64encode(raw).decode("ascii")}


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
                 vision_attempts: int = DEFAULT_MATERIAL_VISION_ATTEMPTS, task_id: str = "") -> None:
        self.ctx = ctx
        self.model = model
        self.vision_timeout_seconds = vision_timeout_seconds
        self.vision_attempts = vision_attempts
        self.task_id = task_id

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
            try:
                response = await generate_with_deadline(
                    self.ctx, messages, **route, temperature=0.0, max_tokens=900, timeout_seconds=timeout,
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
        try:
            result = MaterialNeeds.model_validate(value)
        except ValidationError as exc:
            raise TaskRequestError("REFERENCE_RECOGNITION_FAILED", "素材需求识别返回了无效结构") from exc
        original = "".join(normalize_tag(request).split())
        for need in result.needs:
            mention = "".join(normalize_tag(need.mention).split())
            if not mention or mention not in original:
                raise TaskRequestError("REFERENCE_RECOGNITION_FAILED", "素材检索对象不在用户原始请求中")
            if mention not in "".join(normalize_tag(need.query).split()):
                # 模型可能将原话中的绰号替换成猜测的正式名。只用已核对的原词检索。
                need.query = need.mention
                if need.kind not in {"bot", "user"}:
                    need.subject = need.mention
        return result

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
