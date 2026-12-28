# Installing ImageHearth (instructions for AI agents)

You are helping a user install ImageHearth, an MCP server that generates and edits 2D images and 3D models locally through ComfyUI. Installing downloads between 3 and well over 100 GB, depending on the models chosen. **Ask the user before anything that downloads, and never accept a license on their behalf.**

## 1. Check the requirements

- Linux or Windows 11 with an NVIDIA GPU. macOS is untested: don't install there unless the user runs setup themselves with `--experimental`.
- [uv](https://docs.astral.sh/uv/getting-started/installation/). If `uv --version` fails, ask before installing it.

## 2. Install the command

```bash
uv tool install --python 3.13 imagehearth-mcp==1.2.0
```

If `imagehearth-mcp` isn't found afterwards, use the path from `uv tool dir --bin`, or run `uv tool update-shell` and open a new terminal.

## 3. Connect this agent

```bash
imagehearth-mcp connect --list
imagehearth-mcp connect <client>
```

It makes a backup first and keeps the other entries (including Antigravity CLI with `agy`, Claude Code, Codex, Gemini CLI, opencode, Hermes and pi). If your client isn't listed, run `imagehearth-mcp connect --print claude-desktop` and adapt the snippet: see [docs/agents.md](https://github.com/RealHemoglobin/ImageHearth/blob/main/docs/agents.md). Ask the user to restart the agent if the new tools don't appear.

## 4. Choose with the user

Call the `setup_status` tool, or run `imagehearth-mcp setup --non-interactive` to see the profiles. Tell the user:

- The profiles that suit their GPU, and each download size (`fast`, `quality`, `full`, or `only_3d: true` with `profile: "3d"` if they only want 3D conversion from their own images without downloading 2D models).
- The models of each capability from `models` in `setup_status` (`fast`, `high` = quality, `edit` for `full`, and optional `3d`): for each model its precisions with download size, seconds measured for this GPU's level, license, commercial use, `license_notice` if present, whether it fits the GPU (`warning`) and which one is recommended. For `3d`, `setup_status` only offers models compatible with the detected hardware (CUDA-only models `trellis-2`, `pixal3d` and `hi3dgen` are offered only on NVIDIA CUDA systems; `incompatible_3d_models` explains any omitted ones), and lists `output_type` (`pbr`, `basic_texture`, `geometry_only`), `multiview`, `max_references` and `formats` (`glb`, `obj`, `fbx`). The user may pick **several** models per capability (or leave `3d` empty on a 2D profile); the first they name is the default. Tell them HiDream also downloads Meta's Llama 3.1 text encoder under its own license.
- If they choose any 3D models (or want to texture existing `.glb`/`.obj`/`.fbx` meshes with `mesh_path`), check `texture_3d` in `setup_status` and ask whether they also want **3D mesh texturing (`MV-Adapter` + SDXL 1.0)** (`texture_3d: true`). Tell them the **net download cost** shown by `setup_status`: if `sdxl` is already installed or chosen in `quality_models`, it only adds the MV-Adapter weights (~5.6 GB) and reuses SDXL 1.0 without re-downloading it; otherwise it includes SDXL 1.0 (~12.5 GB total). It enables painting untextured `triposg`/`hi3dgen` geometry, retexturing `sf3d`/`triposr`, and texturing local `mesh_path` files.
- If they choose SDXL 1.0 (`sdxl`) **or** enable 3D mesh texturing (`texture_3d: true`), ask whether they want style LoRAs (pixel art, anime, 3D render, clay...) and which: `loras` in `setup_status` lists each one with category, size and license. None is installed unless they ask. They work with SDXL 1.0 in `create_image`, in the 2D reference stage of `create_3d`, and in the MV-Adapter 3D texturing stage (`texture=True` or `mesh_path=...`, even on `only_3d: true` or `fast` profiles).
- The licenses of what will be downloaded, with their links and any `license_notice`. **Pixal3D (`pixal3d`), FLUX Dev and FLUX Kontext are strictly non-commercial** (always highlight Pixal3D's non-commercial / research-only restriction before installing it); **Stable Fast 3D (`sf3d`)** and **SDXL Turbo** use the Stability AI Community License (free commercial use below USD 1M annual revenue with registration); **MV-Adapter (`3d-texture`)** is Apache-2.0 paired with shared **SDXL 1.0** (CreativeML Open RAIL++-M, commercial use allowed with use restrictions); the other models (`trellis-2`, `triposg`, `triposr`, `hi3dgen`, Z-Image-Turbo, FLUX.2 Klein 4B, Chroma1-HD, Qwen-Image, Qwen-Image-Edit, HiDream, FLUX Schnell, SDXL 1.0) allow commercial use, some with conditions.
- Any existing ComfyUI found, which avoids downloading it again.
- Where to install: ComfyUI and the models take tens of GB. `setup_status` has `install_folder` with the usual folder (`default`, and the space free there) and the other disks found with their free space. Ask whether they want another one; don't choose it for them.

Wait for a clear answer naming the profile, the models of each capability, the LoRAs if any and the folder (or "the usual one") and accepting the licenses.

## 5. Install

Call `setup_start` with that `profile` (use `profile: "3d"` and `only_3d: true` for a 3D-only installation), the lists the user chose (`fast_models`, `quality_models`, `edit_models`, `models_3d`, each a list of `name` or `name:precision`; omit one to leave that capability as it is, or pass `models_3d: ["none"]` to remove installed 3D models), `texture_3d` (`true` to enable SDXL 1.0 + MV-Adapter 3D texturing, `false` to remove it, or omit to keep its current state), `loras` (a list of names, or `["all"]`) only if they chose some, and `accept_licenses: true`. Pass `install_dir` (an absolute path) only if the user chose another folder: it is checked first and refused with the reason if there is no space, no permission or the file system can't hold the models; tell the user and ask for another. Pass `existing_comfyui` only if the user chose to reuse one (it can't be combined with `install_dir`). On an existing installation a list fixes the set of that capability: the models not listed are deleted after the new ones are verified, so include the ones to keep. It returns at once and continues if you disconnect. Check `setup_status` from time to time: `installation.state` becomes `finished` or `failed`, and `installation.log_tail` shows the latest output. If it is `interrupted`, call `setup_start` again and it continues where it stopped.

Without the tools, run this instead, after the user's answer:

```bash
# 2D profile (with optional 3D models and optional 3D texturing):
imagehearth-mcp setup --profile <profile> [--fast-models <name[:precision],...>] [--quality-models <name[:precision],...>] [--edit-models <name[:precision],...>] [--3d-models <name[:precision],...|none>] [--3d-texture|--no-3d-texture] --accept-licenses --non-interactive --managed [--loras <names|all>] [--install-dir <folder>]

# 3D-only installation (no 2D models downloaded; optional --3d-texture + --loras):
imagehearth-mcp setup --only-3d --3d-models <name[:precision],...> [--3d-texture] [--loras <names|all>] --accept-licenses --non-interactive --managed [--install-dir <folder>]
```

## 6. Verify

Call `create_image` with a short prompt (or `create_3d` on a 3D installation) and tell the user every returned path. `list_workflows` shows the installed 2D and 3D models; pass one by name in `create_image(model=...)` or `create_3d(model=...)`. If something fails, run `imagehearth-mcp doctor` and report what it says. Common problems are in [docs/troubleshooting.md](https://github.com/RealHemoglobin/ImageHearth/blob/main/docs/troubleshooting.md).
