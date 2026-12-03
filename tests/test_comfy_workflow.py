import json
from pathlib import Path

import pytest

from ai_diffusion.backend.comfy_workflow import ComfyObjectInfo, ComfyWorkflow
from ai_diffusion.backend.resources import Arch
from ai_diffusion.image import Extent


@pytest.fixture(scope="module")
def object_info() -> dict:
    path = Path(__file__).parent / "data" / "object_info.json"
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture()
def info(object_info: dict) -> ComfyObjectInfo:
    return ComfyObjectInfo(object_info)


def test_contains_and_bool(info: ComfyObjectInfo):
    # sanity: has nodes and truthy
    assert info
    assert "GrowMask" in info
    assert "DoesNotExist" not in info

    # empty info is falsy and contains nothing
    empty = ComfyObjectInfo({})
    assert not empty
    assert ("GrowMask" in empty) is False


def test_inputs_required_and_merged(info: ComfyObjectInfo):
    # Required-only node
    req = info.inputs("GrowMask", "required")
    assert req is not None
    assert set(req.keys()) == {"mask", "expand", "tapered_corners"}

    # Merged (required + optional). The sample has no optional keys, so merged == required
    merged = info.inputs("GrowMask")
    assert merged == req

    # Node with no inputs
    assert info.inputs("ETN_KritaCanvas", "required") is None
    merged_canvas = info.inputs("ETN_KritaCanvas")
    assert isinstance(merged_canvas, dict) and merged_canvas == {}


def test_params_defaults_for_various_types(info: ComfyObjectInfo):
    # GrowMask: INT and BOOLEAN provide defaults
    params = info.params("GrowMask", "required")
    assert params == {"expand": 0, "mask": None, "tapered_corners": True}

    # ETN_KritaOutput: legacy combo (list of values + default dict), picks default
    params_krita_out = info.params("ETN_KritaOutput", "required")
    assert params_krita_out == {"format": "PNG", "images": None}

    # UpscaleModelLoader: COMBO v3 picks first from options
    params_upscale = info.params("UpscaleModelLoader", "required")
    assert params_upscale == {"model_name": "4x_NMKD-Superscale-SP_178000_G.pth"}


def test_options_for_combo_types(info: ComfyObjectInfo):
    # COMBO v3
    opts_model = info.options("UpscaleModelLoader", "model_name")
    assert isinstance(opts_model, list) and len(opts_model) >= 1
    assert opts_model[:3] == [
        "4x_NMKD-Superscale-SP_178000_G.pth",
        "OmniSR_X2_DIV2K.safetensors",
        "OmniSR_X3_DIV2K.safetensors",
    ]

    # Legacy list combo
    opts_format = info.options("ETN_KritaOutput", "format")
    assert opts_format == ["PNG", "JPEG"]

    # Non-existent node/param -> empty list
    assert info.options("DoesNotExist", "foo") == []
    assert info.options("UpscaleModelLoader", "does_not_exist") == []


def _only_node_inputs(w: ComfyWorkflow) -> dict:
    assert len(w.root) == 1
    key = next(iter(w.root))
    return w.root[key]["inputs"]


def test_defaults_integral(info: ComfyObjectInfo):
    w = ComfyWorkflow(node_defs=info)
    # Provide only the non-defaultable required input (mask); omit defaults
    w.add("GrowMask", output_count=1, mask="m")
    inputs = _only_node_inputs(w)
    assert inputs["mask"] == "m"
    assert inputs["expand"] == 0
    assert inputs["tapered_corners"] is True
    assert set(inputs.keys()) == {"mask", "expand", "tapered_corners"}


def test_defaults_combo_v3(info: ComfyObjectInfo):
    w = ComfyWorkflow(node_defs=info)
    # Omit model_name entirely; should use first option from object info
    w.add("UpscaleModelLoader", output_count=1)
    inputs = _only_node_inputs(w)
    assert inputs == {"model_name": "4x_NMKD-Superscale-SP_178000_G.pth"}


def test_defaults_legacy_combo(info: ComfyObjectInfo):
    w = ComfyWorkflow(node_defs=info)
    # Provide required images; omit format to pick default "PNG"
    w.add("ETN_KritaOutput", output_count=1, images="img")
    inputs = _only_node_inputs(w)
    assert inputs["images"] == "img"
    assert inputs["format"] == "PNG"
    assert set(inputs.keys()) == {"images", "format"}


def test_model_attention_backend():
    w = ComfyWorkflow()
    out = w.model_attention_backend("mock_model", "comfy kitchen attention")  # type: ignore
    assert w.node(out.node).type == "ModelAttentionBackend"
    assert w.node(out.node).inputs == {
        "model": "mock_model",
        "attention": "comfy kitchen attention",
    }


def test_moss_empty_latent():
    w = ComfyWorkflow()
    out = w.empty_latent_image(Extent(1024, 768), Arch.moss)
    assert w.node(out.node).type == "EmptyFlux2LatentImage"
    assert w.node(out.node).inputs == {"width": 1024, "height": 768, "batch_size": 1}


def test_fibo2_empty_latent():
    w = ComfyWorkflow()
    out = w.empty_latent_image(Extent(1024, 768), Arch.fibo2)
    assert w.node(out.node).type == "EmptyFlux2LatentImage"
    assert w.node(out.node).inputs == {"width": 1024, "height": 768, "batch_size": 1}


def test_text_generate():
    w = ComfyWorkflow()
    out = w.text_generate("mock_clip", "cat")  # type: ignore
    assert w.node(out.node).type == "TextGenerate"
    assert w.node(out.node).inputs["clip"] == "mock_clip"
    assert w.node(out.node).inputs["prompt"] == "cat"
    assert w.node(out.node).inputs["max_length"] == 256
    assert w.node(out.node).inputs["sampling_mode"] == "off"
    out2 = w.text_generate("mock_clip", "cat")  # type: ignore
    assert out.node == out2.node


def test_moss_lora_model_only():
    from ai_diffusion.backend import workflow
    from ai_diffusion.backend.api import CheckpointInput, LoraInput
    from ai_diffusion.backend.client import CheckpointInfo, ClientModels
    from ai_diffusion.backend.resources import ResourceKind, resource_id
    from ai_diffusion.files import FileFormat

    w = ComfyWorkflow()
    models = ClientModels()
    models.checkpoints = {
        "MOSS": CheckpointInfo("moss.safetensors", Arch.moss, FileFormat.diffusion)
    }
    models.resources = {
        resource_id(ResourceKind.text_encoder, Arch.all, "qwen_35_9b"): "qwen3.5.safetensors",
        resource_id(ResourceKind.vae, Arch.moss, "default"): "flux2-vae.safetensors",
    }
    checkpoint = CheckpointInput("MOSS", Arch.moss, loras=[LoraInput("test_lora.safetensors", 0.7)])
    _model, _clip, _vae = workflow.load_checkpoint_with_lora(w, checkpoint, models)
    nodes = {n["class_type"]: n["inputs"] for n in w.root.values()}
    assert "LoraLoaderModelOnly" in nodes
    assert "LoraLoader" not in nodes
    assert nodes["LoraLoaderModelOnly"]["lora_name"] == "test_lora.safetensors"
    assert nodes["LoraLoaderModelOnly"]["strength_model"] == 0.7
    assert "SkipLayerGuidanceDiTSimple" in nodes
    assert nodes["SkipLayerGuidanceDiTSimple"]["single_layers"] == "22"


def test_custom_text_encoder():
    from ai_diffusion.backend import workflow
    from ai_diffusion.backend.api import CheckpointInput
    from ai_diffusion.backend.client import CheckpointInfo, ClientModels
    from ai_diffusion.backend.resources import ResourceKind, resource_id
    from ai_diffusion.files import FileFormat

    w = ComfyWorkflow()
    models = ClientModels()
    models.checkpoints = {
        "MOSS": CheckpointInfo("moss.safetensors", Arch.moss, FileFormat.diffusion)
    }
    models.resources = {
        resource_id(ResourceKind.text_encoder, Arch.all, "qwen_35_9b"): "qwen3.5.safetensors",
        resource_id(ResourceKind.vae, Arch.moss, "default"): "flux2-vae.safetensors",
    }
    checkpoint = CheckpointInput("MOSS", Arch.moss, text_encoder="my_custom_te.safetensors")
    _model, _clip, _vae = workflow.load_checkpoint_with_lora(w, checkpoint, models)
    nodes = {n["class_type"]: n["inputs"] for n in w.root.values()}
    assert "CLIPLoader" in nodes
    assert nodes["CLIPLoader"]["clip_name"] == "my_custom_te.safetensors"
    assert nodes["CLIPLoader"]["type"] == "moss_image"


def test_collect_lora_triggers_empty():
    from ai_diffusion.backend import workflow
    from ai_diffusion.backend.api import LoraInput
    from ai_diffusion.files import File, FileCollection, FileFormat, FileLibrary, FileSource

    loras = FileCollection()
    loras.update(
        [
            File("a.safetensors", "a", FileFormat.lora, FileSource.remote),
            File("b.safetensors", "b", FileFormat.lora, FileSource.remote, metadata={"lora_triggers": "   "}),
            File("c.safetensors", "c", FileFormat.lora, FileSource.remote, metadata={"lora_triggers": "tag1"}),
        ],
        FileSource.remote,
    )
    files = FileLibrary(FileCollection(), loras)
    assert workflow._collect_lora_triggers([LoraInput("a.safetensors", 1.0), LoraInput("b.safetensors", 1.0)], files) == ""
    assert workflow._collect_lora_triggers([LoraInput("a.safetensors", 1.0), LoraInput("c.safetensors", 1.0)], files) == " tag1"
