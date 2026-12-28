"""Small synthetic results test resource gates without network or large rasters."""
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
import asyncio
import base64
import os
import struct
import zipfile
import zlib

import pytest
from test_provider_request_phases import module, comfy_provider
from test_workspace import image_bytes

collection = module('infrastructure.media.collection')
media = module('infrastructure.media.images')
errors = module('domain.errors')


def test_original_storage_rejects_mislabeled_images_before_writing(tmp_path):
    results = module('infrastructure.storage.results').ImageResultStore(tmp_path)
    gallery = module('infrastructure.storage.reference_assets').ReferenceAssetStore(tmp_path)
    buf = BytesIO()
    media.PILImage.new("RGB", (4, 4)).save(buf, "BMP")
    with pytest.raises(ValueError, match="PNG、JPEG 或 WebP"):
        results.save("a" * 12, [buf.getvalue()])
    with pytest.raises(ValueError, match="PNG、JPEG 或 WebP"):
        gallery.update(revision=0, operation="save", name="image", raw=buf.getvalue())
    assert not gallery.index.exists() and not results.images("a" * 12)


def test_original_chunk_reports_truncated_cache(tmp_path):
    results = module('infrastructure.storage.results').ImageResultStore(tmp_path)
    identifier = "a" * 12
    results.save(identifier, [image_bytes()])
    (results.root / identifier / "0.png").write_bytes(b"truncated")
    with pytest.raises(module("domain.task_errors").TaskRequestError) as error:
        results.original_chunk(identifier, 0, 0)
    assert error.value.code == "RESULT_UNAVAILABLE"


def png_header(width, height):
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(b'')) + chunk(b'IEND', b''))


@pytest.mark.parametrize('kind,classname', [('openai','OpenaiImage'), ('siliconflow','SiliconFlowImage'),
    ('zhipu','ZhipuImage'), ('volcengine','VolcengineImage'), ('novelai','NovelAIImage')])
def test_all_inline_collectors_stop_before_extra_decode(monkeypatch, kind, classname):
    monkeypatch.setattr(collection, 'MAX_RESULT_IMAGES', 2)
    provider = getattr(module('infrastructure.providers.' + kind), classname)('fake')
    raw = image_bytes()
    encoded = base64.b64encode(raw).decode()
    payload = {'data': [{'b64_json': encoded}] * 3}
    parser = provider._extract_images_from_json if kind == 'novelai' else provider._extract_images
    calls = []
    original = collection.base64.b64decode
    def decode(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)
    monkeypatch.setattr(collection.base64, 'b64decode', decode)
    with pytest.raises(errors.ProviderResultError) as failure:
        asyncio.run(parser(payload))
    assert len(calls) == 2
    assert not failure.value.retryable and not failure.value.allow_fallback


def test_nested_inline_formats_share_budget(monkeypatch):
    monkeypatch.setattr(collection, 'MAX_RESULT_IMAGES', 2)
    provider = module('infrastructure.providers.openai').OpenaiImage('fake')
    encoded = base64.b64encode(image_bytes()).decode()
    payload = {'choices': [{'message': {'content': [
        {'inlineData': {'data': encoded}}, {'source': {'data': encoded}}, {'b64_json': encoded}
    ]}}]}
    with pytest.raises(errors.ProviderResultError):
        asyncio.run(provider._extract_chat_completion_images(payload))


def test_zip_prechecks_before_extra_inflate(monkeypatch):
    monkeypatch.setattr(collection, 'MAX_RESULT_IMAGES', 2)
    provider = module('infrastructure.providers.novelai').NovelAIImage('fake')
    output = BytesIO()
    with zipfile.ZipFile(output, 'w') as archive:
        for index in range(3):
            archive.writestr(f'{index}.png', image_bytes())
    opened = []
    original = zipfile.ZipFile.open
    def record(self, *args, **kwargs):
        opened.append(1)
        return original(self, *args, **kwargs)
    monkeypatch.setattr(zipfile.ZipFile, 'open', record)
    with pytest.raises(errors.ProviderResultError):
        provider._extract_images_from_zip(output.getvalue())
    assert len(opened) == 2


def test_sdk_collection_is_bounded(monkeypatch):
    monkeypatch.setattr(collection, 'MAX_RESULT_IMAGES', 2)
    part = SimpleNamespace(thought=False, inline_data=SimpleNamespace(data=image_bytes(), mime_type='image/png'))
    response = SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(role='model', parts=[part] * 3))])
    with pytest.raises(errors.ProviderResultError):
        module('infrastructure.providers.gemini').GoogleImage._extract_images_from_generate_content_response(response)


def test_aggregate_bytes_checked_before_decode(monkeypatch):
    raw = image_bytes()
    monkeypatch.setattr(collection, 'MAX_RESULT_BYTES', len(raw) * 2 - 1)
    @collection.bounded_results
    def collect():
        collection.decode_result_base64(base64.b64encode(raw))
        collection.decode_result_base64(base64.b64encode(raw))
    with pytest.raises(errors.ProviderResultError):
        collect()
    assert collection._budget.get() is None


@pytest.mark.parametrize('size', [(8000,8000), (8193,1)])
def test_pixels_rejected_before_preview_decode(monkeypatch, size):
    raw = png_header(*size)
    with pytest.raises(ValueError, match='像素'):
        media.validate_image_bytes(raw)
    store = module('infrastructure.storage.results')
    def forbidden(*args, **kwargs):
        pytest.fail('raster decode/transposition should not begin')
    monkeypatch.setattr(store.ImageOps, 'exif_transpose', forbidden)
    with pytest.raises(ValueError, match='像素'):
        store.ImageResultStore._preview(raw, 320, 15000)


def test_4k_dimensions_and_total_pixel_gate(monkeypatch):
    assert media.check_image_dimensions(SimpleNamespace(size=(4096,4096))) == 16777216
    assert media.check_image_dimensions(SimpleNamespace(size=(8192,2048))) == 16777216
    assert media.check_image_dimensions(SimpleNamespace(size=(5000,4000))) == 20000000
    with pytest.raises(ValueError, match='像素'):
        media.check_image_dimensions(SimpleNamespace(size=(5000,4001)))
    monkeypatch.setattr(collection, 'MAX_RESULT_PIXELS', 640 * 400)
    with pytest.raises(errors.ProviderResultError):
        collection.validate_result_images([image_bytes(), image_bytes()])


def test_remaining_budget_reaches_download_reader(monkeypatch):
    downloads = module('infrastructure.media.downloads')
    raw = image_bytes()
    monkeypatch.setattr(collection, 'MAX_RESULT_BYTES', len(raw) * 2 - 1)
    calls = []
    async def fake_download(*args, **kwargs):
        calls.append(collection.current_budget().available())
        return args[0], raw
    monkeypatch.setattr(downloads, 'fetch_media', fake_download)
    @collection.bounded_results
    async def collect():
        for _ in range(3):
            await downloads.download_image('http://example.invalid/image', base_url='http://example.invalid',
                proxy_settings=None, timeout_seconds=1)
    with pytest.raises(errors.ProviderResultError):
        asyncio.run(collect())
    assert calls == [len(raw) * 2 - 1, len(raw) - 1]


@pytest.mark.parametrize('kind', ['aliyun', 'comfyui'])
def test_url_only_collectors_stop_downloads(monkeypatch, tmp_path, kind):
    monkeypatch.setattr(collection, 'MAX_RESULT_IMAGES', 2)
    downloads = module('infrastructure.media.downloads')
    calls = []
    async def download(*args, **kwargs):
        calls.append(1)
        return args[0], image_bytes()
    monkeypatch.setattr(downloads, 'fetch_media', download)
    if kind == 'aliyun':
        provider = module('infrastructure.providers.aliyun').AliyunImage('fake')
        operation = provider._extract_images({'output': {'choices': [{'message': {'content': [
            {'image': f'https://example.invalid/image-{index}'} for index in range(3)]}}]}})
    else:
        provider = comfy_provider(tmp_path)
        async def queue(*args): return 'remote-id'
        async def history(*args): return {}
        monkeypatch.setattr(provider, '_queue_prompt', queue)
        monkeypatch.setattr(provider, '_wait_for_history', history)
        monkeypatch.setattr(provider, '_extract_image_descriptors', lambda *args: [
            {'filename': 'image.png', 'subfolder': '', 'type': 'output'}] * 3)
        operation = provider._execute_workflow({}, 'draw')
    with pytest.raises(errors.ProviderResultError):
        asyncio.run(operation)
    assert len(calls) == 2


def test_budget_error_never_switches_generation_endpoint(monkeypatch):
    monkeypatch.setattr(collection, 'MAX_RESULT_IMAGES', 2)
    provider = module('infrastructure.providers.openai').OpenaiImage('fake')
    calls = []
    async def modes(*args): return ['images', 'chat_completions']
    async def post(**kwargs):
        calls.append(kwargs['url'])
        return {'data': [{'b64_json': base64.b64encode(image_bytes()).decode()}] * 3}
    monkeypatch.setattr(provider, '_resolve_request_modes', modes)
    monkeypatch.setattr(provider, '_post_json', post)
    with pytest.raises(errors.ProviderResultError):
        asyncio.run(provider.generate_images('test', 'model'))
    assert len(calls) == 1


@pytest.mark.parametrize("value", ["", "\r\n", "Z!ml4dHVyZQ==", "图像", "Zg", b"AA===", b"YWJj#$"])
def test_corrupt_result_base64_is_a_result_error(value):
    with pytest.raises(errors.ProviderResultError, match="Base64"):
        collection.decode_result_base64(value)


def test_only_compatible_decoders_accept_line_wrapping():
    raw = image_bytes()
    wrapped = base64.encodebytes(raw).decode("ascii")
    assert collection.decode_result_base64(wrapped) == raw
    with pytest.raises(errors.ProviderResultError):
        collection.decode_result_base64(wrapped, validate=True)


@pytest.mark.parametrize("kind", ["BMP", "TIFF", "GIF"])
def test_no_mismatched_content_type(kind):
    target = BytesIO()
    media.PILImage.new("RGB", (9, 9)).save(target, kind)
    raw = target.getvalue()
    assert media.detect_image_format(raw) == kind.lower()
    assert media.detect_mime_type(raw) == f"image/{kind.lower()}"
    assert media.validate_image_bytes(raw, decode=True) == raw
    with pytest.raises(errors.ProviderResultError, match="PNG、JPEG 或 WebP"):
        collection.validate_result_images([raw])


@pytest.mark.parametrize("kind", ["PNG", "WEBP"])
def test_generated_results_do_not_deliver_unreviewed_animation_frames(tmp_path, kind):
    first, second = (media.PILImage.new("RGB", (64, 64), color) for color in ("white", "red"))
    output = BytesIO()
    first.save(output, kind, save_all=True, append_images=[second], duration=150)
    raw = output.getvalue()
    assert media.validate_image_bytes(raw) == raw
    with pytest.raises(errors.ProviderResultError, match="静态"):
        collection.validate_result_images([raw])
    results = module("infrastructure.storage.results").ImageResultStore(tmp_path)
    with pytest.raises(ValueError, match="静态"):
        results.save("a" * 12, [raw])
    assert not results.images("a" * 12)
    candidate = module("infrastructure.references.materials")._decode_candidate(raw)
    assert candidate != raw and collection.validate_result_images([candidate]) == [candidate]


def test_unrecognized_encoding_is_never_marked_png():
    target = BytesIO()
    media.PILImage.new("RGB", (7, 7)).save(target, "PCX")
    for function in (media.validate_image_bytes, media.detect_image_format, media.detect_mime_type):
        with pytest.raises(ValueError, match="编码"):
            function(target.getvalue())


def test_truncated_jpeg_does_not_cross_material_or_generation_boundary():
    target = BytesIO()
    media.PILImage.new("RGB", (100, 100)).save(target, "JPEG")
    truncated = target.getvalue()[:-10]
    with pytest.raises(ValueError):
        module("interfaces.chat.message_images").decode_image_base64(base64.b64encode(truncated).decode())
    with pytest.raises(errors.ProviderResultError):
        collection.validate_result_images([truncated])


def test_result_transaction_never_exposes_or_evicts_for_failed_write(tmp_path, monkeypatch):
    storage = module("infrastructure.storage.results")
    results = storage.ImageResultStore(tmp_path)
    results.retention.RESULT_MAX_TASKS = 1
    old, new = "a" * 12, "b" * 12
    results.save(old, [image_bytes()])
    with monkeypatch.context() as patch:
        def full(*args):
            raise OSError("disk full")
        patch.setattr(storage, "write_json_atomically", full)
        with pytest.raises(OSError, match="disk full"):
            results.save(new, [image_bytes("blue")])
        assert results.images(old) and not results.images(new)
        assert {item.name for item in results.root.iterdir()} == {old}
    with pytest.raises(FileExistsError):
        results.save(old, [image_bytes("red")])
    assert results.save(new, [image_bytes("blue")]) == 1
    assert not results.images(old) and results.original_chunk(new, 0, 0)["done"]


def test_palette_transparency_and_exif_orientation_in_preview(tmp_path):
    results = module("infrastructure.storage.results").ImageResultStore(tmp_path)
    palette = BytesIO()
    image = media.PILImage.new("P", (48, 48))
    image.putpalette([255, 0, 0, 0, 255, 0])
    image.putpixel((10, 10), 1)
    image.save(palette, "PNG", transparency=0)
    exif = media.PILImage.Exif()
    exif[274] = 6
    rotated = BytesIO()
    media.PILImage.new("RGB", (80, 32)).save(rotated, "JPEG", exif=exif)
    task = "a" * 12
    results.save(task, [palette.getvalue(), rotated.getvalue()])
    with media.PILImage.open(results.root / task / "0.thumb.webp") as preview:
        assert preview.getpixel((0, 0))[-1] == 0
        assert preview.getpixel((10, 10))[-1] == 255
    with media.PILImage.open(results.root / task / "1.preview.webp") as preview:
        assert preview.size == (32, 80)
    info = results.preview(task, 1)
    assert info["mime"] == "image/webp" and (info["width"], info["height"]) == (32, 80)
    assert info["size"] == len(base64.b64decode(info["data_url"].split(",", 1)[1]))
    assert info["original"]["mime"] == "image/jpeg" and info["original"]["size"] == len(rotated.getvalue())
    assert (info["original"]["width"], info["original"]["height"]) == (80, 32)
    assert base64.b64decode(results.original_chunk(task, 1, 0)["data"]) == rotated.getvalue()
    (results.root / task / "1.preview.webp").write_bytes(rotated.getvalue())
    with pytest.raises(module("domain.task_errors").TaskRequestError, match="预览"):
        results.preview(task, 1)


def test_result_publish_error_keeps_previous_picture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = module("infrastructure.storage.results").ImageResultStore(tmp_path)
    store.retention.RESULT_MAX_TASKS = 1
    previous, current = "a" * 12, "b" * 12
    store.save(previous, [image_bytes()])
    rename = Path.rename

    def fail_publish(path: Path, target: Path) -> Path:
        if path.name.startswith(".saving-") and target == store.root / current:
            raise PermissionError("cannot publish result")
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", fail_publish)
    with pytest.raises(PermissionError, match="cannot publish"):
        store.save(current, [image_bytes("blue")])
    assert {item.name for item in store.root.iterdir()} == {previous}
    assert store.original_chunk(previous, 0, 0)["done"]


def test_active_results_cannot_force_unnecessary_eviction(tmp_path: Path) -> None:
    retention = module("infrastructure.storage.retention")
    protected, old, current = "a" * 12, "b" * 12, "c" * 12
    store = module("infrastructure.storage.results").ImageResultStore(
        tmp_path / "data", protected_tasks=lambda: {protected}, runtime_dir=tmp_path / "run",
    )
    store.save(protected, [image_bytes()])
    store.save(old, [image_bytes("red")])
    # 即便清掉全部未保护结果也容不下本次图片，保留已保存的作品。
    store.retention.RESULT_MAX_BYTES = store.cleanup(set())["bytes"]
    with pytest.raises(retention.CacheCapacityError):
        store.save(current, [image_bytes("blue"), image_bytes("green")])
    assert {item.name for item in store.root.iterdir()} == {old, protected}
    assert store.original_chunk(old, 0, 0)["done"]
    assert store.original_chunk(protected, 0, 0)["done"]


def test_result_scan_counts_nested_files_and_ignores_links(tmp_path: Path) -> None:
    retention = module("infrastructure.storage.retention").ArtifactRetention(tmp_path)
    task = tmp_path / "results" / ("a" * 12)
    nested = task / "legacy"
    nested.mkdir(parents=True)
    (task / "manifest.json").write_bytes(b"{}")
    (nested / "original.png").write_bytes(b"image")
    outside = tmp_path / "references"
    outside.mkdir()
    (outside / "keep.png").write_bytes(b"do not touch")
    assert retention.prune_results(set()) == {"removed": 0, "bytes": 7}
    try:
        (task / "link").symlink_to(outside, target_is_directory=True)
        (task / "copy").symlink_to(outside / "keep.png")
        (task.parent / ("c" * 12)).symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        # Windows 可能没有创建符号链接的权限，普通嵌套目录仍纳入容量统计。
        if os.name != "nt" or exc.winerror != 1314:
            raise
    assert retention.prune_results(set()) == {"removed": 0, "bytes": 7}
    retention.RESULT_MAX_BYTES = 6
    assert retention.prune_results(set()) == {"removed": 1, "bytes": 0}
    assert (outside / "keep.png").read_bytes() == b"do not touch"
