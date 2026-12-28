"""硅基流动图片代际协议和模型边界。"""

from typing import Any, Dict
import asyncio
import base64
import pytest

from test_config_i18n import _bootstrap_plugin_package

_bootstrap_plugin_package()

from maimai_drawpic_pkg.src.maimai_drawpic.domain.configuration.platforms.siliconflow import SiliconFlowModelConfig
from maimai_drawpic_pkg.src.maimai_drawpic.domain.models.siliconflow_profiles import siliconflow_capability_error
from maimai_drawpic_pkg.src.maimai_drawpic.infrastructure.providers.siliconflow import SiliconFlowImage


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+"
    "A8AAQUBAScY42YAAAAASUVORK5CYII="
)
SENSE = "sensenova/SenseNova-U1.6-8B-MoT"


def test_siliconflow_new_defaults_and_explicit_old_configuration() -> None:
    draw, edit = SiliconFlowModelConfig().models
    assert draw == "Kwai-Kolors/Kolors" and edit == "Qwen/Qwen-Image-Edit-2509"
    assert not siliconflow_capability_error(draw, "draw")
    assert not siliconflow_capability_error(edit, "edit_image")
    assert siliconflow_capability_error(edit, "draw")
    assert siliconflow_capability_error("Qwen/Qwen-Image", "edit_image")
    retired = "stabilityai/stable-diffusion-3-5-large"
    assert SiliconFlowModelConfig(models=[retired]).models == [retired]
    assert "下线" in siliconflow_capability_error(retired, "draw")
    assert "下线" in siliconflow_capability_error("Pro/black-forest-labs/FLUX.1-schnell", "edit_image")
    assert "下线" in siliconflow_capability_error("deepseek-ai/Janus-Pro-7B", "draw")
    assert not siliconflow_capability_error("custom/deepseek-ai/Janus-Pro-7B", "draw")


def test_siliconflow_sensenova_uses_ordered_images_and_protects_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = []

    async def post(url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        assert url.endswith("/v1/images/generations")
        sent.append(payload)
        return {"images": [{"b64_json": base64.b64encode(PNG).decode("ascii")}]}

    old = {"image", "image2", "image3", "images", "n", "output_format", "cfg", "guidance_scale"}
    provider = SiliconFlowImage(
        api_key="fixture", model_size_overrides={SENSE: "2048x2048"},
        extra_parameters={key: "unexpected" for key in old},
    )
    monkeypatch.setattr(provider, "_post_json", post)
    assert asyncio.run(provider.generate_images("景色", SENSE)) == [PNG]
    assert not old.intersection(sent[0])
    pictures = [PNG + bytes([n]) for n in range(4)]
    assert asyncio.run(provider.edit_images("合照", SENSE, pictures)) == [PNG]
    assert not (old - {"images"}).intersection(sent[1])
    assert sent[1]["images"] == [
        {"url": "data:image/png;base64," + base64.b64encode(image).decode("ascii")} for image in pictures
    ]
    with pytest.raises(ValueError, match="最多支持 4"):
        asyncio.run(provider.edit_images("合照", SENSE, pictures + [PNG]))
    assert len(sent) == 2


@pytest.mark.parametrize(("model", "options"), [
    ("Kwai-Kolors/Kolors", {"seed": 10_000_000_000}),
    ("Kwai-Kolors/Kolors", {"num_inference_steps": 101}),
    ("Kwai-Kolors/Kolors", {"image_size": "2K"}),
    ("OpenMOSS-Team/MOSS-Image", {"image_size": "2048x2048"}),
    (SENSE, {"image_size": "512x512"}),
])
def test_siliconflow_parameter_limits(model: str, options: Dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="硅基流动"):
        SiliconFlowImage(api_key="fixture", **options)._build_payload("景色", model, 1)


def test_siliconflow_size_uses_ascii_separator() -> None:
    provider = SiliconFlowImage(api_key="fixture", image_size="1024×1024")
    assert provider._build_payload("海边", "Kwai-Kolors/Kolors", 1)["image_size"] == "1024x1024"
    with pytest.raises(ValueError, match="8192"):
        provider._build_payload("海边", "Kwai-Kolors/Kolors", 1, "8193*512")
