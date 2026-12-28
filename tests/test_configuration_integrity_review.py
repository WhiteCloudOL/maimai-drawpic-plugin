"""工作台旧配置、单条损坏、外部编辑和保存事务。仅使用临时目录和模拟宿主。"""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from importlib import import_module
from pathlib import Path
from threading import Event
from typing import Any, Dict
import asyncio
import json
import pytest
import tomlkit

from test_workspace import _PACKAGE, make_plugin as make_plugin, storage

settings = import_module(f"{_PACKAGE}.src.maimai_drawpic.infrastructure.storage.settings")


def _store(root: Path) -> storage.WorkspaceConfigStore:
    store = storage.WorkspaceConfigStore(root / "data", root / "plugin/config.toml")
    store.initialize({})
    return store


def _save_platform(store: storage.WorkspaceConfigStore, name: str = "main", model: str = "custom/model") -> None:
    store.save_provider({"kind": "aliyun", "name": name, "config": {
        "api_key": "private-platform-fixture", "models": [model], "default_size": "1328*1328",
        "model_size_overrides": [f"{model}=1024*1536"], "negative_prompt": "指定反向词",
    }}, store.revision)


def _json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_bytes())


def test_old_editor_omissions_and_reset_do_not_change_key_or_enablement(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _save_platform(store)
    identifier = store.providers[0]["id"]
    store.set_provider_enabled(identifier, False, store.revision)
    expected = deepcopy(store.providers[0])
    expected["config"]["negative_prompt"] = ""
    stale_editor = {
        "kind": "aliyun", "name": "main", "id": identifier,
        "config": {"enabled": True, "api_key": " \t", "negative_prompt": ""},
    }
    store.save_provider(stale_editor, store.revision)
    assert _store(tmp_path).providers == [expected]
    defaults = storage._mask_secrets(store.platform_model("aliyun")().model_dump(mode="json"))
    store.save_provider({**stale_editor, "config": defaults}, store.revision)
    reset = _store(tmp_path).providers[0]["config"]
    assert reset == {**defaults, "api_key": "private-platform-fixture", "enabled": False}
    store.save_provider({**stale_editor, "clear_api_key": True, "config": {}}, store.revision)
    assert not _store(tmp_path).public_snapshot()["providers"][0]["has_api_key"]


def test_sparse_v2_reload_preserves_custom_prompts_and_deduplicates_text(tmp_path: Path) -> None:
    path = _store(tmp_path).settings.path
    source = {
        "schema_version": 2, "revision": 17,
        "settings": {"general": {
            "request_retry_count": 0, "prompt_review_prompt": "自定审核\r\n保留此行  ",
            "image_review_prompt": "只改我的图片审核", "tool_prompts": {"draw": "我的画图说明"},
            "group_access_ids": ["A", "A", "B"],
            "references": {
                "self_reference_prompt": "沿用我的角色设定", "self_keywords": ["画图", "画图", "自拍"],
                "deepseek_api_key": "private-search-fixture",
            },
        }, "style": {"presets": [{"name": "我的预设", "positive_prompt_template": "我的风格 {prompt}"}]}},
    }
    original = json.dumps(source, ensure_ascii=False, indent=4).encode("utf-8-sig")
    path.write_bytes(original)
    store = _store(tmp_path)
    assert path.read_bytes() == original
    assert store.revision == 17
    snapshot = store.public_snapshot()
    assert snapshot["deepseek_search_key_configured"] and "private-search-fixture" not in json.dumps(snapshot)
    settings_copy = store.settings_snapshot()
    settings_copy["general"]["references"].clear()
    assert store.settings_snapshot()["general"]["references"]["self_keywords"] == ["画图", "自拍"]
    store.save_common({"general": {"references": {"self_keywords": []}, "failure_reason_enabled": False}}, {}, 17)
    current = _store(tmp_path).settings_snapshot()
    general = current["general"]
    assert general["group_access_ids"] == ["A", "B"]
    assert general["request_retry_count"] == 0
    assert general["tool_prompts"]["draw"] == "我的画图说明"
    for key in ("prompt_review_prompt", "image_review_prompt"):
        assert general[key] == source["settings"]["general"][key]
    assert general["references"]["self_keywords"] == []
    assert general["references"]["deepseek_api_key"] == "private-search-fixture"
    assert general["references"]["self_reference_prompt"] == "沿用我的角色设定"
    assert current["style"]["presets"][0]["positive_prompt_template"] == "我的风格 {prompt}"


@pytest.mark.parametrize("damage", ["bad_models", "unknown_field", "unknown_kind", "bad_row", "nested_instance"])
def test_invalid_platform_isolated_without_overwriting_source(tmp_path: Path, damage: str) -> None:
    store = _store(tmp_path)
    _save_platform(store)
    payload = _json(store.path)
    broken = {"id": "a" * 32, "kind": "openai", "name": "broken", "config": {"api_key": "private-fixture"}}
    if damage == "bad_models":
        broken["config"]["models"] = ["good", {"bad": "private-value"}]
    if damage == "unknown_field":
        broken["config"]["private-field"] = "private-value"
    if damage == "unknown_kind":
        broken["kind"] = "private-unavailable-kind"
    if damage == "nested_instance":
        broken["config"]["instances"] = [{"api_key": "private-nested-fixture"}]
    payload["providers"].append(None if damage == "bad_row" else broken)
    original = json.dumps(payload, ensure_ascii=False, indent=4).encode("utf-8")
    store.path.write_bytes(original)
    loaded = _store(tmp_path)
    assert loaded.providers == store.providers
    assert "第 2 个平台" in loaded.configuration_warnings[0]
    assert "private-" not in json.dumps(loaded.public_snapshot())
    with pytest.raises(ValueError, match="保留原文件"):
        loaded.delete_provider(store.providers[0]["id"], loaded.revision)
    loaded.save_common({"general": {"request_retry_count": 0}}, {}, loaded.revision)
    assert _store(tmp_path).settings.values["general"]["request_retry_count"] == 0
    assert store.path.read_bytes() == original
    payload["providers"].pop()
    storage.write_json_atomically(store.path, payload)
    repaired = _store(tmp_path)
    assert not repaired.configuration_warnings
    repaired.set_provider_enabled(repaired.providers[0]["id"], False, repaired.revision)


def test_invalid_preset_keeps_other_presets_and_disallows_writing_filtered_copy(tmp_path: Path) -> None:
    store = _store(tmp_path)
    payload = _json(store.settings.path)
    payload["settings"]["style"]["presets"] = [
        {"name": "可用", "positive_prompt_template": "自定义提示"},
        {"name": "损坏", "reference_bindings": [{"asset_id": "private-ref", "role": "private-invalid"}]},
    ]
    original = json.dumps(payload, ensure_ascii=False).encode()
    store.settings.path.write_bytes(original)
    loaded = _store(tmp_path)
    assert "第 2 个绘图预设" in loaded.configuration_warnings[0]
    with pytest.raises(ValueError, match="工作台存在无效预设，请修正并重新加载后再删除参考图"):
        loaded.require_reference_deletion_safe()
    assert "private-" not in json.dumps(loaded.public_snapshot())
    assert [item["name"] for item in loaded.settings_snapshot()["style"]["presets"]] == ["可用"]
    with pytest.raises(ValueError, match="无效预设"):
        loaded.save_common({"style": {"presets": []}}, {}, loaded.revision)
    _save_platform(loaded)
    with pytest.raises(ValueError, match="无效预设"):
        loaded.save_provider({**loaded.providers[0], "name": "changed"}, loaded.revision)
    assert loaded.settings.path.read_bytes() == original
    assert _store(tmp_path).providers == loaded.providers


def test_slash_ambiguous_model_selector_cannot_break_runtime_on_save_or_reload(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _save_platform(store, "A", "B/C")
    _save_platform(store, "valid", "D")
    original = store.path.read_bytes()
    with pytest.raises(ValueError, match="完整模型名称"):
        _save_platform(store, "A/B", "C")
    assert original == store.path.read_bytes()
    payload = _json(store.path)
    payload["providers"].append({
        "id": "a" * 32, "kind": "openai", "name": "A/B", "config": {"models": ["C"]},
    })
    storage.write_json_atomically(store.path, payload)
    original = store.path.read_bytes()
    restarted = _store(tmp_path)
    assert [item["name"] for item in restarted.providers] == ["valid"]
    assert "完整模型名称冲突" in restarted.configuration_warnings[0]
    assert original == store.path.read_bytes()


def test_same_directory_writers_cannot_both_commit_same_revision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first, other = _store(tmp_path), _store(tmp_path)
    entered, release, started = Event(), Event(), Event()
    original = storage.write_json_atomically

    def write(path: Path, payload: Dict[str, Any]) -> None:
        if path == first.path:
            entered.set()
            assert release.wait(5)
        original(path, payload)

    def update() -> None:
        started.set()
        other.save_common({"general": {"request_retry_count": 3}}, {}, other.revision)

    monkeypatch.setattr(storage, "write_json_atomically", write)
    with ThreadPoolExecutor(max_workers=2) as pool:
        winning = pool.submit(_save_platform, first)
        try:
            assert entered.wait(5)
            stale = pool.submit(update)
            assert started.wait(5)
        finally:
            release.set()
        winning.result()
        with pytest.raises(ValueError, match="外部修改"):
            stale.result()
    restarted = _store(tmp_path)
    assert restarted.providers == first.providers
    assert restarted.revision == first.revision == other.revision + 1
    assert restarted.settings_snapshot() == first.settings_snapshot()


@pytest.mark.parametrize("earlier", [True, False])
def test_external_write_between_rename_targets_keeps_journal_and_both_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, earlier: bool,
) -> None:
    store = _store(tmp_path)
    _save_platform(store)
    trigger, target = (store.settings.path, store.path) if earlier else (store.path, store.settings.path)
    original = storage.write_json_atomically

    def write(path: Path, payload: Dict[str, Any]) -> None:
        original(path, payload)
        if path == trigger:
            data = _json(target)
            data["revision"] = 111
            original(target, data)

    monkeypatch.setattr(storage, "write_json_atomically", write)
    result = store.save_provider({**store.providers[0], "name": "Renamed"}, store.revision)
    assert result["saved"] and result["recovery_pending"]
    with pytest.raises(ValueError, match="配置事务尚未完成"):
        store.require_reference_deletion_safe()
    with pytest.raises(ValueError, match="配置事务尚未完成"):
        storage.WorkspaceConfigStore(store.path.parent, store.config_path).require_reference_deletion_safe()
    assert _json(target)["revision"] == 111
    files = {path: path.read_bytes() for path in (store.path, store.settings.path, store.transaction_path)}
    with pytest.raises(ValueError, match="存在冲突"):
        _store(tmp_path)
    assert all(path.read_bytes() == raw for path, raw in files.items())


@pytest.mark.parametrize("file", ["workspace_settings.json", "platforms.json"])
def test_external_reformat_requires_reload_instead_of_automatic_overwrite(tmp_path: Path, file: str) -> None:
    store = _store(tmp_path)
    _save_platform(store)
    path = store.path.parent / file
    original = b"\xef\xbb\xbf  " + path.read_bytes()
    path.write_bytes(original)
    if path == store.settings.path:
        with pytest.raises(ValueError, match="外部修改"):
            store.require_reference_deletion_safe()
    else:
        store.require_reference_deletion_safe()
    with pytest.raises(ValueError, match="外部修改"):
        store.save_common({"general": {"request_retry_count": 0}}, {}, store.revision)
    assert _store(tmp_path).providers == store.providers
    assert path.read_bytes() == original


@pytest.mark.parametrize("file", ["workspace_settings.json", "platforms.json"])
@pytest.mark.parametrize("raw", [
    b" \n", b"\xfe", b'{"private-":', b'{"private-":1,"private-":2}', b'{"private-":1e999}',
])
def test_invalid_json_preserved_without_leaking_body(tmp_path: Path, file: str, raw: bytes) -> None:
    path = tmp_path / "data" / file
    path.parent.mkdir()
    path.write_bytes(raw)
    with pytest.raises(ValueError) as err:
        _store(tmp_path)
    assert file in str(err.value) and "private-" not in str(err.value)
    assert list(path.parent.iterdir()) == [path] and path.read_bytes() == raw


def test_legacy_backup_race_does_not_overwrite_external_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _store(tmp_path).settings.path
    legacy = {"schema_version": 1, "settings": {"general": {}, "style": {}}}
    storage.write_json_atomically(path, legacy)
    changed = {**legacy, "settings": {"general": {"request_retry_count": 0}, "style": {}}}
    copy = settings.shutil.copy2

    def external_save(source: Path, target: Path) -> None:
        if source == path:
            storage.write_json_atomically(path, changed)
        copy(source, target)

    monkeypatch.setattr(settings.shutil, "copy2", external_save)
    with pytest.raises(RuntimeError, match="备份校验失败"):
        _store(tmp_path)
    assert _json(path) == changed
    monkeypatch.undo()
    assert _store(tmp_path).settings_snapshot()["general"]["request_retry_count"] == 0


@pytest.mark.parametrize("empty", [False, True])
def test_runner_snapshot_cannot_replace_current_legacy_toml(tmp_path: Path, empty: bool) -> None:
    config = tmp_path / "plugin/config.toml"
    config.parent.mkdir()
    raw = b"" if empty else (
        '[plugin]\nconfig_version="2.30.0"\n[openai]\napi_key="private-disk"\nmodels=["custom-model"]\n'
        '[prompt_review]\nenabled=true\nreview_prompt="我的审核模板"\n'
    ).encode("utf-8-sig")
    config.write_bytes(raw)
    store = storage.WorkspaceConfigStore(tmp_path / "data", config)
    store.initialize({"openai": {"api_key": "private-runner"}, "prompt_review": {"review_prompt": "旧的模板"}})
    if empty:
        assert not store.providers and config.read_bytes() == b""
        assert store.settings_snapshot()["general"]["prompt_review_prompt"] != "旧的模板"
    else:
        assert set(tomlkit.parse(config.read_text(encoding="utf-8"))) == {"plugin"}
        assert any(path.read_bytes() == raw for path in (store.path.parent / "migration_backups").glob("*.toml"))
        current = _store(tmp_path)
        assert current.providers[0]["config"]["api_key"] == "private-disk"
        assert current.providers[0]["config"]["models"] == ["custom-model"]
        assert current.settings_snapshot()["general"]["prompt_review_prompt"] == "我的审核模板"
        assert "private-" not in json.dumps(current.public_snapshot())


@pytest.mark.parametrize("section", [
    "[openai]", "[general.references]", "[prompt_review]", "[[style.presets]]\nname='existing'",
    "[volcengine]\nunified_models = 1",
])
def test_legacy_unknown_or_malformed_field_stops_before_migration(tmp_path: Path, section: str) -> None:
    config = tmp_path / "plugin/config.toml"
    config.parent.mkdir()
    original = (section + "\nprivate_field='private-value'\n").encode()
    config.write_bytes(original)
    with pytest.raises(ValueError, match="冲突") as error:
        _store(tmp_path)
    assert "private" not in str(error.value)
    assert config.read_bytes() == original
    assert not list((tmp_path / "data").rglob("*"))


def test_reload_with_missing_gallery_and_isolated_bad_platform_keeps_working(make_plugin: Any) -> None:
    async def run() -> None:
        plugin = make_plugin()
        await plugin.on_load()
        missing = "f" * 32
        try:
            store = plugin._platform_store
            refs = {"self_reference_enabled": True, "self_reference_ids": [missing]}
            store.save_common({"general": {"references": refs}}, {}, store.revision)
        finally:
            await plugin.on_unload()
        data = _json(store.path)
        data["providers"].append({
            "kind": "openai", "id": "b" * 32, "name": "bad",
            "config": {"api_key": "private-fixture", "models": [{"invalid": "private-value"}]},
        })
        storage.write_json_atomically(store.path, data)
        restarted = make_plugin(False)
        await restarted.on_load()
        try:
            snapshot = await restarted.workspace_bootstrap()
            assert len(snapshot["providers"]) == 1 and snapshot["configuration_warnings"]
            assert "private-" not in json.dumps(snapshot)
            await restarted.workspace_settings_save('{"general":{"request_retry_count":0}}', snapshot["revision"])
            assert restarted.config.general.request_retry_count == 0
            assert restarted.config.general.references.self_reference_ids == [missing]
            assert _json(store.path) == data
        finally:
            await restarted.on_unload()
        logs = (store.path.parent / "logs/drawpic.log").read_text(encoding="utf-8")
        assert any("WARNING" in line and "第 2 个平台" in line for line in logs.splitlines())
        assert "private-fixture" not in logs and "private-value" not in logs

    asyncio.run(run())


@pytest.mark.parametrize("section", ["[openai]\napi_key='private-'", "[general]\nrequest_retry_count=0"])
def test_original_toml_backup_required_before_writing_either_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, section: str,
) -> None:
    config = tmp_path / "plugin/config.toml"
    config.parent.mkdir()
    original = section.encode("utf-8-sig")
    config.write_bytes(original)

    def unavailable(source: Path, target: Path) -> None:
        raise OSError("模拟备份失败")

    monkeypatch.setattr(storage.shutil, "copy2", unavailable)
    with pytest.raises(OSError, match="模拟备份失败"):
        _store(tmp_path)
    assert not list((tmp_path / "data").rglob("*.json"))
    assert config.read_bytes() == original


def test_external_toml_removal_between_stages_cannot_import_new_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = tmp_path / "plugin/config.toml"
    config.parent.mkdir()
    config.write_text("[openai]\napi_key='private-'\n[general]\nrequest_retry_count=0", encoding="utf-8")
    original = storage.write_text_atomically
    changed = b"[general]\nrequest_retry_count=4\n"

    def replace(path: Path, text: str) -> None:
        original(path, text)
        if path == config:
            path.write_bytes(changed)

    monkeypatch.setattr(storage, "write_text_atomically", replace)
    with pytest.raises(ValueError, match="外部修改"):
        _store(tmp_path)
    assert config.read_bytes() == changed
    assert not (tmp_path / "data/workspace_settings.json").exists()


def test_v1_json_quota_preserves_explicit_group_override(tmp_path: Path) -> None:
    store = _store(tmp_path)
    old = {"general": {
        "quota_enabled": False, "default_quota": 17, "quota_period": "weekly",
        "group_quota_enabled": True, "group_default_quota": 28,
    }, "style": {}}
    original = json.dumps({"schema_version": 1, "settings": old}).encode("utf-8")
    store.settings.path.write_bytes(original)
    current = _store(tmp_path)
    general = current.settings_snapshot()["general"]
    assert general["group_quota_enabled"] and not general["private_quota_enabled"]
    assert general["group_default_quota"] == 28 and general["private_default_quota"] == 17
    assert general["group_quota_period"] == general["private_quota_period"] == "weekly"
    assert current.settings_snapshot() == _store(tmp_path).settings_snapshot()
    assert any(path.read_bytes() == original for path in (store.path.parent / "migration_backups").glob("*.json"))


def test_external_json_between_stages_preserves_both_versions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = storage.WorkspaceConfigStore(tmp_path / "data", tmp_path / "plugin/config.toml")
    store.config_path.parent.mkdir()
    original = b"[general]\nrequest_retry_count=0\n"
    store.config_path.write_bytes(original)
    external = {"schema_version": 2, "revision": 5, "settings": {"general": {"request_retry_count": 2}, "style": {}}}
    initialize = store.settings.initialize

    def race(*args: Any, **kwargs: Any) -> None:
        storage.write_json_atomically(store.settings.path, external)
        initialize(*args, **kwargs)

    monkeypatch.setattr(store.settings, "initialize", race)
    with pytest.raises(ValueError, match="外部修改"):
        store.initialize({})
    assert store.config_path.read_bytes() == original
    assert _json(store.settings.path) == external


def test_normalizing_old_names_cannot_create_ambiguous_routes_on_load(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _save_platform(store, "ok", "original")
    payload = _json(store.path)
    payload["providers"].extend([
        {"id": "a" * 32, "kind": "aliyun", "name": "Main Model", "config": {"models": ["B/C"]}},
        {"id": "b" * 32, "kind": "openai", "name": "Main_Model/B", "config": {"models": ["C"]}},
    ])
    storage.write_json_atomically(store.path, payload)
    restarted = _store(tmp_path)
    assert restarted.providers == store.providers
    assert "完整模型名称冲突" in restarted.configuration_warnings[0]
    restarted.save_common({"general": {"request_retry_count": 0}}, {}, restarted.revision)
    assert payload == _json(store.path)


@pytest.mark.parametrize("placeholder", ["your-openai-compatible-api-key", "your-openai-api-key"])
def test_example_key_cannot_replace_credentials_or_authorize_discovery(tmp_path: Path, placeholder: str) -> None:
    store = _store(tmp_path)
    assert not store.model_discovery_config({"kind": "openai"})["api_key"]
    base = {"kind": "openai", "name": "main"}
    store.save_provider({**base, "config": {"api_key": "private-real"}}, store.revision)
    update = {"kind": "openai", "id": store.providers[0]["id"], "config": {"api_key": placeholder}}
    with pytest.raises(ValueError, match="示例密钥"):
        store.model_discovery_config(update)
    store.save_provider({**base, **update}, store.revision)
    assert _store(tmp_path).providers[0]["config"]["api_key"] == "private-real"
    store.save_provider({**base, **update, "clear_api_key": True}, store.revision)
    assert not _store(tmp_path).public_snapshot()["providers"][0]["has_api_key"]
