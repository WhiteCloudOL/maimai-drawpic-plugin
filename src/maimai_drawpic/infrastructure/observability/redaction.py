"""在宿主日志、任务持久化和公开结果共享同一组实例密钥。"""

from pydantic import ValidationError
from threading import RLock
from typing import Any, Dict, Iterable, List, Tuple
from uuid import uuid4
import logging
import traceback

from ...domain.errors import ProviderError
from ..http import normalize_provider_diagnostic, sanitize_provider_text


def redact_known(value: Any, secrets: Iterable[str], *, max_chars: int = 500) -> str:
    """当前及已轮换的实例密钥、平台诊断和历史日志统一处理。"""
    text = normalize_provider_diagnostic(value)
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return sanitize_provider_text(text, max_chars=max_chars)


class SecretRedactor(logging.Filter):
    """插件存活期间保留已知密钥，配置轮换不会暴露旧任务的诊断。"""

    def __init__(self) -> None:
        super().__init__()
        self._lock = RLock()
        self._secrets: Tuple[str, ...] = ()

    def add(self, values: Iterable[str]) -> None:
        with self._lock:
            secrets = set(self._secrets)
            secrets.update(value for value in values if value)
            self._secrets = tuple(sorted(secrets, key=len, reverse=True))

    def known_values(self) -> List[str]:
        """日志线程复用已载入的密钥，不能为每条消息等待配置写盘锁。"""
        with self._lock:
            return list(self._secrets)

    def add_config(self, values: Dict[str, Any]) -> None:
        pending, secrets = [values], []
        while pending:
            item = pending.pop()
            if isinstance(item, dict):
                secrets.extend(
                    value for key, value in item.items() if key in {"api_key", "password", "deepseek_api_key"} and isinstance(value, str)
                )
                pending.extend(item.values())
            elif isinstance(item, list):
                pending.extend(item)
        self.add(secrets)

    def redact(self, value: Any, *, max_chars: int = 2000) -> str:
        with self._lock:
            secrets = self._secrets
        return redact_known(value, secrets, max_chars=max_chars)

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, ValidationError):
            record.msg = validation_message(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(validation_message(value) if isinstance(value, ValidationError) else value for value in record.args)
        record.msg = self.redact(record.getMessage(), max_chars=4000)
        record.args = ()
        if record.stack_info:
            record.stack_info = self.redact(record.stack_info, max_chars=12000)
        if record.exc_info:
            _, error, tb = record.exc_info
            if isinstance(error, ValidationError):
                diagnostic = "".join(traceback.format_tb(tb)) + validation_message(error)
            else:
                diagnostic = logging.Formatter().formatException(record.exc_info)
            record.exc_text = self.redact(diagnostic, max_chars=12000)
            record.exc_info = None
        return True


def validation_message(error: Exception) -> str:
    """只暴露受控字段和错误类别，省略输入值、未知键和 Pydantic 调试链接。"""
    if not isinstance(error, ValidationError):
        return str(error)
    errors = error.errors(include_input=False, include_url=False)
    if not errors:
        return "参数校验失败"
    first = errors[0]
    kind = first["type"]
    if kind == "value_error":
        return first["msg"].removeprefix("Value error, ")
    path = first["loc"][:-1] if kind == "extra_forbidden" else first["loc"]
    # 公开参数只显示首层字段。工作台固定配置节保留嵌套路径以定位表单项。
    nested = path and path[0] in {"general", "style", "prompt_review", "image_review"}
    location = ".".join(str(value) for value in (path if nested else path[:1])
                        if isinstance(value, int) or isinstance(value, str) and value.isidentifier())
    field = f"（{location}）" if location else ""
    limits = {
        "greater_than_equal": ("ge", "不能小于"),
        "less_than_equal": ("le", "不能大于"),
        "greater_than": ("gt", "必须大于"),
        "less_than": ("lt", "必须小于"),
    }
    if kind in limits:
        key, rule = limits[kind]
        limit = first.get("ctx", {}).get(key)
        if isinstance(limit, (int, float)):
            return f"参数{field}{rule} {limit}"
    reason = {
        "extra_forbidden": "含有不支持的字段",
        "missing": "不能为空",
        "string_type": "应为文本",
        "bool_type": "应为开关值",
        "int_type": "应为整数",
        "list_type": "应为列表",
        "json_invalid": "应为有效的 JSON",
        "literal_error": "不在允许的选项中",
        "too_long": "超出允许的数量",
        "string_too_long": "超过长度限制",
    }.get(kind, "格式或取值无效")
    return f"参数{field}{reason}"


def outward_error(owner: Any, error: Exception) -> str:
    """Keep expected validation useful; unexpected failures expose only a log ID."""

    redactor = getattr(owner, "_redactor", None)
    redact = redactor.redact if redactor is not None else sanitize_provider_text
    if isinstance(error, (ValueError, PermissionError, ProviderError)):
        return redact(validation_message(error))
    reference = uuid4().hex[:12]
    owner.ctx.logger.error(
        "请求处理异常: error_id=%s error=%s", reference, redact(error),
    )
    return f"请求处理失败，请稍后重试或联系管理员（错误 ID：{reference}）"
