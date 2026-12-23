"""Instalación `3d`: paso opcional interactivo, `--only-3d`, `--3d-models`, licencias y mantenimiento."""

import argparse
import inspect
import json
from types import SimpleNamespace

import pytest

from imagehearth_mcp import cli, server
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
    smoke,
)
from imagehearth_mcp.provisioner import setup as setup_command
from imagehearth_mcp.provisioner.install_manifest import InstallManifest
from tests.harness import glb_bytes
from tests.test_catalog import mac  # noqa: F401
from tests.test_provisioner import (  # noqa: F401
    fake_download,
    machine,
    press,
    setup_args,
    torch_ok,
)
from tests.test_quality_model import idle  # noqa: F401

DOWN = "\x1b[B"


def on_disk(box, name):
    records = InstallManifest.load(config.INSTALL_MANIFEST)
    return models.resolve_dir(records, box.data / "comfyui") / manifest.load().models[name].dest


def present(box):
    return {name for name in manifest.load().models if on_disk(box, name).exists()}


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
    nodes = []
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
                nodes.append((pin.name, kwargs.get("torch"))),
            )
            and True
        )
        if allowed
        else False,
    )
    return nodes


def test_cli_parses_only_3d_and_3d_models():
    parser = cli._build_parser()
    parsed = parser.parse_args(["setup", "--only-3d", "--3d-models", "sf3d,trellis-2:int8"])
    assert parsed.only_3d is True
    assert parsed.models_3d == "sf3d,trellis-2:int8"


def test_only_3d_fresh_install_downloads_no_2d_models_and_runs_3d_smoke(
    machine, monkeypatch, fast_nodes
):
    glb_file = machine.tmp / "smoke_out.glb"
    glb_file.write_bytes(glb_bytes())
    smoke_calls = []

    real_run_smoke = smoke.run_smoke

    def fake_run(cmd, **kwargs):
        smoke_calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout=f"{glb_file}\n", stderr="")

    monkeypatch.setattr(
        setup_command.smoke,
        "run_smoke",
        lambda: real_run_smoke(run=fake_run),
    )

    assert (
        setup_command.run(
            setup_args(
                profile=None,
                only_3d=True,
                models_3d="hi3dgen",
                skip_smoke_test=False,
            )
        )
        == 0
    )

    assert smoke_calls
    records = InstallManifest.load(config.INSTALL_MANIFEST)
    assert records.profile == "3d"
    assert records.models == {"3d": [{"model": "hi3dgen", "precision": "fp16"}]}
    assert records.defaults == {"3d": "hi3dgen"}
    assert "sdxl_turbo" not in present(machine)
    assert "birefnet" in present(machine) and "dinov2_reg" in present(machine)
    # Hi3DGen passes torch pin so mslk resolves from PyTorch wheel index.
    assert any(name == "comfyui-hi3dgen" and torch_pin is not None for name, torch_pin in fast_nodes)


def test_only_3d_on_existing_2d_install_preserves_2d_models(machine):
    assert setup_command.run(setup_args(profile="quality", quality_model="sdxl")) == 0
    before_2d = present(machine)

    assert (
        setup_command.run(
            setup_args(profile=None, only_3d=True, models_3d="sf3d", yes=True)
        )
        == 0
    )
    records = InstallManifest.load(config.INSTALL_MANIFEST)
    assert records.profile == "quality"
    assert before_2d < present(machine)
    assert {"sf3d", "birefnet"} <= present(machine)
    assert records.models["high"] == [{"model": "sdxl", "precision": "fp16"}]
    assert records.models["3d"] == [{"model": "sf3d", "precision": "fp16"}]


def test_models_3d_none_removes_only_3d_models_and_keeps_2d(machine):
    assert (
        setup_command.run(
            setup_args(profile="fast", fast_models="sdxl-turbo", models_3d="sf3d")
        )
        == 0
    )
    assert {"sdxl_turbo", "sf3d", "birefnet"} <= present(machine)

    with pytest.raises(ProvisionError, match="--yes"):
        setup_command.run(
            setup_args(profile="fast", fast_models="sdxl-turbo", models_3d="none", yes=False)
        )

    assert (
        setup_command.run(
            setup_args(profile="fast", fast_models="sdxl-turbo", models_3d="none", yes=True)
        )
        == 0
    )
    assert present(machine) == {"sdxl_turbo"}
    records = InstallManifest.load(config.INSTALL_MANIFEST)
    assert "3d" not in records.models


def test_only_3d_rejects_conflicting_2d_flags_and_none(machine):
    with pytest.raises(ProvisionError, match="cannot be combined with --profile"):
        setup_command.run(setup_args(profile="fast", only_3d=True, models_3d="sf3d"))

    with pytest.raises(ProvisionError, match="cannot be combined"):
        setup_command.run(
            setup_args(profile=None, only_3d=True, models_3d="sf3d", fast_models="sdxl-turbo")
        )

    with pytest.raises(ProvisionError, match="needs at least one 3d model"):
        setup_command.run(setup_args(profile=None, only_3d=True, models_3d="none"))


def test_interactive_3d_step_multi_select_precision_default_and_back(
    machine, monkeypatch, capsys
):
    # Catalog 3d order on CUDA: 1.triposr, 2.sf3d, 3.triposg, 4.hi3dgen, 5.trellis-2, 6.pixal3d.
    # Folder (1), mark sf3d (DOWN + space) and trellis-2 (DOWN*3 + space + Enter),
    # trellis-2 precision int8 (2), default 3D model trellis-2 (2), skip 3D texturing (1),
    # back from review (0) to 3D texturing, back (0) to default, pick sf3d (1),
    # skip 3D texturing (1), accept review (1).
    pick_3d = DOWN + " " + DOWN * 3 + " " + "\r"
    press(monkeypatch, "1" + pick_3d + "2" + "2" + "1" + "0" + "0" + "1" + "1" + "1")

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
    output = capsys.readouterr().out
    assert "3D models (optional" in output
    assert "TRELLIS.2 precision:" in output
    assert "Default 3D model" in output
    records = InstallManifest.load(config.INSTALL_MANIFEST)
    assert records.models["3d"] == [
        {"model": "sf3d", "precision": "fp16"},
        {"model": "trellis-2", "precision": "int8"},
    ]
    assert records.defaults["3d"] == "sf3d"


def test_interactive_only_3d_premarks_recommended_and_requires_one(
    machine, monkeypatch, capsys
):
    # On 24 GB CUDA, trellis-2 (5th option) is pre-marked!
    # Unmark trellis-2 (DOWN*4 + space + Enter) -> told "Choose at least one model."
    # Then press Enter (re-seeded with recommended trellis-2), Enter for bf16,
    # Enter to skip 3D texturing, 1 to accept.
    press(monkeypatch, "1" + DOWN * 4 + " \r" + "\r" + "\r" + "\r" + "1")

    assert (
        setup_command.run(
            setup_args(
                profile=None,
                only_3d=True,
                accept_licenses=False,
                non_interactive=False,
            )
        )
        == 0
    )
    output = capsys.readouterr().out
    assert "Choose at least one model." in output
    records = InstallManifest.load(config.INSTALL_MANIFEST)
    assert records.models == {"3d": [{"model": "trellis-2", "precision": "bf16"}]}


def test_non_cuda_hides_cuda_models_and_rejects_explicit_cuda_request(
    machine, monkeypatch, capsys
):
    machine.detection = rocm_detection()
    monkeypatch.setattr(agent_setup.detect, "detect", lambda **k: rocm_detection())
    monkeypatch.setattr(agent_setup.sys, "platform", "linux")

    st = agent_setup.status()
    offered = [item["name"] for item in st["models"]["3d"]]
    assert offered == ["triposr", "sf3d", "triposg"]
    incompatible = {item["name"] for item in st["incompatible_3d_models"]}
    assert incompatible == {"hi3dgen", "trellis-2", "pixal3d"}

    with pytest.raises(ProvisionError, match="NVIDIA GPU with CUDA"):
        setup_command.run(setup_args(profile=None, only_3d=True, models_3d="trellis-2"))

    assert machine.downloads == []

    with pytest.raises(ValueError, match="NVIDIA GPU with CUDA"):
        agent_setup.start("3d", True, models_3d=["pixal3d"], only_3d=True)


def test_macos_omits_3d_step_and_rejects_only_3d(mac, monkeypatch, capsys):
    with pytest.raises(ProvisionError, match="No 3D models in the catalog are compatible"):
        setup_command.run(
            setup_args(profile=None, only_3d=True, models_3d="sf3d", experimental=True)
        )

    assert mac.downloads == []

    # Interactive setup on macOS skips the 3D models step cleanly.
    press(monkeypatch, "1" + "1" + "1")
    assert (
        setup_command.run(
            setup_args(
                profile=None,
                experimental=True,
                accept_licenses=False,
                non_interactive=False,
            )
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "3D models" not in out


def test_pixal3d_and_sf3d_license_notices_surface_everywhere(machine, monkeypatch, capsys):
    with pytest.raises(ProvisionError, match="--accept-licenses"):
        setup_command.run(
            setup_args(
                profile=None,
                only_3d=True,
                models_3d="pixal3d:int8,sf3d",
                accept_licenses=False,
            )
        )

    summary_out = capsys.readouterr().out
    assert "NON-COMMERCIAL / RESEARCH ONLY" in summary_out
    assert "Stability AI Community License" in summary_out
    assert machine.downloads == []

    assert (
        setup_command.run(
            setup_args(
                profile=None,
                only_3d=True,
                models_3d="pixal3d:int8,sf3d",
                accept_licenses=True,
            )
        )
        == 0
    )

    monkeypatch.setattr(agent_setup.sys, "platform", "linux")
    st = agent_setup.status()
    by_name = {item["name"]: item for item in st["models"]["3d"]}
    assert by_name["pixal3d"]["commercial_use"] is False
    assert "NON-COMMERCIAL" in by_name["pixal3d"]["license_notice"]
    assert "Stability AI Community License" in by_name["sf3d"]["license_notice"]
    assert st["next_step"] == "Installed. Use create_3d."

    listed = server.list_workflows()
    models_3d = {item["model"]: item for item in listed if item.get("capability") == "3d"}
    assert models_3d["pixal3d"]["commercial_use"] is False
    assert "NON-COMMERCIAL" in models_3d["pixal3d"]["license_notice"]
    assert "Stability AI Community License" in models_3d["sf3d"]["license_notice"]

    records = InstallManifest.load(config.INSTALL_MANIFEST)
    q_check = doctor.check_quality_model(config, records, manifest.load())
    assert q_check.status == doctor.OK
    assert any("NON-COMMERCIAL" in item for item in q_check.details["license_notices"])
    assert "NON-COMMERCIAL" in q_check.message


def test_doctor_update_move_and_uninstall_for_3d(machine, monkeypatch, tmp_path):
    from tests.test_move import FakeRun, move, other_disk
    from tests.test_move import update as move_update

    assert (
        setup_command.run(
            setup_args(
                profile="fast",
                fast_models="sdxl-turbo",
                models_3d="sf3d,triposr",
            )
        )
        == 0
    )
    comfy = machine.data / "comfyui"
    (comfy / "comfy").mkdir(parents=True, exist_ok=True)

    checks = {
        c.layer: c
        for c in doctor.collect(
            session=SimpleNamespace(
                get=lambda *a, **k: (_ for _ in ()).throw(doctor.requests.ConnectionError())
            ),
            run=torch_ok,
            detection=machine.detection,
        )
    }
    assert checks["models"].status == doctor.OK
    assert checks["models"].details["profiles"]["3d"] is True
    assert checks["custom_nodes"].status == doctor.OK
    payload = doctor.to_json(list(checks.values()))
    assert payload["ok"] is True
    json.dumps(payload)

    # Delete shared BiRefNet weight -> doctor flags FAIL, update re-downloads only birefnet.
    on_disk(machine, "birefnet").unlink()
    machine.downloads.clear()
    bad_check = doctor.check_models(config, InstallManifest.load(config.INSTALL_MANIFEST), manifest.load(), False, "linux")
    assert bad_check.status == doctor.FAIL and "birefnet" in bad_check.details["problems"]

    assert maintenance.update(argparse.Namespace(accept_licenses=True, non_interactive=True)) == 0
    assert machine.downloads == ["birefnet"]

    # Move installation to another disk: 2D, 3D and shared weights all arrive.
    monkeypatch.setattr(config, "LOCK_FILE", machine.data / "engine.lock")
    monkeypatch.setattr(config, "STATE_FILE", machine.data / "state" / "session.json")
    monkeypatch.setattr(setup_command.comfyui, "find_uv", lambda which=None: "/bin/uv")
    machine.run = FakeRun()
    monkeypatch.setattr(move.subprocess, "run", machine.run)
    other_disk(monkeypatch)
    destination = tmp_path / "disk2" / "ImageHearth"
    assert move_update(destination) == 0

    moved_models = destination / "comfyui" / "models"
    for weight_key in ("sdxl_turbo", "sf3d", "triposr", "birefnet"):
        assert (moved_models / manifest.load().models[weight_key].dest).exists()

    # Put a foreign user file alongside BiRefNet and uninstall --remove-models.
    birefnet_folder = (moved_models / manifest.load().models["birefnet"].dest).parent
    foreign = birefnet_folder / "my_custom.safetensors"
    foreign.write_bytes(b"keep-me")
    monkeypatch.setattr(config, "COMFY_DIR", destination / "comfyui")
    assert (
        maintenance.uninstall(argparse.Namespace(yes=True, remove_models=True, keep_models=False))
        == 0
    )
    assert foreign.read_bytes() == b"keep-me"
    assert not (moved_models / manifest.load().models["sf3d"].dest).exists()


def test_v1_schema_1_backward_compatibility_and_create_image_signature(machine, monkeypatch):
    # Write a v1.0 schema=1 install.json with only 2D models (no "3d" key anywhere).
    setup_command.run(setup_args(profile="quality", quality_model="sdxl"))
    raw = json.loads(config.INSTALL_MANIFEST.read_text(encoding="utf-8"))
    assert raw["schema"] == 1
    assert "3d" not in raw["models"]
    machine.downloads.clear()

    records = InstallManifest.load(config.INSTALL_MANIFEST)
    m_check = doctor.check_models(config, records, manifest.load(), False, "linux")
    assert m_check.status == doctor.OK
    assert machine.downloads == []

    monkeypatch.setattr(agent_setup.sys, "platform", "linux")
    st = agent_setup.status()
    assert st["next_step"] == "Installed. Use create_image."
    assert [m["capability"] for m in engine_catalog.installed_models("3d")] == []

    params = list(inspect.signature(server.create_image).parameters)
    assert params == [
        "prompt",
        "mode",
        "quality",
        "image_paths",
        "workflow",
        "width",
        "height",
        "negative_prompt",
        "include_image",
        "style",
        "loras",
        "model",
        "ctx",
    ]
