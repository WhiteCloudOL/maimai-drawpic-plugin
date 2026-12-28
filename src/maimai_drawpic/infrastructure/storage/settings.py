"""绘图通用设置与预设的独立配置文件及旧 TOML 迁移。"""

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from typing import Any, Dict, List, Tuple
from uuid import uuid4
import json
import math
import shutil

from ...domain.configuration.models import DrawpicConfig, StylePresetConfig, migrate_legacy_review_config
from .atomic import write_json_atomically

WORKSPACE_SECTIONS = ("general", "style")
LEGACY_REVIEW_SECTIONS = ("prompt_review", "image_review")


def file_digest(path: Path) -> str | None:
    try:
        return sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def payload_digest(payload: Dict[str, Any]) -> str:
    """按 write_json_atomically 的 UTF-8、缩进和换行计算提交后的文件摘要。"""
    return sha256((json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")).hexdigest()


def verify_unchanged(path: Path, expected: str | None) -> None:
    if file_digest(path) != expected:
        raise ValueError(f"{path.name} 已在外部修改，已保留原文件，请重新加载插件后再保存")


def workspace_config(config: Dict[str, Any]) -> Dict[str, Any]:
    result = {key: deepcopy(config[key]) for key in WORKSPACE_SECTIONS if key in config}
    if any(not isinstance(values, dict) for values in result.values()):
        raise ValueError("工作台配置分类必须是对象")
    general = result.get("general", {})
    legacy = general.pop("fallback_model", "")
    if legacy and not general.get("fallback_models"):
        general["fallback_models"] = [legacy]
    return result


def merge_workspace_settings(current: Dict[str, Any], updates: Dict[str, Any]) -> Dict[str, Any]:
    """旧页面仅提供当时可见的字段。省略的字段原样保留，显式空值和列表按提交内容替换。"""

    def merge(target: Dict[str, Any], fields: Dict[str, Any]) -> None:
        for key, value in fields.items():
            if isinstance(value, dict) and isinstance(target.get(key), dict):
                merge(target[key], value)
            else:
                target[key] = deepcopy(value)

    candidate = workspace_config(current)
    merge(candidate, workspace_config(updates))
    return candidate


def parse_config_json(text: str) -> Any:
    """磁盘文件和保存请求共用同一解析规则，拒绝重复字段和溢出的数值。"""

    def object_pairs(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("配置文件包含重复字段，已保留原文件")
            result[key] = value
        return result

    def finite_number(raw: str) -> float:
        value = float(raw)
        if not math.isfinite(value):
            raise ValueError("配置包含非有限数值，已保留原文件")
        return value

    if not text.strip():
        raise ValueError("配置内容为空，已保留原文件，请从备份恢复后重新加载")
    try:
        return json.loads(text, object_pairs_hook=object_pairs, parse_constant=finite_number, parse_float=finite_number)
    except json.JSONDecodeError as exc:
        raise ValueError(f"配置 JSON 格式错误，请检查第 {exc.lineno} 行第 {exc.colno} 列") from None
    except RecursionError:
        raise ValueError("配置嵌套过深，已保留原文件") from None


def read_json_file(path: Path) -> Dict[str, Any]:
    try:
        return parse_config_json(path.read_text(encoding="utf-8-sig"))
    except UnicodeDecodeError:
        raise ValueError(f"{path.name} 需要 UTF-8 编码，已保留原文件") from None
    except ValueError as exc:
        raise ValueError(f"{path.name} {exc}") from None


class WorkspaceSettingsStore:
    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / "workspace_settings.json"
        self.values: Dict[str, Any] = {}
        self.revision = 0
        self.disk_digest: str | None = None
        self.warnings: List[str] = []

    @staticmethod
    def validate_payload(payload: Any, *, warnings: List[str] | None = None) -> Dict[str, Any]:
        if not isinstance(payload, dict) or type(payload.get("schema_version")) is not int:
            raise ValueError("workspace_settings.json 格式或版本不正确")
        version = payload["schema_version"]
        fields = {"schema_version", "settings"} | ({"revision"} if version == 2 else set())
        if version not in (1, 2) or set(payload) != fields:
            raise ValueError("workspace_settings.json 格式或版本不正确")
        if version == 2 and (type(payload["revision"]) is not int or payload["revision"] < 0):
            raise ValueError("workspace_settings.json 修订号无效")
        values = payload["settings"]
        if not isinstance(values, dict) or set(values) != set(WORKSPACE_SECTIONS):
            raise ValueError("workspace_settings.json 缺少配置分类或包含未知分类")
        migrated = migrate_legacy_review_config(values)
        # 延迟导入以复用同一严格字段校验，防止升级时静默丢弃未知数据。
        from .platforms import _validate_fields

        for section, fields in migrated.items():
            model = DrawpicConfig.model_fields[section].annotation
            try:
                _validate_fields(model, fields)
            except ValueError:
                # 仅隔离当前版本可独立验证的预设行。审核、权限及其他通用配置损坏时不能猜测默认值。
                if (
                    warnings is None or version != 2 or section != "style"
                    or not isinstance(fields, dict) or not isinstance(fields.get("presets"), list)
                ):
                    raise
                usable = []
                for index, preset in enumerate(fields["presets"], 1):
                    try:
                        _validate_fields(StylePresetConfig, preset)
                    except ValueError as exc:
                        warnings.append(
                            f"workspace_settings.json 第 {index} 个绘图预设无效。{exc}。"
                            "已跳过该预设并保留文件，请备份并修正后重新加载插件"
                        )
                    else:
                        usable.append(preset)
                style = {**fields, "presets": usable}
                _validate_fields(model, style)
                migrated = {**migrated, "style": style}
        return {**payload, "settings": migrated}

    def read_payload(self, *, warnings: List[str] | None = None) -> Dict[str, Any]:
        return self.validate_payload(read_json_file(self.path), warnings=warnings)

    def check_legacy_conflicts(self, document: Dict[str, Any]) -> None:
        if not self.path.exists():
            return
        sections = set(document) & set(WORKSPACE_SECTIONS)
        if set(document) & set(LEGACY_REVIEW_SECTIONS):
            sections.add("general")
        if not sections:
            return
        payload = self.read_payload()
        saved = workspace_config(DrawpicConfig.model_validate(payload["settings"]).model_dump(mode="json"))
        restored = workspace_config(
            DrawpicConfig.model_validate(migrate_legacy_review_config(document)).model_dump(mode="json")
        )
        if any(saved[section] != restored[section] for section in sections):
            raise ValueError(
                "旧 config.toml 与 workspace_settings.json 存在冲突，已保留原文件。请先备份，确认保留哪份绘图设置，再移走另一份后重新加载插件。"
            )

    def initialize(
        self, legacy: Dict[str, Any], *, expected_digest: str | None, allow_isolation: bool = False,
    ) -> None:
        """只迁移工作台 JSON。平台存储负责检查、备份并分阶段移除同一份 TOML。"""
        self.disk_digest = expected_digest
        verify_unchanged(self.path, expected_digest)
        self.warnings = []
        payload = self.read_payload(warnings=self.warnings if allow_isolation else None) if self.disk_digest else None
        source = payload["settings"] if payload is not None else legacy
        self.values = workspace_config(
            DrawpicConfig.model_validate(migrate_legacy_review_config(source)).model_dump(mode="json")
        )
        self.revision = payload.get("revision", 0) if payload is not None else 0
        verify_unchanged(self.path, self.disk_digest)
        if payload is None or payload["schema_version"] == 1:
            if payload is not None:
                backup = self.path.parent / "migration_backups" / f"workspace-settings-{uuid4().hex}.json"
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(self.path, backup)
                if file_digest(backup) != self.disk_digest:
                    raise RuntimeError("通用配置备份校验失败，保留原文件")
            self._save()

    def payload(self, values: Dict[str, Any] | None = None, revision: int | None = None) -> Dict[str, Any]:
        return {
            "schema_version": 2,
            "revision": self.revision if revision is None else revision,
            "settings": self.values if values is None else values,
        }

    def _save(self, values: Dict[str, Any] | None = None, revision: int | None = None) -> None:
        payload = self.payload(values, revision)
        verify_unchanged(self.path, self.disk_digest)
        write_json_atomically(self.path, payload)
        self.disk_digest = payload_digest(payload)

    def save(self, values: Dict[str, Any], revision: int) -> None:
        if self.warnings:
            raise ValueError("workspace_settings.json 含无效预设，已保留原文件，请备份并修正后重新加载插件")
        candidate = deepcopy(values)
        self._save(candidate, revision)
        self.values, self.revision = candidate, revision
