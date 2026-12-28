"""隔离验证预设、自动选图和新图/编辑的决策边界。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock
import asyncio
import json
import logging

import pytest

from test_references import module
from test_workspace import image_bytes, make_plugin as make_plugin


models = module("domain.configuration.models")
service = module("application.references.service")
matching = module("domain.matching")
intent = module("application.references.intent")
assets = module("infrastructure.storage.reference_assets")
recognition = module("application.references.recognition")


def test_gallery_replaces_several_missing_images_without_touching_other_files(tmp_path):
    store = assets.ReferenceAssetStore(tmp_path)
    store.update(revision=0, operation="save", name="默认", raw=image_bytes())
    snapshot = store.update(revision=1, operation="save", name="冬装", tags=["冬装"], raw=image_bytes() + b"winter")
    for item in snapshot["assets"]:
        store._path(item["id"], item["version"]).unlink()
    other = store.root / "original.image"
    other.write_bytes(b"user's file")
    for item in snapshot["assets"]:
        with pytest.raises(assets.TaskRequestError) as error:
            store.read(item["id"], kind="self")
        assert error.value.code == "REFERENCE_NOT_FOUND"
        snapshot = store.update(revision=snapshot["revision"], operation="save", name=item["name"],
                                tags=item["tags"], asset_id=item["id"], raw=image_bytes())
        assert store.read(item["id"], kind="self").raw == image_bytes()
    assert store.select_self(["冬装"]) == snapshot["assets"][1]["id"]
    assert other.read_bytes() == b"user's file"


def test_inactive_and_unchanged_bindings_do_not_block_saving_settings(make_plugin, monkeypatch):
    async def run():
        plugin = make_plugin()
        await plugin.on_load()
        try:
            workspace = plugin._workspace()
            store = workspace.tasks.references
            own = store.update(revision=0, operation="save", name="头像", raw=image_bytes())["assets"][0]
            preset = store.update(revision=1, operation="save", name="笔触", kind="preset", raw=image_bytes())["assets"][1]
            config = workspace.get_config().model_copy(deep=True)
            config.general.references.self_reference_ids = [own["id"]]
            config.style.presets = [models.StylePresetConfig(
                name=name, preset_type="image_to_image", reference_bindings=[{"asset_id": preset["id"]}]
            ) for name in ("草稿", "上色")]
            calls = []
            read = store._read_content

            def record(item):
                calls.append(item["id"])
                return read(item)

            monkeypatch.setattr(store, "_read_content", record)
            await workspace._validate_reference_assets(config)
            assert calls == []
            config.general.references.self_reference_enabled = config.style.image_edit_presets_enabled = True
            await workspace._validate_reference_assets(config)
            assert calls == [own["id"], preset["id"]]
            current = config.model_copy(deep=True)
            monkeypatch.setattr(workspace, "get_config", lambda: current)
            store._path(own["id"], own["version"]).unlink()
            calls.clear()
            await workspace._validate_reference_assets(config)
            config.general.references.self_reference_enabled = False
            await workspace._validate_reference_assets(config)
            assert calls == []
            config.general.references.self_reference_ids = [preset["id"]]
            with pytest.raises(ValueError, match="归属"):
                await workspace._validate_reference_assets(config)
        finally:
            await plugin.on_unload()

    asyncio.run(run())


def test_gallery_rejects_corrupt_original_and_metadata(tmp_path):
    store = assets.ReferenceAssetStore(tmp_path)
    snapshot = store.update(revision=0, operation="save", name="默认", raw=image_bytes())
    item = snapshot["assets"][0]
    store._path(item["id"], item["version"]).write_bytes(b"x" * item["size"])
    with pytest.raises(assets.TaskRequestError) as error:
        store.original_chunk(item["id"], item["version"], 0)
    assert error.value.code == "REFERENCE_UNAVAILABLE"
    for corrupted in (None, {**snapshot, "schema_version": True}, {**snapshot, "default_reference_id": []},
                      {**snapshot, "assets": [{**item, "kind": []}]},
                      {**snapshot, "assets": [{**item, "size": store.MAX_ASSET_BYTES + 1}]}):
        store.index.write_text(json.dumps(corrupted), encoding="utf-8")
        with pytest.raises(ValueError, match="索引"):
            store.snapshot()


def context():
    return SimpleNamespace(
        logger=logging.getLogger("selection"),
        llm=SimpleNamespace(generate=AsyncMock(side_effect=AssertionError("不应调用模型"))),
        web=SimpleNamespace(search=AsyncMock(side_effect=AssertionError("不应联网"))),
    )


async def prepare(config, store, ctx, text, *, prompt="", style="", options=None, mode="", images=None):
    return await service.freeze_reference_request(
        ctx=ctx, config=config, store=store, streams=None, prompt=prompt or text, style=style, negative="",
        stream_id="", images=images or [], urls=[""] * len(images or []), required_mode=mode,
        options=service.ChatReferenceOptions(user_request=text, **(options or {})), get_config=lambda: config,
    )


@pytest.mark.parametrize("groups,request_text,context_text,expected", [
    ([["art"], ["pixel"]], "Party", "", None),
    ([["ink"], ["blue ink"]], "用ＢＬＵＥ　ＩＮＫ画一只猫", "", 1),
    ([["水彩"], ["厚涂"]], "不要水彩，用厚涂", "水彩", 1),
    ([["水彩"], ["厚涂"]], "不要用水彩", "给猫画一幅水彩画", None),
    ([["水彩"], ["厚涂"]], "别画水彩，用厚涂", "水彩", 1),
    ([["水彩"], ["厚涂"]], "分别用水彩和厚涂", "", 0),
    ([["水彩"]], "之前画的是水彩，这次不要水彩", "水彩", None),
    ([["水彩"]], "之前不要水彩，这次用水彩", "", 0),
    ([["ink"]], "without ink, use pink", "ink", None),
    ([["水彩"], ["厚涂"]], "水彩不要厚涂", "", 0),
    ([["水彩"], ["厚涂"]], "水彩不用了，换厚涂", "", 1),
    ([["水彩"], ["厚涂"], ["铅笔"]], "不要水彩和厚涂，换铅笔", "水彩", 2),
    ([["油画"], ["线稿"]], "不要油画，但是线稿", "", 1),
    ([["ink"], ["素描"]], "without ink, 素描", "", 1),
    ([["水彩"], ["鉛筆"]], "水彩は使わない、鉛筆", "", 1),
    ([["수채화"], ["연필"]], "수채화 제외, 연필", "", 1),
    ([["冬", "冬装"], ["冬装", "海边"]], "冬装在海边", "", 1),
    ([["白", "白雪"], ["雪地"]], "白雪覆盖雪地", "", 0),
    ([["日落"], ["海边", "晚霞"]], "日落", "海边晚霞", 0),
    ([["日落"], ["海边", "晚霞"]], "给我画张图", "海边晚霞", 1),
    ([["水彩"], ["水彩"]], "水彩", "", 0),
])
def test_tag_ranking(groups, request_text, context_text, expected):
    assert matching.select_tagged(groups, request_text, context=context_text) == expected


@pytest.mark.parametrize("text", ["不要在网上搜甘雨", "不要找网图", "别搜图", "不要分别搜索甘雨和刻晴的图片", "无须联网", "do not use the web", "never search online"])
def test_no_web_instruction_beats_inherited_material_sources(text):
    assert not intent.allows_web(text)


@pytest.mark.parametrize("use_self", [False, True])
def test_unavailable_optional_assets_only_block_the_branch_that_uses_them(tmp_path, use_self):
    async def run():
        store = assets.ReferenceAssetStore(tmp_path)
        store.update(revision=0, operation="save", name="常服", raw=image_bytes())
        snapshot = store.update(revision=1, operation="save", name="笔触", kind="preset", raw=image_bytes())
        cfg = models.DrawpicConfig()
        cfg.general.references.self_reference_enabled = True
        cfg.style.image_edit_presets_enabled = True
        cfg.style.default_image_edit_preset = "笔触"
        cfg.style.presets = [models.StylePresetConfig(
            name="笔触", preset_type="image_to_image", reference_bindings=[{"asset_id": snapshot["assets"][1]["id"]}],
        )]
        for item in snapshot["assets"]:
            store._path(item["id"], item["version"]).unlink()
        ctx = context()
        ctx.llm.generate = AsyncMock(return_value={"success": True,
                                                   "response": json.dumps({"subject": "self" if use_self else "other"})})
        pending = await prepare(cfg, store, ctx, "画这位角色", options={"self_reference": "auto"})
        if use_self:
            with pytest.raises(service.TaskRequestError) as failure:
                await pending.prepare("selected")
            assert failure.value.code == "REFERENCE_NOT_FOUND"
        else:
            result = await pending.prepare("unrelated")
            assert result.task_type == "draw" and not result.images and not result.style
        with pytest.raises(service.TaskRequestError, match="文件缺失"):
            await prepare(cfg, store, ctx, "画你自己", options={"self_reference": "required"})
        with pytest.raises(service.TaskRequestError, match="文件缺失"):
            await prepare(cfg, store, ctx, "画这位角色", style="笔触")
    asyncio.run(run())


@pytest.mark.parametrize("request_text", ["@汀芽 自画像", "帮我画你自己", "画你的自拍", "画汀芽在海边", "画你穿冬装的样子"])
def test_chat_clear_self_uses_gallery_without_recognition_or_search(tmp_path, request_text):
    async def run():
        store = assets.ReferenceAssetStore(tmp_path)
        store.update(revision=0, operation="save", name="默认", tags=[], raw=image_bytes())
        winter = image_bytes() + b"winter"
        store.update(revision=1, operation="save", name="冬装", tags=["冬装"], raw=winter, prompt="保留围巾")
        cfg = models.DrawpicConfig()
        refs = cfg.general.references
        refs.self_reference_enabled = refs.allow_web_material_search = True
        refs.self_names = ["汀芽"]
        ctx = context()
        pending = await prepare(cfg, store, ctx, request_text, options={"self_reference": "auto", "material_sources": ["web"]})
        result = await pending.prepare("self")
        assert result.task_type == pending.expected_mode == "edit_image" and pending.self_reference_used
        assert result.images == ([winter] if "冬装" in request_text else [image_bytes()])
        assert result.prompt.count(refs.self_reference_prompt) == 1
        ctx.llm.generate.assert_not_awaited()
        ctx.web.search.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.parametrize("text", ["@汀芽 画甘雨", "画我的自拍", "不要画你的自拍", "画你喜欢的动物", "引文“画你自己”", "自拍", "画一只猫"])
def test_drawing_words_addressee_and_quotes_are_not_proof_of_self(text):
    assert not intent.direct_self_request(text, ["汀芽"])


def test_explicit_tags_outrank_original_and_description(tmp_path):
    store = assets.ReferenceAssetStore(tmp_path)
    first = store.update(revision=0, operation="save", name="常服", tags=["常服"], raw=image_bytes())
    second = store.update(revision=1, operation="save", name="冬", tags=["冬装", "海边"], raw=image_bytes() + b"w")
    default = first["default_reference_id"]
    assert store.select_self(["常服"], "穿冬装在海边", context="冬装") == default
    assert store.select_self([], "不要冬装", context="冬装") == default
    assert store.select_self([], "海边") == second["assets"][1]["id"]


def test_chat_can_match_bound_preset_without_changing_forced_or_default_modes(tmp_path):
    async def run():
        store = assets.ReferenceAssetStore(tmp_path)
        raw = image_bytes()
        asset = store.update(revision=0, operation="save", name="画风", kind="preset", tags=[], raw=raw)["assets"][0]
        cfg = models.DrawpicConfig()
        cfg.style.image_edit_presets_enabled = True
        cfg.style.default_image_edit_preset = "海报"
        cfg.style.presets = [
            models.StylePresetConfig(name="纸张", tags=["纸"], positive_prompt_template="纸质 {prompt}"),
            models.StylePresetConfig(name="海报", tags=["剪纸"], preset_type="image_to_image",
                                     positive_prompt_template="剪纸效果 {prompt}", reference_bindings=[{"asset_id": asset["id"]}]),
        ]
        for text, style, mode, expected in [
            ("剪纸小猫", "", "", "海报"), ("小猫", "", "", ""),
            ("剪纸小猫", "", "draw", "纸张"), ("剪纸小猫", "none", "", ""),
            ("剪纸小猫", "纸张", "", "纸张"), ("小猫", "", "edit_image", "海报"),
        ]:
            pending = await prepare(cfg, store, context(), text, style=style, mode=mode)
            result = await pending.prepare("preset")
            assert result.style == expected
            assert result.images == ([raw] if expected == "海报" else [])
            assert result.task_type == ("edit_image" if expected == "海报" else "draw")
        pending = await prepare(cfg, store, context(), "剪纸小猫")
        await pending.prepare("preset")
        cfg.style.image_edit_presets_enabled = False
        with pytest.raises(service.TaskRequestError, match="图生图预设已关闭"):
            pending.validate_reference_usage()
        assert (await (await prepare(cfg, store, context(), "剪纸小猫")).prepare("off")).images == []
    asyncio.run(run())


def test_group_keeps_self_local_and_only_verifies_the_missing_character(tmp_path, monkeypatch):
    async def run():
        store = assets.ReferenceAssetStore(tmp_path)
        raw = image_bytes()
        store.update(revision=0, operation="save", name="形象", tags=[], raw=raw)
        cfg = models.DrawpicConfig()
        refs = cfg.general.references
        refs.allow_web_material_search = refs.self_reference_enabled = refs.multi_reference_confirmed = True
        ctx = context()
        candidate = service.ReferenceImage(raw + b"public", "web")
        web = AsyncMock(return_value=[candidate])
        verify = AsyncMock(return_value=True)
        monkeypatch.setattr(service.MaterialSource, "web", web)
        monkeypatch.setattr(recognition.ReferenceRecognizer, "matches", verify)
        pending = await prepare(cfg, store, ctx, "画你和甘雨合照", options={
            "self_reference": "auto", "material_sources": ["web"], "web_reference_subject": "甘雨",
        })
        result = await pending.prepare("group")
        assert result.images == [raw, candidate.raw] and result.strict_reference_inputs
        assert "Image 1: identity: bot" in result.prompt and "Image 2: identity: 甘雨" in result.prompt
        assert verify.await_count == 1 and verify.await_args.args[0] == candidate
        assert web.await_count == 1
        ctx.llm.generate.assert_not_awaited()
    asyncio.run(run())


def test_chat_auto_sources_obey_request_and_explicit_empty_selection(make_plugin):
    plugin = make_plugin(False)
    refs = plugin.config.general.references
    refs.allow_web_material_search = refs.allow_chat_material_search = refs.self_reference_enabled = True

    def options(text, **values):
        result = plugin._drawing_reference_options({"message": {"raw_message": [{"type": "text", "data": text}]}}, values)
        return result["material_sources"]

    assert options("帮我画你的自拍", self_reference="required") == []
    assert options("画你和甘雨合照", self_reference="required") == ["web"]
    assert options("帮我画甘雨", material_sources=[], web_reference_subject="甘雨") == []
    assert options("不要联网，画甘雨", material_sources=["web"], web_reference_subject="甘雨") == []
    assert options("帮我画一只猫") == ["web"]
    assert options("继续改上次的画") == ["chat", "web"]


@pytest.mark.parametrize("text", ["我本人", "你的照片", "user", "https://example.org", "a@b.example", "令牌 sk-012345678901234"])
def test_private_search_terms_never_leave_plugin(text):
    with pytest.raises(service.TaskRequestError):
        intent.validate_public_subject(text)


@pytest.mark.parametrize("text", ["发一张自拍", "@汀芽 来张自拍照吧", "Please draw yourself!", "あなたの自画像を描いて", "너의 자화상"])
def test_self_portrait_ignores_spurious_public_subject(text, tmp_path):
    async def run():
        store = assets.ReferenceAssetStore(tmp_path)
        store.update(revision=0, operation="save", name="默认", tags=[], raw=image_bytes())
        cfg = models.DrawpicConfig()
        refs = cfg.general.references
        refs.self_reference_enabled = refs.allow_web_material_search = True
        ctx = context()
        pending = await prepare(cfg, store, ctx, text, options={
            "self_reference": "auto", "material_sources": ["web"], "web_reference_subject": "误识别的名字",
        })
        result = await pending.prepare("self")
        assert result.images == [image_bytes()] and pending.self_reference_used
        ctx.llm.generate.assert_not_awaited()
        ctx.web.search.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.parametrize("text,count,separate", [
    ("画一张猫的图片", 0, False), ("帮我找素材，找不到也行", 0, False),
    ("给我搜索甘雨的参考图，然后画两张新图", 1, False), ("帮我找两张甘雨参考图", 2, False),
    ("不许联网，找一张参考图", 0, False), ("分别搜一下甘雨和刻晴的素材", 2, True),
    ("find two reference images of the tower", 2, False), ("搜索三张原图", 3, False),
    ("搜索 ４ 张素材", 4, False), ("不要找图", 0, False),
    ("帮我找上一张图片重新生成", 0, False), ("找甘雨参考图画两张图", 1, False),
    ("帮我找我发的照片", 0, False), ("find the previous photo", 0, False),
    ("先搜一下甘雨，然后再帮我画她", 1, False), ("你先搜索甘雨再画", 1, False),
    ("画一个搜索按钮", 0, False), ("请勿访问互联网，先搜甘雨再画", 0, False),
    ("search for Ganyu then draw her", 1, False), ("搜一下我发的图片再画", 0, False),
])
def test_direct_material_request_separates_input_count_from_generation_count(text, count, separate):
    result = intent.web_request(text)
    assert (result.minimum, result.separate) == (count, separate)


@pytest.mark.parametrize("multi,complete", [(False, True), (True, True), (True, False)])
def test_explicit_multiple_requires_distinct_verified_images(tmp_path, monkeypatch, multi, complete):
    async def run():
        store = assets.ReferenceAssetStore(tmp_path)
        cfg = models.DrawpicConfig()
        refs = cfg.general.references
        refs.allow_web_material_search = True
        refs.allow_material_multi_reference = multi
        ctx = context()
        first = service.ReferenceImage(image_bytes(), "web")
        second = service.ReferenceImage(image_bytes() + b"new", "web")
        batch = [first, first, second] if complete else [first, first]
        web = AsyncMock(return_value=batch)
        monkeypatch.setattr(service.MaterialSource, "web", web)
        ctx.llm.generate = AsyncMock(side_effect=[
            {"success": True, "response": '{"index":1}' if complete else '{"matches":true}'},
            {"success": True, "response": '{"matches":true}'},
        ])
        pending = await prepare(cfg, store, ctx, "请找两张悉尼歌剧院的参考图", options={
            "material_sources": ["web"], "web_reference_subject": "悉尼歌剧院",
        })
        if not multi or not complete:
            with pytest.raises(service.TaskRequestError) as error:
                await pending.prepare("multiple")
            assert error.value.code == ("MATERIAL_LIMIT" if not multi else "MATERIAL_MISSING")
            assert web.await_count == (0 if not multi else 2)
            assert ctx.llm.generate.await_count == int(multi)
        else:
            result = await pending.prepare("multiple")
            assert result.images == [first.raw, second.raw]
            assert result.strict_reference_inputs
            web.assert_awaited_once()
            assert ctx.llm.generate.await_count == 2
    asyncio.run(run())


@pytest.mark.parametrize("multi,needs", [(True, 2), (False, 2), (True, 1), (True, 0)])
def test_explicit_separate_subjects_never_drop_second_name(tmp_path, monkeypatch, multi, needs):
    async def run():
        store = assets.ReferenceAssetStore(tmp_path)
        cfg = models.DrawpicConfig()
        refs = cfg.general.references
        refs.allow_web_material_search = True
        refs.allow_material_multi_reference = multi
        ctx = context()
        subjects = ["甘雨", "刻晴"]
        targets = {name: service.ReferenceImage(image_bytes() + name.encode(), "web") for name in subjects}
        web = AsyncMock(side_effect=lambda query, *, subject: [targets[subject]])
        monkeypatch.setattr(service.MaterialSource, "web", web)
        plan = {"chat_followup": False, "needs": [
            {"subject": name, "role": "identity", "web_search": True} for name in subjects[:needs]
        ]}
        ctx.llm.generate = AsyncMock(side_effect=[
            {"success": True, "response": json.dumps(plan)},
            *[{"success": True, "response": '{"matches":true}'}] * 2,
        ])
        pending = await prepare(cfg, store, ctx, "请分别搜一下甘雨和刻晴的参考图", options={
            "material_sources": ["web"], "web_reference_subject": "甘雨",
        })
        if multi and needs == 2:
            result = await pending.prepare("multiple")
            assert result.images == [image.raw for image in targets.values()]
            assert web.await_count == 2
        else:
            with pytest.raises(service.TaskRequestError) as error:
                await pending.prepare("multiple")
            assert error.value.code == ("MATERIAL_LIMIT" if not multi else "MATERIAL_MISSING")
            web.assert_not_awaited()
    asyncio.run(run())


def test_recognition_budget_stops_pending_web_reads_before_next_batch(monkeypatch):
    async def run():
        matcher_module = module("application.references.material_match")
        ctx = context()
        ctx.llm.generate = AsyncMock(return_value={"success": True, "response": '{"matches":false}'})
        cfg = models.DrawpicConfig()
        cfg.general.references.allow_web_material_search = True
        monkeypatch.setattr(matcher_module, "MAX_VISUAL_CANDIDATES", 1)
        web = AsyncMock(return_value=[service.ReferenceImage(image_bytes(), "web")])
        next_batch = AsyncMock()
        monkeypatch.setattr(service.MaterialSource, "web", web)
        monkeypatch.setattr(service.MaterialSource, "next_batch", next_batch)
        pending = await prepare(cfg, None, ctx, "画甘雨", options={
            "material_sources": ["web"], "web_reference_subject": "甘雨",
        })
        with pytest.raises(service.TaskRequestError) as error:
            await pending.prepare("budget")
        assert error.value.code == "MATERIAL_BUDGET_EXCEEDED"
        next_batch.assert_not_awaited()
        web.assert_awaited_once()
    asyncio.run(run())


def test_excluded_preset_name_cannot_be_restored_by_alias_tag_or_default():
    cfg = models.DrawpicConfig()
    cfg.style.presets = [
        models.StylePresetConfig(name="水彩", tags=["手绘", "插画"], positive_prompt_template="水彩 {prompt}"),
        models.StylePresetConfig(name="铅笔", tags=["手绘"], positive_prompt_template="铅笔 {prompt}"),
    ]
    cfg.style.default_style = "水彩"
    resolver = service.StylePromptResolver(cfg.style)
    assert resolver.select_for_task("", "draw", "不要水彩，手绘插画").name == "铅笔"
    assert resolver.select_for_task("", "draw", "不要水彩", context="插画") is None
    assert resolver.select_for_task("水彩", "draw", "不用水彩").name == "水彩"


@pytest.mark.parametrize("text", [
    "画猫，不要访问网络", "画猫，不要调用网络", "画猫，别联网查资料", "画猫，禁止访问网络",
    "画猫，无需找素材", "画猫，不要取材", "画猫，不要自动取材", "do not access the internet",
    "画你自己", "自画像", "帮我画你的自拍", "@汀芽 自画像",
])
def test_chat_cannot_search_for_a_portrait_or_overrule_opt_out(make_plugin, text):
    plugin = make_plugin(False)
    refs = plugin.config.general.references
    refs.self_reference_enabled = False
    refs.allow_web_material_search = refs.allow_chat_material_search = True
    result = plugin._drawing_reference_options(
        {"message": {"raw_message": [{"type": "text", "data": text}]}},
        {"self_reference": "required", "web_reference_subject": "汀芽", "material_sources": ["web"]},
    )
    assert result["material_sources"] == [] and result["self_reference"] == "off"
    assert "web_reference_subject" not in result
    if "取材" in text:
        assert not intent.allows_history(text + "，继续改上一张")


@pytest.mark.parametrize("text,optional", [
    ("画甘雨，能找到参考图更好，找不到也行", True),
    ("画甘雨，如果可以搜一下参考图", True),
    ("如果可以把背景换成雪山，给我找甘雨参考图", False),
    ("必须找参考图，找不到也行", False),
    ("参考图可选", True),
    ("find a reference image of an opera house if possible", True),
    ("please find reference images of Sydney, a boat is optional", False),
    ("在聊天里找我发过的参考图，找不到也行", False),
])
def test_web_optional_is_explicitly_about_material(text, optional):
    assert intent.web_request(text).optional is optional


@pytest.mark.parametrize("route", ["subject", "plan"])
@pytest.mark.parametrize("outcome,code", [
    ("empty", ""), ("unrelated", ""), ("match", ""), ("broken", "WEB_MATERIAL_UNAVAILABLE"),
    ("blocked", "WEB_MATERIAL_UNAVAILABLE"), ("invalid", "REFERENCE_RECOGNITION_FAILED"),
    ("mandatory", "MATERIAL_MISSING"), ("edit", "MATERIAL_MISSING"),
])
def test_only_opt_in_allows_absent_web_images_and_never_skips_real_errors(tmp_path, monkeypatch, route, outcome, code):
    async def run():
        store = assets.ReferenceAssetStore(tmp_path)
        cfg = models.DrawpicConfig()
        cfg.general.references.allow_web_material_search = True
        cfg.general.references.material_vision_attempts = 1
        ctx = context()
        ctx.web.search = AsyncMock(return_value={"results": []})
        if outcome == "broken":
            ctx.web.search = AsyncMock(return_value={"error": "failure"})
        if outcome == "blocked":
            ctx.web.search = AsyncMock(side_effect=PermissionError("HTTP 403"))
        subject = "悉尼歌剧院"
        text = "画悉尼歌剧院，帮我找参考图"
        if outcome != "mandatory":
            text += "，找不到也行"
        options = {"material_sources": ["web"]}
        responses = []
        if route == "subject":
            options["web_reference_subject"] = subject
        else:
            plan = {"chat_followup": False, "needs": [
                {"subject": subject, "role": "identity", "web_search": True},
            ]}
            responses.append({"success": True, "response": json.dumps(plan)})
        if outcome in {"unrelated", "match", "invalid"}:
            web = AsyncMock(return_value=[service.ReferenceImage(image_bytes(), "web")])
            monkeypatch.setattr(service.MaterialSource, "web", web)
            responses.append({"success": True, "response": "invalid" if outcome == "invalid"
                              else json.dumps({"matches": outcome == "match"})})
        ctx.llm.generate = AsyncMock(side_effect=responses)
        pending = await prepare(cfg, store, ctx, text, options=options, mode="edit_image" if outcome == "edit" else "")
        if code:
            with pytest.raises(service.TaskRequestError) as error:
                await pending.prepare("optional")
            assert error.value.code == code
            return
        result = await pending.prepare("optional")
        if outcome == "match":
            assert result.task_type == "edit_image" and result.images == [image_bytes()]
            assert not result.optional_skipped
        else:
            assert result.optional_skipped
            assert result.task_type == "draw" and result.images == []
            if outcome == "empty":
                assert ctx.web.search.await_count == 2
    asyncio.run(run())


@pytest.mark.parametrize("text,chat,web", [
    ("请找我发过的参考图", True, False),
    ("不要用网图，改我刚才的图", True, False),
    ("分别修改上张和这张", True, True),
    ("不要参考之前的图，搜一下悉尼歌剧院的网图", False, True),
    ("帮我找网上的甘雨参考图，和你刚画的放在一起", True, True),
])
def test_chat_lookup_does_not_imply_network_search(text, chat, web):
    assert intent.allows_history(text) is chat
    assert intent.chat_allows_web(text) is web


def test_one_gallery_revision_and_deduplicated_bytes_still_validate_each_file(tmp_path, monkeypatch):
    async def run():
        store = assets.ReferenceAssetStore(tmp_path)
        raw = image_bytes("blue")
        store.update(revision=0, operation="save", name="机器人", tags=[], raw=raw)
        snapshot = store.update(revision=1, operation="save", name="角色底图", tags=[], raw=raw, kind="preset")
        first, second = snapshot["assets"]
        config = models.DrawpicConfig()
        config.general.references.self_reference_enabled = True
        reads = []
        load = store.snapshot

        def read():
            reads.append("index")
            return load()

        monkeypatch.setattr(store, "snapshot", read)
        options = dict(self_reference="required", reference_ids=[second["id"]], multi_reference_confirmed=True)
        frozen = await prepare(config, store, context(), "画张你的自画像", options=options)
        assert reads == ["index"]
        assert frozen.frozen[first["id"]].raw is frozen.frozen[second["id"]].raw
        assert frozen.frozen[first["id"]].source == "self"
        assert frozen.frozen[second["id"]].source == "preset"
        path = store._path(second["id"], second["version"])
        path.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
        with pytest.raises(service.TaskRequestError) as error:
            await prepare(config, store, context(), "画张你的自画像", options=options)
        assert error.value.code == "REFERENCE_UNAVAILABLE"
        assert (await frozen.prepare("before-revision-change")).images == [raw]

    asyncio.run(run())


@pytest.mark.parametrize("text", [
    "请勿联网，画甘雨", "不需要上网查图，画甘雨", "全程离线画甘雨", "拒绝自动搜索，画甘雨",
    "不要使用任何参考图，画一棵树", "参考图不要，画甘雨", "画甘雨，不要额外的参考图片。",
    "Don't go online, draw Ganyu", "no reference photos, draw Ganyu", "draw Ganyu without searching",
    "参考画像を使わないで描いて", "인터넷 없이 그려줘",
])
def test_search_refusal_blocks_planner_subject_without_discarding_attached_image(tmp_path, text):
    async def run():
        config = models.DrawpicConfig()
        config.general.references.allow_web_material_search = True
        ctx = context()
        raw = image_bytes()
        pending = await prepare(config, assets.ReferenceAssetStore(tmp_path), ctx, text,
                                options={"material_sources": ["web"], "web_reference_subject": "甘雨"},
                                images=[raw])
        result = await pending.prepare("refuse")
        assert result.images == [raw] and not pending.options.material_sources
        ctx.llm.generate.assert_not_awaited()
        ctx.web.search.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("text", [
    "帮我画一只猫", "@汀芽 画只小狗吧！", "please draw a cat", "猫を一匹描いて", "나무 그려줘",
])
def test_generic_new_drawing_skips_material_classification(tmp_path, text):
    async def run():
        config = models.DrawpicConfig()
        config.general.references.allow_web_material_search = True
        config.general.references.allow_chat_material_search = True
        ctx = context()
        pending = await prepare(config, assets.ReferenceAssetStore(tmp_path), ctx, text,
                                options={"material_sources": ["chat", "web"]})
        result = await pending.prepare("generic")
        assert not result.images and result.task_type == "draw"
        ctx.llm.generate.assert_not_awaited()
        ctx.web.search.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("text", [
    "画一个“大肥鱼”", "画一只猫，参考上张", "画一只猫头鹰吉祥物", "画小猫牌机械键盘", "画一只猫和甘雨",
    "画一棵树，联网找对应照片", "draw a cat from the game", "draw a cat-like robot", "我发的猫",
])
def test_generic_shortcut_never_matches_part_of_a_request(text):
    assert not intent.plain_drawing(text)


def test_mention_without_request_never_enables_automatic_references(make_plugin):
    plugin = make_plugin(False)
    refs = plugin.config.general.references
    refs.allow_web_material_search = refs.allow_chat_material_search = refs.self_reference_enabled = True
    message = {"raw_message": [
        {"type": "at", "data": {"target_user_nickname": "小麦"}},
        {"type": "text", "data": "   "},
        {"type": "image", "data": "图片描述"},
    ]}
    options = plugin._drawing_reference_options({"message": message}, {"self_reference": "auto"}, prompt="一张自拍")
    assert options["self_reference"] == "off" and not options["user_request"]
    assert not options["material_sources"]
