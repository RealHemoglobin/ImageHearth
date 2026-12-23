"""Subcomando `doctor`: comprueba cada capa y dice cómo arreglar lo que falle."""

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from importlib.metadata import PackageNotFoundError, version

import requests

from imagehearth_mcp.provisioner import migrations
from imagehearth_mcp.provisioner.migrations import REPORT_SCHEMA

OK = "ok"
WARN = "warn"
FAIL = "fail"
SKIP = "skip"
TORCH_TIMEOUT = 120
# Salida estable de --json: estas capas, siempre y en este orden.
LAYERS = (
    "package",
    "config",
    "path",
    "comfyui",
    "environment",
    "node",
    "custom_nodes",
    "models",
    "quality_model",
    "gpu",
    "port",
    "ollama",
    "memory",
    "agents",
)
RERUN_SETUP = "Run `imagehearth-mcp setup`."


@dataclass
class Check:
    layer: str
    status: str
    message: str
    fix: str = ""
    details: dict = field(default_factory=dict)


def check_package():
    from imagehearth_mcp.provisioner import ProvisionError, manifest

    try:
        package_version = version("imagehearth-mcp")
        catalog = manifest.load()
    except (PackageNotFoundError, ProvisionError) as error:
        return (
            Check(
                "package",
                FAIL,
                str(error),
                "Reinstall with `uv tool install --force imagehearth-mcp`.",
            ),
            None,
        )

    return Check("package", OK, f"imagehearth-mcp {package_version}"), catalog


def tool_bin_dir(run=subprocess.run):
    """Directory where uv puts the command, or None if uv can't say."""
    try:
        result = run(
            ["uv", "tool", "dir", "--bin"], capture_output=True, text=True, timeout=15
        )
    except (OSError, subprocess.SubprocessError):
        return None

    return result.stdout.strip() or None if result.returncode == 0 else None


def path_fix_command(bin_dir, system=sys.platform, shell=None):
    """The exact command that puts `bin_dir` in the PATH of new terminals."""
    if system == "win32":
        return (
            "[Environment]::SetEnvironmentVariable('Path', "
            f"\"$([Environment]::GetEnvironmentVariable('Path', 'User'));{bin_dir}\", 'User')"
        )

    name = os.path.basename(shell or os.environ.get("SHELL", ""))

    if name == "fish":
        return f'fish_add_path "{bin_dir}"'

    rc = "~/.zshenv" if name == "zsh" else "~/.profile"
    return f"echo 'export PATH=\"{bin_dir}:$PATH\"' >> {rc}"


def check_path(run=subprocess.run, which=shutil.which, system=sys.platform):
    """The command must be found by name from a new terminal, not only by absolute path."""
    found = which("imagehearth-mcp")

    if found:
        return Check("path", OK, f"imagehearth-mcp is in the PATH ({found}).")

    bin_dir = tool_bin_dir(run)

    if bin_dir is None:
        return Check(
            "path",
            WARN,
            "imagehearth-mcp is not in the PATH.",
            "Run `uv tool update-shell` and open a new terminal.",
        )

    return Check(
        "path",
        WARN,
        f"imagehearth-mcp is not in the PATH; {bin_dir} is missing. Agents are unaffected: "
        "they use the absolute path.",
        f"Run `uv tool update-shell` and open a new terminal, or: {path_fix_command(bin_dir, system)}",
        details={"bin_dir": bin_dir},
    )


def check_config():
    from imagehearth_mcp.engine.errors import ConfigError

    try:
        from imagehearth_mcp.engine import config
    except ConfigError as error:
        return (
            Check("config", FAIL, str(error), "Fix the value named in the message."),
            None,
        )

    return (
        Check(
            "config",
            OK,
            f"Using {config.CONFIG_FILE}. Batch limit: {config.BATCH_LIMIT} "
            f"({config.BATCH_LIMIT_SOURCE}).",
            details={
                "batch_limit": config.BATCH_LIMIT,
                "batch_limit_source": config.BATCH_LIMIT_SOURCE,
            },
        ),
        config,
    )


def pending_move(config):
    """El traslado a medias (`move.json`) como {destination, source}, o None si no hay."""
    path = getattr(config, "MOVE_STATE", None)

    if path is None or not path.exists():
        return None

    try:
        values = json.loads(path.read_text(encoding="utf-8"))
        return {"destination": values["destination"], "source": values["source"]}
    except (OSError, ValueError, KeyError, TypeError):
        return {"destination": None, "source": None}


def _move_fix(move, records, config):
    if move["destination"] is None:
        return f"{config.MOVE_STATE} is unreadable: delete it if no move is under way."

    current = records.install_dir or str(config.COMFY_DIR.parent)
    return (
        f"Run `imagehearth-mcp update --move-to {move['destination']}` to finish the move, "
        f"or `imagehearth-mcp update --move-to {current}` to cancel it."
    )


def folder_details(config, records):
    """Dónde está instalado, en qué sistema de archivos y cuánto espacio queda."""
    from imagehearth_mcp.provisioner import locations, models

    comfy_dir = config.COMFY_DIR
    drive = locations.mount_of(comfy_dir)

    try:
        free = locations.free_bytes(comfy_dir)
    except OSError:
        free = None

    return {
        "install_dir": records.install_dir or str(comfy_dir.parent),
        "models_dir": str(models.resolve_dir(records, comfy_dir)),
        "filesystem": (drive.fstype or None) if drive else None,
        "free_bytes": free,
    }


def check_comfyui(config, records):
    from imagehearth_mcp.provisioner.detect import is_comfy_dir

    move = pending_move(config)
    desktop = (config.COMFY_DIR / "custom_nodes").is_dir() and not (
        config.COMFY_DIR / "main.py"
    ).exists()

    if is_comfy_dir(config.COMFY_DIR) or desktop:
        details = {
            "path": str(config.COMFY_DIR),
            "mode": records.mode,
            "pinned_version": records.comfyui_version,
            **folder_details(config, records),
            "move_pending": move,
        }
        free = details["free_bytes"]
        message = (
            f"Found in {config.COMFY_DIR}. Install folder {details['install_dir']}, models "
            f"{details['models_dir']}, {details['filesystem'] or 'unknown file system'}, "
            + (f"{free / 1e9:.1f} GB free." if free is not None else "free space unknown.")
        )

        if move is None:
            return Check("comfyui", OK, message, details=details)

        return Check(
            "comfyui",
            WARN,
            f"{message} A move to {move['destination'] or 'another folder'} was interrupted.",
            _move_fix(move, records, config),
            details,
        )

    return Check(
        "comfyui",
        FAIL,
        f"ComfyUI not found in {config.COMFY_DIR}."
        + (" A move to another folder was interrupted." if move else ""),
        _move_fix(move, records, config) if move else RERUN_SETUP,
        {"move_pending": move} if move else {},
    )


def check_environment(config, run, system=sys.platform):
    from imagehearth_mcp.platform import paths

    python = paths.find_venv_python(config.COMFY_DIR)

    if not python.exists():
        if not (config.COMFY_DIR / "main.py").exists():
            return Check(
                "environment", SKIP, "No Python environment to check (ComfyUI Desktop?)."
            )

        return Check(
            "environment", FAIL, f"Python not found: {python}", RERUN_SETUP
        )

    code = (
        "import torch; print(torch.__version__, torch.cuda.is_available(), "
        "torch.backends.mps.is_available())"
    )

    try:
        result = run(
            [str(python), "-c", code],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=TORCH_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return Check("environment", FAIL, f"Can't run {python}: {error}", RERUN_SETUP)

    if result.returncode != 0:
        return Check(
            "environment",
            FAIL,
            f"PyTorch can't be imported in {python}.",
            RERUN_SETUP,
        )

    torch_version, *flags = result.stdout.strip().split()
    details = {
        "torch": torch_version,
        "cuda_available": flags[:1] == ["True"],
        "mps_available": flags[1:2] == ["True"],
    }

    # Sin MPS, ComfyUI arranca igual en la CPU y cada imagen tarda minutos sin decir por qué.
    if system == "darwin" and not details["mps_available"]:
        return Check(
            "environment",
            WARN,
            f"PyTorch {torch_version} can't use the Mac's GPU (MPS): ComfyUI would run "
            "on the CPU, very slowly.",
            "It needs Apple Silicon and macOS 14 or newer. Update macOS and run "
            "`imagehearth-mcp setup --experimental` again.",
            details,
        )

    return Check("environment", OK, f"PyTorch {torch_version}", details=details)


def check_node(config, session):
    init = config.COMFY_DIR / "custom_nodes" / config.STATUS_NODE / "__init__.py"
    fix = "Run `imagehearth-mcp setup --install-node`, then restart ComfyUI."

    try:
        match = re.search(
            r"^VERSION = (\d+)", init.read_text(encoding="utf-8"), re.MULTILINE
        )
    except OSError:
        return Check("node", FAIL, f"The status node is missing: {init}", fix)

    installed = int(match.group(1)) if match else None

    if installed != config.STATUS_NODE_VERSION:
        return Check(
            "node",
            FAIL,
            f"The status node has version {installed}, and this package expects "
            f"{config.STATUS_NODE_VERSION}.",
            fix,
        )

    try:
        response = session.get(f"{config.COMFY_API}{config.STATUS_ROUTE}", timeout=3)
    except requests.RequestException:
        return Check("node", OK, f"Installed, version {installed}.")

    if response.status_code != 200:
        return Check(
            "node",
            WARN,
            "The node is installed, but the running ComfyUI has not loaded it.",
            "Restart ComfyUI.",
        )

    return Check("node", OK, f"Installed and loaded, version {installed}.")


def check_custom_nodes(config, records, catalog):
    """Nodos que pide el perfil instalado, como ComfyUI-GGUF en los perfiles mac-*."""
    from imagehearth_mcp.provisioner import comfyui, models, quality

    profile = quality.resolve_installed(
        catalog, records, models.resolve_dir(records, config.COMFY_DIR)
    )
    nodes = profile.nodes if profile else ()

    if not nodes:
        return Check("custom_nodes", SKIP, "The installed profile needs none.")

    missing = [
        node.folder
        for node in nodes
        if not (config.COMFY_DIR / "custom_nodes" / node.folder).is_dir()
    ]

    if missing:
        fix_flag = "--only-3d" if profile.name == "3d" else f"--profile {profile.name}"
        return Check(
            "custom_nodes",
            FAIL,
            f"Missing: {', '.join(missing)}.",
            f"Run `imagehearth-mcp setup {fix_flag} --install-node`.",
        )

    outdated = [
        node.folder
        for node in nodes
        if records.is_owned(config.COMFY_DIR / "custom_nodes" / node.folder)
        and not comfyui.custom_node_is_current(node, config.COMFY_DIR)
    ]

    if outdated:
        return Check(
            "custom_nodes",
            WARN,
            f"Not the pinned version: {', '.join(outdated)}.",
            "Run `imagehearth-mcp update`.",
        )

    return Check(
        "custom_nodes", OK, f"Installed: {', '.join(node.folder for node in nodes)}."
    )


def lora_state(records, catalog, models_dir, extra_paths, verify_hashes):
    """(installed names, problems by name) of the catalog LoRAs.

    A LoRA is a problem when setup registered its file and the file is missing or isn't the
    expected one. One that was never installed is simply not installed.
    """
    from imagehearth_mcp.provisioner import models

    installed = []
    problems = {}

    for item in models.inspect(list(catalog.loras.values()), models_dir, extra_paths):
        name = item.model.name
        registered = records.entry(models_dir / item.model.dest) is not None
        bad = item.state != models.PRESENT

        if not bad and verify_hashes:
            bad = models.sha256(item.path) != item.model.sha256

        if not bad:
            installed.append(name)
        elif registered or item.state == models.WRONG_SIZE:
            problems[name] = str(item.path)

    return installed, problems


def check_models(config, records, catalog, verify_hashes, system):
    from imagehearth_mcp.provisioner import ProvisionError, models, selection
    from imagehearth_mcp.provisioner.manifest import ONLY_3D_PROFILE, ModelSet

    models_dir = models.resolve_dir(records, config.COMFY_DIR)
    profiles = catalog.profiles_for(system)
    extra_paths = models.extra_search_paths(config.COMFY_DIR)
    expected = records.profile or next(iter(profiles), "fast")
    installed = selection.installed_set(catalog, records, models_dir)
    legacy = selection.is_legacy(catalog, records, models_dir)
    problems = {}
    complete = {}

    def _inspect_set(base, have):
        profile = catalog.build_set(base, have)

        if legacy:
            profile = selection.keep_realvisxl(catalog, profile)

        states = models.inspect(profile.models, models_dir, extra_paths)
        bad = [item for item in states if item.state != models.PRESENT]

        if verify_hashes:
            bad += [
                item
                for item in states
                if item.state == models.PRESENT
                and models.sha256(item.path) != item.model.sha256
            ]

        return bad

    for name, base in profiles.items():
        if installed is None:
            have = catalog.recommended_set(base, 0)
        else:
            # Only the capabilities this profile has, plus 3d on the active profile.
            caps = set(base.capabilities)

            if name == expected and installed.of("3d"):
                caps.add("3d")

            have = ModelSet(
                {cap: picks for cap, picks in installed.picks.items() if cap in caps},
                installed.defaults,
                texture_3d=bool(name == expected and installed.texture_3d),
            )

        try:
            bad = _inspect_set(base, have)
        except ProvisionError:
            complete[name] = False
            continue

        complete[name] = not bad

        if name == expected:
            problems = {item.model.name: str(item.path) for item in bad}

    if expected == ONLY_3D_PROFILE.name or (installed and (installed.of("3d") or installed.texture_3d)):
        have_3d = (
            ModelSet(
                {"3d": installed.of("3d")} if installed.of("3d") else {},
                installed.defaults,
                texture_3d=installed.texture_3d,
            )
            if installed and (installed.of("3d") or installed.texture_3d)
            else catalog.recommended_set(ONLY_3D_PROFILE, 0)
        )

        try:
            bad_3d = _inspect_set(ONLY_3D_PROFILE, have_3d)
            complete["3d"] = not bad_3d

            if expected == ONLY_3D_PROFILE.name:
                problems = {item.model.name: str(item.path) for item in bad_3d}
        except ProvisionError:
            complete["3d"] = False

    tex_complete = None

    if catalog.texture_3d is not None:
        tex_states = models.inspect(catalog.texture_3d_weights(), models_dir, extra_paths)
        tex_bad = [item for item in tex_states if item.state != models.PRESENT]

        if verify_hashes:
            tex_bad += [
                item
                for item in tex_states
                if item.state == models.PRESENT
                and models.sha256(item.path) != item.model.sha256
            ]

        tex_complete = not tex_bad

    loras, lora_problems = lora_state(records, catalog, models_dir, extra_paths, verify_hashes)
    details = {
        "models_dir": str(models_dir),
        "profile": expected,
        "profiles": complete,
        "loras": loras,
        "texture_3d": {
            "enabled": bool(installed and installed.texture_3d),
            "installed": bool(tex_complete),
        },
    }

    if lora_problems:
        details["lora_problems"] = lora_problems

    if problems:
        tex_flag = " --3d-texture" if installed and installed.texture_3d else ""
        fix_cmd = (
            f"Run `imagehearth-mcp setup --only-3d{tex_flag}`."
            if expected == ONLY_3D_PROFILE.name
            else f"Run `imagehearth-mcp setup --profile {expected}{tex_flag}`."
        )
        return Check(
            "models",
            FAIL,
            f"Profile {expected}: missing or damaged: {', '.join(problems)}.",
            fix_cmd,
            {**details, "problems": problems},
        )

    method = "SHA-256" if verify_hashes else "size"
    tex_text = (
        f" 3D texturing: {catalog.texture_3d.title}."
        if installed and installed.texture_3d and catalog.texture_3d is not None
        else ""
    )
    found = f" LoRAs: {', '.join(loras)}." if loras else ""

    if lora_problems:
        keep = ",".join(loras) or "none"
        return Check(
            "models",
            WARN,
            f"Profile {expected} complete (checked by {method}), but these LoRAs are "
            f"missing or damaged: {', '.join(lora_problems)}.{tex_text}{found}",
            f"Run `imagehearth-mcp setup --loras {','.join([*loras, *lora_problems])}` to "
            f"download them again, or `--loras {keep}` to drop them.",
            details,
        )

    return Check(
        "models",
        OK,
        f"Profile {expected} complete (checked by {method}).{tex_text}{found}",
        details=details,
    )


def check_quality_model(config, records, catalog):
    """The models installed per capability, the default quality model's license and legacy state."""
    from imagehearth_mcp.provisioner import models, quality, selection
    from imagehearth_mcp.provisioner.manifest import CAPABILITIES

    models_dir = models.resolve_dir(records, config.COMFY_DIR)
    installed = quality.current(catalog, records, models_dir)
    model_set = selection.installed_set(catalog, records, models_dir)
    listing = {}
    notices = []

    for capability in CAPABILITIES:
        picks = model_set.of(capability) if model_set else ()
        default = model_set.default(capability) if model_set else None
        items = []

        for pick in picks:
            entry = catalog.catalog.get(pick.model)
            item = {
                "model": pick.model,
                "precision": pick.precision,
                "default": pick == default,
            }

            if entry is not None:
                lic = catalog.licenses[entry.license]
                item["license"] = lic.name
                item["commercial_use"] = lic.commercial and all(
                    catalog.licenses[w.license].commercial
                    for o in entry.options
                    if o.precision == pick.precision
                    for w in catalog.expand(o.models)
                )

                if entry.license_notice:
                    item["license_notice"] = entry.license_notice
                    notice = f"{entry.title}: {entry.license_notice}"

                    if notice not in notices:
                        notices.append(notice)

            items.append(item)

        listing[capability] = items

    summary_parts = [
        f"{selection.CAPABILITY_LABELS[cap]}: "
        + ", ".join(
            f"{item['model']} {item['precision']}" + (" (default)" if item["default"] and len(items) > 1 else "")
            for item in items
        )
        + "."
        for cap, items in listing.items()
        if items
    ]
    tex_detail = None

    if model_set and model_set.texture_3d and catalog.texture_3d is not None:
        tex_mod = catalog.texture_3d
        tex_lics = [
            catalog.licenses[k].name
            for k in dict.fromkeys((tex_mod.license, *(w.license for w in catalog.texture_3d_weights())))
        ]
        tex_detail = {
            "name": tex_mod.name,
            "title": tex_mod.title,
            "precision": tex_mod.precision,
            "licenses": tex_lics,
            "commercial_use": True,
        }
        summary_parts.append(f"3D texturing: {tex_mod.name} {tex_mod.precision}.")

    summary = " ".join(summary_parts)
    notice_suffix = (" " + " ".join(notices)) if notices else ""
    extra_details = {"license_notices": notices} if notices else {}

    if tex_detail is not None:
        extra_details["texture_3d"] = tex_detail

    if installed is None:
        status = OK if (listing.get("3d") or tex_detail is not None) else SKIP
        return Check(
            "quality_model",
            status,
            "The installed profile has no quality model."
            + (f" {summary}" if summary else "")
            + notice_suffix,
            details={"models": listing, **extra_details},
        )

    default = model_set.default("high") if model_set else None
    name = default.model if default and not installed.legacy else installed.name
    model = catalog.quality_model(name) if name in catalog.quality_models else catalog.catalog[name]
    license = catalog.licenses[model.license]
    details = {
        "name": name,
        "title": model.title,
        "license": license.name,
        "commercial_use": license.commercial,
        "legacy": installed.legacy,
        "models": listing,
        **extra_details,
    }

    if installed.legacy:
        return Check(
            "quality_model",
            WARN,
            f"{quality.LEGACY} is no longer offered; it still generates. Moving to "
            f"{model.title} downloads it and deletes {quality.LEGACY}.{notice_suffix}",
            "Run `imagehearth-mcp setup --quality-models sdxl`.",
            details,
        )

    use = "commercial use allowed" if license.commercial else "non-commercial license"
    return Check(
        "quality_model",
        OK,
        f"{model.title} ({license.name}, {use}). {summary}{notice_suffix}".rstrip(),
        details=details,
    )


def check_gpu(detection):
    gpu = detection.primary_gpu
    platform = detection.platform
    details = {"index": platform.index, "tier": platform.tier}

    if detection.driver_missing:
        return Check(
            "gpu",
            FAIL,
            "An NVIDIA GPU is present but nvidia-smi does not work.",
            "Install the current driver from https://www.nvidia.com/drivers and reboot.",
            details,
        )

    if not platform.supported:
        return Check("gpu", WARN, platform.note, details=details)

    if platform.tier > 1:
        return Check("gpu", WARN, platform.note, details=details)

    return Check(
        "gpu",
        OK,
        f"{gpu.name}, {gpu.vram_mib} MiB, driver {gpu.driver}",
        details=details,
    )


def comfy_arguments(config, detection):
    """The memory arguments ComfyUI starts with here: chosen for the hardware, then comfy_args."""
    from imagehearth_mcp.engine import comfy_args

    gpu = detection.primary_gpu
    return comfy_args.effective((detection.system, gpu.vram_mib if gpu else 0, detection.ram_mib))


def check_port(config, session):
    from imagehearth_mcp.provisioner.preflight import port_is_open

    port = config.COMFY_PORT

    if not port_is_open(port):
        return Check("port", OK, f"Port {port} is free; ComfyUI starts on demand.")

    try:
        running = session.get(f"{config.COMFY_API}/system_stats", timeout=3).ok
    except requests.RequestException:
        running = False

    if running:
        return Check("port", OK, f"ComfyUI is running on port {port}.")

    return Check(
        "port",
        FAIL,
        f"Port {port} is in use by something that is not ComfyUI.",
        f"Close it, or set another comfy_port in {config.CONFIG_FILE}.",
    )


def check_ollama(config, session):
    if config.memory_mode() != "auto":
        return Check("ollama", SKIP, f"Not touched: memory_mode = {config.memory_mode()}.")

    try:
        running = session.get(f"{config.OLLAMA_API}/api/version", timeout=3).ok
    except requests.RequestException:
        running = False

    if running:
        return Check("ollama", OK, f"Running at {config.OLLAMA_API}.")

    return Check("ollama", SKIP, "Not running. It is optional.")


def check_memory():
    """Modo de memoria y servidores detectados; ninguno de ellos es obligatorio."""
    from imagehearth_mcp.engine import memory

    state = memory.describe()
    running = [name for name, item in state["servers"].items() if item["status"] == "running"]
    found = f" Servers responding: {', '.join(running) or 'none'}." if state["mode"] == "auto" else ""
    return Check("memory", OK, f"memory_mode = {state['mode']}.{found}", details=state)


def _entry_details(finding):
    return {
        "agent": finding.agent,
        "scope": finding.scope,
        "name": finding.name,
        "file": str(finding.file),
        "project": finding.project,
        "command": finding.command,
        "ours": finding.ours,
        "registered": finding.registered,
        "orphan": finding.orphan,
        "reason": finding.reason,
    }


def check_agents(records):
    """Entradas y skills de ImageHearth en los agentes. Solo lee."""
    from imagehearth_mcp.provisioner import agent_scan

    found = agent_scan.scan(records)
    ours = [f for f in found.entries if f.ours]
    orphans = [f for f in ours if f.orphan]
    skills = [s for s in found.skills if s.state != agent_scan.ABSENT]
    details = {
        "entries": [_entry_details(f) for f in found.entries],
        "skills": [
            {"agent": s.agent, "path": str(s.path), "name": s.name, "state": s.state}
            for s in skills
        ],
        "errors": [{"agent": a, "file": str(p), "error": m} for a, p, m in found.errors],
    }
    message = f"{len(ours)} ImageHearth entries and {len(skills)} skills in your agents."
    status = WARN if orphans or found.errors else OK
    fix = ""

    if orphans:
        agents = sorted({f.agent for f in orphans})
        fix = "; ".join(f"imagehearth-mcp connect --remove {agent}" for agent in agents)

    return Check("agents", status, message, fix, details)


def collect(verify_hashes=False, session=requests, run=subprocess.run, detection=None):
    """Una comprobación por capa; una capa que depende de otra rota queda en skip."""
    checks = {}
    package, catalog = check_package()
    checks["package"] = package
    configuration, config = check_config()
    checks["config"] = configuration
    checks["path"] = check_path(run)

    if config is not None:
        from imagehearth_mcp.provisioner import ProvisionError, detect
        from imagehearth_mcp.provisioner.install_manifest import InstallManifest

        try:
            records = InstallManifest.load(config.INSTALL_MANIFEST)
        except ProvisionError as error:
            checks["config"] = Check(
                "config", FAIL, str(error), "Move that file away and run setup again."
            )
            records = InstallManifest(config.INSTALL_MANIFEST)

        if records.needs_migration and checks["config"].status == OK:
            checks["config"].status = WARN
            checks["config"].message += (
                f" The install record is in an older format ({records.migrated_from}) and "
                "needs migrating."
            )
            checks["config"].fix = "Run `imagehearth-mcp update`."

        if records.exists and checks["config"].status != FAIL:
            checks["config"].details["install_record"] = {
                "schema": records.migrated_from or migrations.INSTALL_SCHEMA,
                "current_schema": migrations.INSTALL_SCHEMA,
                "needs_migration": records.needs_migration,
                "written_by": records.written_by,
            }

        checks["comfyui"] = check_comfyui(config, records)
        detection = detection or detect.detect(extra_paths=[config.COMFY_DIR])

        if checks["comfyui"].status != FAIL:
            checks["environment"] = check_environment(config, run, detection.system)
            checks["node"] = check_node(config, session)

        if checks["comfyui"].status != FAIL and catalog is not None:
            checks["custom_nodes"] = check_custom_nodes(config, records, catalog)
            checks["models"] = check_models(
                config, records, catalog, verify_hashes, detection.system
            )
            checks["quality_model"] = check_quality_model(config, records, catalog)

        checks["gpu"] = check_gpu(detection)
        checks["gpu"].details["comfy_args"] = comfy_arguments(config, detection)
        checks["port"] = check_port(config, session)
        checks["ollama"] = check_ollama(config, session)
        checks["memory"] = check_memory()
        checks["agents"] = check_agents(records)

    return [
        checks.get(layer) or Check(layer, SKIP, "Skipped: a layer it needs failed.")
        for layer in LAYERS
    ]


def to_json(checks):
    return {
        "schema": REPORT_SCHEMA,
        "ok": all(check.status != FAIL for check in checks),
        "checks": [asdict(check) for check in checks],
    }


def _agent_lines(check):
    if check.layer != "agents":
        return []

    lines = []

    for entry in check.details.get("entries", ()):
        command = " ".join(str(part) for part in entry["command"] or () if part) or "(none)"
        where = f"{entry['agent']} {entry['scope']}"
        if not entry["ours"]:
            kind = "not ImageHearth"
        else:
            kind = "registered" if entry["registered"] else "not registered"
            kind += ", ORPHAN" if entry["orphan"] else ""

        lines.append(f"{where}: {entry['name']} -> {command} [{kind}] ({entry['file']})")

    lines += [f"skill {s['agent']}: {s['name']} {s['state']} ({s['path']})" for s in check.details.get("skills", ())]
    lines += [f"could not read {e['file']}: {e['error']}" for e in check.details.get("errors", ())]
    return lines


def run(args):
    checks = collect(args.verify_hashes)

    if args.json:
        print(json.dumps(to_json(checks), indent=2))
    else:
        for check in checks:
            print(f"[{check.status.upper():4}] {check.layer:12} {check.message}")

            for line in _agent_lines(check):
                print(f"       {line}")

            if check.fix:
                print(f"       fix: {check.fix}")

    return 0 if to_json(checks)["ok"] else 1
