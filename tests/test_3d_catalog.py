"""Catálogo `3d`, validación de `models.toml`, filtrado por CUDA/plataforma y deduplicación."""

import copy
import tomllib

import pytest

from imagehearth_mcp.engine import config
from imagehearth_mcp.provisioner import (
    ProvisionError,
    detect,
    manifest,
    models,
    selection,
)
from imagehearth_mcp.provisioner.install_manifest import InstallManifest


def raw_manifest():
    with config.data_path("models.toml").open("rb") as handle:
        return tomllib.load(handle)


def make_detection(system, index, vendor="nvidia", vram=24564):
    gpu_list = [] if vendor is None else [detect.Gpu(vendor, f"{vendor}-gpu", "580.1", vram)]
    machine_arch = "arm64" if system == "darwin" else "x86_64"
    platform = detect.TorchPlatform(index, 1 if index.startswith("cu") else 2, True)
    return detect.Detection(
        system=system,
        machine=machine_arch,
        gpus=gpu_list,
        disk_free_bytes=500 * 10**9,
        platform=platform,
    )


def test_six_3d_models_and_metadata_in_catalog():
    loaded = manifest.load()
    names = loaded.models_with("3d")
    assert set(names) == {"triposr", "sf3d", "triposg", "hi3dgen", "trellis-2", "pixal3d"}

    expected_cuda = {
        "triposr": False,
        "sf3d": False,
        "triposg": False,
        "hi3dgen": True,
        "trellis-2": True,
        "pixal3d": True,
    }
    expected_types = {
        "triposr": "basic_texture",
        "sf3d": "pbr",
        "triposg": "geometry_only",
        "hi3dgen": "geometry_only",
        "trellis-2": "pbr",
        "pixal3d": "pbr",
    }

    for name in names:
        entry = loaded.catalog[name]
        assert entry.capabilities == ("3d",)
        assert entry.requires_cuda is expected_cuda[name]
        assert entry.output_type == expected_types[name]
        assert entry.formats == ("glb", "obj", "fbx")
        assert entry.max_references == (4 if name == "trellis-2" else 1)
        assert entry.multiview is (name == "trellis-2")

    assert loaded.licenses[loaded.catalog["pixal3d"].license].commercial is False
    assert "NON-COMMERCIAL" in loaded.catalog["pixal3d"].license_notice
    assert loaded.catalog["sf3d"].license == "sai-community"
    assert "Stability AI Community License" in loaded.catalog["sf3d"].license_notice


def test_recommended_3d_picks_by_vram_and_hardware():
    loaded = manifest.load()
    cuda_det = make_detection("linux", "cu130", "nvidia", 24564)
    rocm_det = make_detection("linux", "rocm7.2", "amd", 24564)

    assert str(loaded.recommended_pick("3d", 8192, cuda_det)) == "sf3d:fp16"
    assert str(loaded.recommended_pick("3d", 16384, cuda_det)) == "trellis-2:int8"
    assert str(loaded.recommended_pick("3d", 24564, cuda_det)) == "trellis-2:bf16"
    # On non-CUDA hardware, trellis-2 is filtered out and recommendation falls back to sf3d.
    assert str(loaded.recommended_pick("3d", 24564, rocm_det)) == "sf3d:fp16"


@pytest.mark.parametrize(
    ("mutator", "match"),
    [
        (
            lambda v: v["catalog"]["sf3d"].update({"output_type": "shaded"}),
            "output_type",
        ),
        (
            lambda v: v["catalog"]["sf3d"].pop("max_references"),
            "max_references",
        ),
        (
            lambda v: v["catalog"]["sf3d"].update({"max_references": 0}),
            "max_references",
        ),
        (
            lambda v: v["catalog"]["sf3d"].update({"max_references": True}),
            "max_references",
        ),
        (
            lambda v: v["catalog"]["sf3d"].update({"formats": ["glb", "stl"]}),
            "formats",
        ),
        (
            lambda v: v["catalog"]["sf3d"].update({"formats": ["glb", "glb"]}),
            "formats",
        ),
        (
            lambda v: v["catalog"]["sf3d"].update({"requires_cuda": "yes"}),
            "requires_cuda",
        ),
        (
            lambda v: (
                v["catalog"]["sf3d"].update({"capabilities": ["3d", "high"]}),
                v["catalog"]["sf3d"]["options"][0]["workflow"].update({"high": "sdxl_base"}),
            ),
            "cannot share 2D capabilities",
        ),
        (
            lambda v: v["catalog"]["sdxl"].update({"output_type": "pbr"}),
            "only apply to 3d",
        ),
        (
            lambda v: v["catalog"]["pixal3d"].pop("license_notice"),
            "license_notice",
        ),
        (
            lambda v: v["catalog"]["pixal3d"].update({"license_notice": "   "}),
            "license_notice",
        ),
        (
            lambda v: v["catalog"]["sf3d"]["options"][0]["loaders"].update({"unet": "missing_w"}),
            "unknown loader weight",
        ),
        (
            lambda v: v["catalog"]["sf3d"]["options"][0].update({"nodes": ["missing-node"]}),
            "missing-node",
        ),
        (
            lambda v: v["catalog"]["sf3d"].update({"license": "missing-license"}),
            "unknown license",
        ),
    ],
)
def test_manifest_rejects_invalid_3d_catalog_entries(mutator, match):
    values = copy.deepcopy(raw_manifest())
    mutator(values)

    with pytest.raises(ProvisionError, match=match):
        manifest.parse(values)


def test_manifest_rejects_missing_3d_workflow_template():
    values = copy.deepcopy(raw_manifest())
    values["catalog"]["sf3d"]["options"][0]["workflow"] = {"3d": "nonexistent_3d_template"}
    parsed = manifest.parse(values)

    with pytest.raises(ProvisionError, match="nonexistent_3d_template"):
        manifest._check_workflow_files(parsed)


@pytest.mark.parametrize(
    ("system", "index", "vendor", "expected"),
    [
        ("linux", "cu130", "nvidia", ["triposr", "sf3d", "triposg", "hi3dgen", "trellis-2", "pixal3d"]),
        ("windows", "cu126", "nvidia", ["triposr", "sf3d", "triposg", "hi3dgen", "trellis-2", "pixal3d"]),
        ("linux", "rocm7.2", "amd", ["triposr", "sf3d", "triposg"]),
        ("windows", "rocm-win-gfx1100", "amd", ["triposr", "sf3d", "triposg"]),
        ("linux", "xpu", "intel", ["triposr", "sf3d", "triposg"]),
        ("linux", "cpu", None, ["triposr", "sf3d", "triposg"]),
        ("darwin", "metal", "apple", []),
    ],
)
def test_cuda_and_platform_filtering(system, index, vendor, expected):
    loaded = manifest.load()
    detection = make_detection(system, index, vendor)
    assert loaded.models_with("3d", detection=detection) == expected
    described = [item["name"] for item in loaded.describe_catalog("3d", 24564, detection=detection)]
    assert described == expected

    if not index.startswith("cu") and system != "darwin":
        with pytest.raises(ProvisionError, match="NVIDIA GPU with CUDA"):
            loaded.parse_pick("3d", "trellis-2", detection=detection)

    if system == "darwin":
        with pytest.raises(ProvisionError, match="not supported on macOS"):
            loaded.parse_pick("3d", "sf3d", detection=detection)


def test_shared_weights_deduplicated_and_preserved_on_set_changes(tmp_path):
    loaded = manifest.load()
    models_dir = tmp_path / "models"
    records = InstallManifest(tmp_path / "install.json")

    both = manifest.ModelSet(
        {"3d": (manifest.Pick("trellis-2", "int8"), manifest.Pick("pixal3d", "int8"))},
        {"3d": "trellis-2"},
    )
    resolved_both = loaded.build_set(manifest.ONLY_3D_PROFILE, both)
    weight_names = [item.name for item in resolved_both.models]

    for shared in ("birefnet", "dino_v3_L_naf", "trellis_2_shape_vae", "trellis_2_texture_vae"):
        assert weight_names.count(shared) == 1

    assert "moge_2_vitl_normal" in weight_names

    # Simulate all weights claimed first and then written on disk.
    for item in resolved_both.models:
        target = models_dir / item.dest
        records.claim("model", target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"w")

    # Drop pixal3d while keeping trellis-2: shared DINOv3, BiRefNet and VAEs MUST stay.
    only_trellis = manifest.ModelSet(
        {"3d": (manifest.Pick("trellis-2", "int8"),)},
        {"3d": "trellis-2"},
    )
    resolved_trellis = loaded.build_set(manifest.ONLY_3D_PROFILE, only_trellis)
    change_drop_pixal = selection.plan_set_change(
        loaded, records, models_dir, both, only_trellis, resolved_trellis
    )
    deleted_names = {item.model.name for item in change_drop_pixal.delete}
    assert deleted_names == {"pixal3d_int8", "moge_2_vitl_normal"}

    # Switch from trellis-2 to sf3d: DINOv3 and TRELLIS VAEs are deleted, BiRefNet stays!
    only_sf3d = manifest.ModelSet(
        {"3d": (manifest.Pick("sf3d", "fp16"),)},
        {"3d": "sf3d"},
    )
    resolved_sf3d = loaded.build_set(manifest.ONLY_3D_PROFILE, only_sf3d)
    change_to_sf3d = selection.plan_set_change(
        loaded,
        records,
        models_dir,
        only_trellis,
        only_sf3d,
        resolved_sf3d,
    )
    deleted_from_trellis = {item.model.name for item in change_to_sf3d.delete}
    assert deleted_from_trellis == {
        "trellis_2_int8",
        "dino_v3_L_naf",
        "trellis_2_shape_vae",
        "trellis_2_texture_vae",
    }
    assert "birefnet" not in deleted_from_trellis
    assert [item.model.name for item in models.inspect(resolved_sf3d.models, models_dir) if item.state == models.MISSING] == ["sf3d"]
