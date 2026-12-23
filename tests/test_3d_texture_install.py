"""Fase 18: catálogo, deduplicación de SDXL + LoRAs e instalador de texturizado 3D (`--3d-texture`)."""

import argparse
import copy
import dataclasses
import json
import tomllib
from types import SimpleNamespace

import pytest

from imagehearth_mcp import cli
from imagehearth_mcp.engine import catalog as engine_catalog
from imagehearth_mcp.engine import config
from imagehearth_mcp.provisioner import (
    ProvisionError,
    agent_setup,
    detect,
    doctor,
    maintenance,
    manifest,
    models,
    move,
    selection,
    smoke,
)
from imagehearth_mcp.provisioner import setup as setup_command
from imagehearth_mcp.provisioner.install_manifest import InstallManifest
from tests.harness import glb_bytes
from tests.test_catalog import mac  # noqa: F401
from tests.test_provisioner import (  # noqa: F401
    collect_checks,
    fake_download,
    machine,
    press,
    setup_args,
    torch_ok,
    update_args,
)
from tests.test_quality_model import idle  # noqa: F401

DOWN = "\x1b[B"


def raw_manifest():
    with config.data_path("models.toml").open("rb") as handle:
        return tomllib.load(handle)


def on_disk(box, name):
    records = InstallManifest.load(config.INSTALL_MANIFEST)
    loaded = manifest.load()
    item = loaded.models.get(name) or loaded.loras[name]
    return models.resolve_dir(records, box.data / "comfyui") / item.dest


def present_weights(box):
    loaded = manifest.load()
    return {name for name in loaded.models if on_disk(box, name).exists()}


def present_loras(box):
    loaded = manifest.load()
    return {name for name in loaded.loras if on_disk(box, name).exists()}


def rocm_detection():
    gpu = detect.Gpu("amd", "AMD Radeon RX 7900 XTX", "", 24576)
    return detect.Detection(
        "linux",
        "x86_64",
        gpus=[gpu],
        disk_free_bytes=500 * 10**9,
        platform=detect.TorchPlatform("rocm7.2", 2, True),
    )


@pytest.fixture(autouse=True)
def fast_nodes(monkeypatch):
    monkeypatch.setattr(
        setup_command.comfyui,
        "install_custom_node",
        lambda pin, directory, records, allowed=True, **kwargs: (
            (
                records.claim("custom_node", directory / "custom_nodes" / pin.folder),
                (directory / "custom_nodes" / pin.folder).mkdir(parents=True, exist_ok=True),
                (directory / "custom_nodes" / pin.folder / setup_command.comfyui.NODE_PIN_FILE).write_text(
                    pin.sha256, encoding="utf-8"
                ),
            )
            and True
        )
        if allowed
        else False,
    )


def test_manifest_declares_mvadapter_weights_and_shared_sdxl_dependencies():
    loaded = manifest.load()
    tex = loaded.texture_3d
    assert tex is not None
    assert tex.name == "mv-adapter"
    assert tex.license == "apache-2"
    assert tex.requires_cuda is False
    assert tex.min_vram_mib == 8000
    assert tex.guides == ("text", "image")
    assert tex.formats == ("glb", "obj", "fbx")
    assert tex.supports_loras is True
    assert tex.workflows == {"text": "mvadapter_t2mv_sdxl", "image": "mvadapter_i2mv_sdxl"}

    weight_names = {w.name for w in loaded.texture_3d_weights()}
    assert weight_names == {
        "mvadapter_t2mv_sdxl",
        "mvadapter_i2mv_sdxl",
        "sdxl_base",
        "sdxl_offset_lora",
    }
    adapter_only = {w.name for w in loaded.texture_3d_adapter_weights()}
    assert adapter_only == {"mvadapter_t2mv_sdxl", "mvadapter_i2mv_sdxl"}

    for w_name in ("mvadapter_t2mv_sdxl", "mvadapter_i2mv_sdxl"):
        entry = loaded.models[w_name]
        assert entry.repo == "huanngzh/mv-adapter"
        assert entry.license == "apache-2"
        assert "sdxl_base" in entry.requires

    info = loaded.describe_texture_3d(24564)
    assert info["commercial_use"] is True
    assert info["adapter_bytes"] < info["total_bytes"]
    assert {lic.key for lic in info["licenses"]} == {"apache-2", "openrail-pp"}

    for tier in (8, 16, 24, 32):
        measure = tex.measure(tier)
        assert measure is not None and measure.seconds > 0 and measure.vram_mib > 0


@pytest.mark.parametrize(
    ("mutator", "match"),
    [
        (lambda v: v["texture_3d"].update({"license": "missing"}), "unknown license"),
        (lambda v: v["texture_3d"].update({"requires_cuda": "no"}), "requires_cuda"),
        (lambda v: v["texture_3d"].update({"min_vram_mib": 0}), "min_vram_mib"),
        (lambda v: v["texture_3d"].update({"models": []}), "models cannot be empty"),
        (
            lambda v: (
                v["models"][-1].update({"requires": []}),
                v["models"][-2].update({"requires": []}),
            ),
            "must require shared sdxl_base",
        ),
        (lambda v: v["texture_3d"].update({"workflows": {"text": "only_one"}}), "workflows"),
        (
            lambda v: v["texture_3d"]["loaders"].update({"checkpoint": "nonexistent_weight"}),
            "unknown loader weight",
        ),
        (lambda v: v["texture_3d"].update({"formats": ["glb", "stl"]}), "formats"),
        (lambda v: v["texture_3d"].update({"guides": ["text"]}), "guides"),
        (lambda v: v["texture_3d"].update({"supports_loras": "yes"}), "supports_loras"),
    ],
)
def test_manifest_rejects_invalid_texture_3d_definitions(mutator, match):
    values = copy.deepcopy(raw_manifest())
    mutator(values)

    with pytest.raises(ProvisionError, match=match):
        manifest.parse(values)


def test_manifest_rejects_missing_texture_3d_workflow_file():
    values = copy.deepcopy(raw_manifest())
    values["texture_3d"]["workflows"]["text"] = "nonexistent_mvadapter_template"
    parsed = manifest.parse(values)

    with pytest.raises(ProvisionError, match="nonexistent_mvadapter_template"):
        manifest._check_workflow_files(parsed)


def test_cli_parses_mutually_exclusive_3d_texture_flags():
    parser = cli._build_parser()
    assert parser.parse_args(["setup"]).texture_3d is None
    assert parser.parse_args(["setup", "--3d-texture"]).texture_3d is True
    assert parser.parse_args(["setup", "--no-3d-texture"]).texture_3d is False

    with pytest.raises(SystemExit):
        parser.parse_args(["setup", "--3d-texture", "--no-3d-texture"])


def test_sdxl_and_lora_deduplication_across_quality_and_3d_texture_lifecycle(machine):
    # 1. Start with quality = sdxl + pixel-art LoRA.
    assert (
        setup_command.run(
            setup_args(profile="quality", quality_model="sdxl", loras="pixel-art")
        )
        == 0
    )
    assert {"sdxl_turbo", "sdxl_base", "sdxl_offset_lora"} <= present_weights(machine)
    assert present_loras(machine) == {"pixel-art"}
    machine.downloads.clear()

    # 2. Enable --3d-texture: ONLY MV-Adapter weights are downloaded (SDXL 1.0 reused!).
    assert setup_command.run(setup_args(profile="quality", quality_model="sdxl", texture_3d=True)) == 0
    assert set(machine.downloads) == {"mvadapter_t2mv_sdxl", "mvadapter_i2mv_sdxl"}
    records = InstallManifest.load(config.INSTALL_MANIFEST)
    assert records.texture_3d is True
    assert engine_catalog.installed_texture_3d() is not None
    machine.downloads.clear()

    # 3. Switch quality from sdxl to flux-schnell while texture_3d stays True:
    # sdxl_base, sdxl_offset_lora and pixel-art LoRA MUST be preserved!
    assert (
        setup_command.run(
            setup_args(profile="quality", quality_models="flux-schnell", yes=True)
        )
        == 0
    )
    assert {"sdxl_base", "sdxl_offset_lora", "mvadapter_t2mv_sdxl", "mvadapter_i2mv_sdxl"} <= present_weights(
        machine
    )
    assert present_loras(machine) == {"pixel-art"}
    machine.downloads.clear()

    # 4. Switch quality back to sdxl (no download!) and then disable --no-3d-texture:
    # MV-Adapter weights are deleted, while sdxl_base, sdxl_offset_lora and pixel-art stay!
    assert (
        setup_command.run(
            setup_args(profile="quality", quality_models="sdxl", yes=True)
        )
        == 0
    )
    assert "sdxl_base" not in machine.downloads
    assert (
        setup_command.run(
            setup_args(profile="quality", quality_models="sdxl", texture_3d=False, yes=True)
        )
        == 0
    )
    assert "mvadapter_t2mv_sdxl" not in present_weights(machine)
    assert "mvadapter_i2mv_sdxl" not in present_weights(machine)
    assert {"sdxl_base", "sdxl_offset_lora"} <= present_weights(machine)
    assert present_loras(machine) == {"pixel-art"}

    # 5. Re-enable --3d-texture, drop sdxl from quality (-> flux-schnell), then disable
    # --no-3d-texture: now BOTH consumers of SDXL 1.0 are gone -> sdxl_base, offset LoRA,
    # MV-Adapter weights and pixel-art LoRA are all cleaned up!
    assert setup_command.run(setup_args(profile="quality", quality_models="sdxl", texture_3d=True)) == 0
    assert (
        setup_command.run(
            setup_args(profile="quality", quality_models="flux-schnell", yes=True)
        )
        == 0
    )
    assert (
        setup_command.run(
            setup_args(
                profile="quality",
                quality_models="flux-schnell",
                texture_3d=False,
                yes=True,
            )
        )
        == 0
    )
    assert not (
        {"sdxl_base", "sdxl_offset_lora", "mvadapter_t2mv_sdxl", "mvadapter_i2mv_sdxl"}
        & present_weights(machine)
    )
    assert present_loras(machine) == set()


def test_loras_work_with_only_3d_and_fast_when_3d_texture_enabled(machine, monkeypatch):
    # Without --3d-texture, --only-3d + --loras fails cleanly before downloading anything.
    with pytest.raises(ProvisionError, match=r"only work with the SDXL 1\.0"):
        setup_command.run(
            setup_args(profile=None, only_3d=True, models_3d="triposg", loras="pixel-art")
        )

    assert machine.downloads == []

    # Texture-only install (--only-3d --3d-models none --3d-texture --loras pixel-art,3d-render)
    # including smoke test check!
    glb_file = machine.tmp / "smoke_tex.glb"
    glb_file.write_bytes(glb_bytes())
    smoke_calls = []
    real_run_smoke = smoke.run_smoke

    monkeypatch.setattr(
        setup_command.smoke,
        "run_smoke",
        lambda: real_run_smoke(
            run=lambda cmd, **kw: (
                smoke_calls.append(cmd)
                or SimpleNamespace(returncode=0, stdout=f"{glb_file}\n", stderr="")
            )
        ),
    )

    assert (
        setup_command.run(
            setup_args(
                profile=None,
                only_3d=True,
                models_3d="none",
                texture_3d=True,
                loras="pixel-art,3d-render",
                skip_smoke_test=False,
            )
        )
        == 0
    )
    assert smoke_calls
    records = InstallManifest.load(config.INSTALL_MANIFEST)
    assert records.profile == "3d"
    assert records.models == {}
    assert records.texture_3d is True
    assert {
        "sdxl_base",
        "sdxl_offset_lora",
        "mvadapter_t2mv_sdxl",
        "mvadapter_i2mv_sdxl",
    } == present_weights(machine)
    assert present_loras(machine) == {"pixel-art", "3d-render"}

    # Also works on `--profile fast --3d-texture --loras clay-animation`.
    assert (
        setup_command.run(
            setup_args(
                profile="fast",
                fast_models="sdxl-turbo",
                texture_3d=True,
                loras="clay-animation",
            )
        )
        == 0
    )
    assert present_loras(machine) == {"clay-animation"}


def test_interactive_3d_texture_step_shows_net_size_loras_and_back_navigation(
    machine, monkeypatch, capsys
):
    # --only-3d interactive:
    # 1. Folder (1)
    # 2. 3D models: unmark default trellis-2 (DOWN*4 + space), mark triposg (UP*2 -> let's use
    #    --only-3d with default trellis-2? Or pick triposg on fast profile!).
    # Let's test on `profile="fast", fast_models="sdxl-turbo"`:
    # Step 1: Folder (1)
    # Step 2: 3D models -> mark triposg (DOWN*2 + space + Enter)
    # Step 3: 3D mesh texturing -> pick Yes (2)
    # Step 4: Style LoRAs for SDXL 1.0 -> mark pixel-art (space + Enter), then at Review press 0
    #         back to LoRAs, 0 back to 3D texturing, pick No (1) -> LoRA dropped, goes straight
    #         to Review! Press 0 back to 3D texturing, pick Yes (2), mark pixel-art (space + Enter),
    #         accept Review (1)!
    pick_triposg = DOWN * 2 + " \r"
    press(
        monkeypatch,
        "1" + pick_triposg + "2" + " \r" + "0" + "0" + "1" + "0" + "2" + " \r" + "1",
    )

    assert (
        setup_command.run(
            setup_args(
                profile="fast",
                fast_models="sdxl-turbo",
                accept_licenses=False,
                non_interactive=False,
            )
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "3D mesh texturing with SDXL 1.0 + MV-Adapter" in out
    assert "includes shared SDXL 1.0" in out
    assert "Style LoRAs for SDXL 1.0" in out
    records = InstallManifest.load(config.INSTALL_MANIFEST)
    assert records.texture_3d is True
    assert records.models["3d"] == [{"model": "triposg", "precision": "fp16"}]
    assert present_loras(machine) == {"pixel-art"}


def test_interactive_3d_texture_notes_reused_sdxl_and_ctrl_c_writes_nothing(
    machine, monkeypatch, capsys
):
    # When quality_model="sdxl" is chosen, 3D texturing menu notes "(reuses SDXL 1.0)",
    # and Ctrl+C at review writes nothing on disk!
    pick_triposg = DOWN * 2 + " \r"
    # Folder (1), LoRAs after high (\r), 3D models (triposg), 3D texturing Yes (2), Ctrl+C.
    press(monkeypatch, "1" + "\r" + pick_triposg + "2" + "\x03")

    with pytest.raises(KeyboardInterrupt):
        setup_command.run(
            setup_args(
                profile="quality",
                fast_models="sdxl-turbo",
                quality_model="sdxl",
                accept_licenses=False,
                non_interactive=False,
            )
        )

    out = capsys.readouterr().out
    assert "reuses SDXL 1.0" in out
    assert machine.downloads == []
    assert not config.INSTALL_MANIFEST.exists()


def test_hardware_filtering_for_requires_cuda_and_macos(machine, monkeypatch):
    # Simulate requires_cuda = True on texture_3d and non-CUDA (ROCm) hardware.
    real_manifest = manifest.load()
    cuda_only_manifest = dataclasses.replace(
        real_manifest,
        texture_3d=dataclasses.replace(real_manifest.texture_3d, requires_cuda=True),
    )
    machine.detection = rocm_detection()
    monkeypatch.setattr(manifest, "load", lambda: cuda_only_manifest)
    monkeypatch.setattr(agent_setup.detect, "detect", lambda **k: rocm_detection())
    monkeypatch.setattr(agent_setup.sys, "platform", "linux")

    st = agent_setup.status()
    assert st["texture_3d"]["supported"] is False
    assert "CUDA" in st["texture_3d"]["unsupported_reason"]

    with pytest.raises(ProvisionError, match="NVIDIA GPU with CUDA"):
        setup_command.run(setup_args(profile="fast", texture_3d=True))

    with pytest.raises(ValueError, match="NVIDIA GPU with CUDA"):
        agent_setup.start("fast", True, texture_3d=True)

    assert machine.downloads == []


def test_agent_setup_doctor_update_move_and_uninstall_cover_3d_texture(machine, monkeypatch):
    # Check setup_status and setup_start with only_3d=True, texture_3d=True and loras.
    spawn_calls = []
    monkeypatch.setattr(
        agent_setup,
        "_spawn",
        lambda *a: spawn_calls.append(a) or SimpleNamespace(pid=5150),
    )
    monkeypatch.setattr(agent_setup.processes, "create_time", lambda pid: 1.0)

    started = agent_setup.start(
        "3d",
        True,
        only_3d=True,
        models_3d=["triposg"],
        texture_3d=True,
        loras=["pixel-art"],
    )
    assert started["state"] == "running"
    assert started["texture_3d"] is True
    assert started["loras"] == ["pixel-art"]
    parsed_sub = agent_setup._args(*spawn_calls[-1])
    assert parsed_sub.only_3d is True
    assert parsed_sub.texture_3d is True
    assert parsed_sub.loras == "pixel-art"
    config.SETUP_JOB_FILE.unlink(missing_ok=True)

    # Perform real simulated install and verify doctor, update, move, and uninstall.
    assert (
        setup_command.run(
            setup_args(
                profile=None,
                only_3d=True,
                models_3d="triposg",
                texture_3d=True,
                loras="pixel-art",
            )
        )
        == 0
    )

    st = agent_setup.status()
    assert st["texture_3d"]["installed"] is True
    assert st["installed_models"]["3d_texture"] is True

    checks = collect_checks(verify_hashes=True)
    assert checks["models"].status == doctor.OK
    assert checks["models"].details["texture_3d"] == {"enabled": True, "installed": True}
    assert checks["quality_model"].status == doctor.OK
    assert checks["quality_model"].details["texture_3d"]["name"] == "mv-adapter"
    report_json = doctor.to_json(list(checks.values()))
    assert report_json["ok"] is True

    # Update keeps everything intact.
    machine.downloads.clear()
    assert maintenance.update(update_args()) == 0
    assert machine.downloads == []

    # Relocate installation via `update --move-to`.
    new_root = machine.tmp / "relocated"
    assert move.relocate(argparse.Namespace(move_to=str(new_root), yes=True, non_interactive=True)) == 0
    relocated_records = InstallManifest.load(config.INSTALL_MANIFEST)
    assert relocated_records.texture_3d is True
    assert (new_root / "comfyui" / "models" / "diffusion_models" / "mvadapter_tg2mv_sdxl.safetensors").is_file()

    # Uninstall removes everything cleanly.
    assert (
        maintenance.uninstall(
            argparse.Namespace(yes=True, remove_models=True, keep_models=False)
        )
        == 0
    )
    assert not config.INSTALL_MANIFEST.exists()


def test_old_schema_1_record_without_texture_3d_key_defaults_to_false(tmp_path):
    rec_path = tmp_path / "install.json"
    rec_path.write_text(
        json.dumps(
            {
                "schema": 1,
                "mode": "managed",
                "comfy_dir": str(tmp_path / "comfyui"),
                "models_dir": str(tmp_path / "comfyui" / "models"),
                "profile": "fast",
                "models": {"fast": [{"model": "sdxl-turbo", "precision": "fp16"}]},
                "defaults": {"fast": "sdxl-turbo"},
                "entries": [],
            }
        ),
        encoding="utf-8",
    )
    loaded_rec = InstallManifest.load(rec_path)
    assert loaded_rec.texture_3d is False
    mset = selection.installed_set(manifest.load(), loaded_rec, tmp_path / "comfyui" / "models")
    assert mset.texture_3d is False


def test_smoke_main_routes_only_3d_with_texture_3d_without_demanding_fast_2d(monkeypatch, capsys):
    import imagehearth_mcp.engine.image_router as img_router
    import imagehearth_mcp.engine.mesh_router as m_router

    calls = []
    monkeypatch.setattr(img_router, "create_image", lambda *a, **kw: calls.append(("2d", kw)) or "/out.png")
    monkeypatch.setattr(m_router, "create_3d", lambda *a, **kw: calls.append(("3d", kw)) or "/out.glb")

    # Case 1: --only-3d --3d-models triposg --3d-texture (fast=[], high=[sdxl], 3d=[triposg])
    monkeypatch.setattr(
        engine_catalog,
        "installed_models",
        lambda cap=None: ["triposg"] if cap == "3d" else (["sdxl"] if cap == "high" else []),
    )
    monkeypatch.setattr(engine_catalog, "installed_texture_3d", object)
    smoke.main()
    assert calls[-1][0] == "3d" and "image_paths" in calls[-1][1]

    # Case 2: --only-3d --3d-models none --3d-texture (fast=[], high=[sdxl], 3d=[])
    monkeypatch.setattr(
        engine_catalog,
        "installed_models",
        lambda cap=None: ["sdxl"] if cap == "high" else [],
    )
    smoke.main()
    assert calls[-1][0] == "3d" and "mesh_path" in calls[-1][1]
    assert capsys.readouterr().out.count("/out.glb") == 2
