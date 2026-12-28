# Changelog

## 2026-12-28 (1.2.0)

- ImageHearth 1.2.0. A minor release: Antigravity CLI (`agy`) support. The pinned ComfyUI (`v0.49.0`) and the install record format don't change.
- Added `agy` (*Antigravity CLI*) to `connect`, `connect --detect`, `connect --print`, `connect --remove`, `uninstall` and `doctor`: registers the MCP server via `agy mcp add`/`remove` (with backup and verification on `~/.gemini/config/mcp_config.json`) and installs the ImageHearth skill in `~/.gemini/config/skills/imagehearth` (unless `--no-skill`).
- Kept `gemini` (*Gemini CLI*, `~/.gemini/settings.json`) unchanged so both clients can coexist independently.

## 2026-12-23 (1.1.0)

- ImageHearth 1.1.0. A minor release: 3D models. The pinned ComfyUI goes from 0.43.0 to 0.49.0; the install record format doesn't change. Stop your agent's generation and run `imagehearth-mcp update`.
- New `create_3d` tool: a `.glb`, `.obj` or `.fbx` from one image, from several views (TRELLIS.2) or from a prompt, which first renders a reference image with a quality model in the same GPU session.
- Six 3D models: TripoSR, Stable Fast 3D, TripoSG, Hi3DGen, TRELLIS.2 and Pixal3D. Pixal3D is for non-commercial and research use only. Hi3DGen, TRELLIS.2 and Pixal3D need an NVIDIA GPU. 3D isn't offered on macOS.
- Optional 3D texturing with SDXL 1.0 + MV-Adapter and SDXL style LoRAs (`--3d-texture`): paint a new mesh (`texture=True`) or an existing file (`mesh_path`), which is never modified.
- `setup` has `--3d-models`, `--only-3d`, `--3d-texture` and `--no-3d-texture`; `setup_status`, `setup_start`, `list_workflows`, `doctor`, `update` and `uninstall` cover them.
- `setup` stops the ComfyUI that ImageHearth started before updating it or its status node.
- With the models in their own folder (`--models-dir`), `setup` and `update` add the new model folders to the `extra_model_paths.yaml` that ImageHearth wrote, or show what to add to yours.
- With an older ComfyUI (`--attach`), the status node keeps working without its 3D nodes.
- Windows: Hi3DGen no longer fails with `DLL load failed while importing core_cc`; its node also installs NVIDIA's CUDA 12 runtime.

## 2026-12-13 (1.0.1)

- ImageHearth 1.0.1. A patch release: the pinned ComfyUI, the models and the install record format don't change.
- macOS: with `llama-server` running in `auto` mode, finding the process that listens on its port no longer fails with `AttributeError` without root.
- macOS: `doctor` warns when PyTorch can't use the Mac's GPU (MPS), since ComfyUI would run on the CPU. A smoke test that fails because of MPS is blamed on the GPU layer.
- Installing ComfyUI and custom nodes takes the top folder of the source archive, not whatever entry comes first.
- The interactive menu of `setup` no longer discards keys pressed before it was ready to read them.
- Docs: where `config.toml` is on macOS, and how to test on a Mac.

## 2026-11-17 (1.0.0)

- ImageHearth 1.0.0. Bumped the version everywhere (package, installers, `server.json` and docs) and removed the beta wording. The README support table has levels: 1 supported, 2 expected to work, 3 experimental or untested.
- Version policy in `docs/versioning.md`: semantic versioning, what each release pins, and what a patch, a minor and a major release may change. A change of the pinned ComfyUI or of the `install.json` format only comes in a minor or major release.
- Versioned migrations. `install.json` records the ImageHearth version that wrote it, and `update` migrates older formats in order, keeping the previous record as `install.json.bak-<format>`. An install record from a newer ImageHearth is refused without changes. `doctor` reports a record that needs migrating. A migration never downloads or deletes models.
- `update` shows, before acting, the ImageHearth version it comes from and goes to, the record format, the pinned ComfyUI before and after, and the models that change. It asks before applying them; `--yes` doesn't ask.
- Scheduled contract test: `scripts/contract_latest` (with `.sh` and `.ps1`) tests the latest ComfyUI release in a temporary folder, writes a dated log with the tested version and exits with 1 if a workflow would break. `docs/releasing.md` explains how to schedule it with the Windows Task Scheduler, cron or a systemd timer. `scripts/contract` shares its check.
- Security review (`docs/security-review.md`). Fixed: `install.sh` no longer takes the current directory for a clone of the repository when run with `curl | sh`; `connect` writes agent configuration files with private permissions from the start and keeps a symbolic link a link; an error message can't carry `HF_TOKEN`. Tests cover unsafe archive members for ComfyUI and its custom nodes.

## 2026-11-17

- Image generation runs as a background job. `create_image` waits up to 40 s (`IMAGEHEARTH_JOB_WAIT_SECONDS`) and returns the result or `RUNNING: image job <id>`, which tells the agent the image has not failed; the new `get_image_job` waits for it and `cancel_image_job` stops it. A client that cuts the call (several do at 60 s) no longer kills the generation and leaves a stuck `recovery_required`.
- `get_engine_status` lists the running jobs and always says why a session needs `recover_engine`. A job whose server stopped is reported as interrupted, with what to do.

## 2026-11-06

- Bumped the version to `0.1.0b3` (package, installers, `server.json` and docs).
- Choice of the quality model: `quality` and `full` now install FLUX.1 Dev, FLUX.1 Schnell (Apache-2.0) or SDXL 1.0 (OpenRAIL++), chosen in `setup` (`--quality-model`) or by an agent (`setup_start(quality_model)`), recommended by GPU memory. Changing it downloads the new model first and then deletes the old one. RealVisXL is no longer offered; older installations keep generating and `doctor` says how to move to SDXL 1.0.
- The active quality model and its license show in `list_workflows`, `get_engine_status` and `doctor`, and each PNG records the model and workflow.
- Added the `style` option of `create_image`: with FLUX Schnell and SDXL 1.0, `auto` adds photographic cues (and, for SDXL, a negative prompt against illustration) unless the prompt asks for another medium, because short prompts came out painterly.

## 2026-11-04

- Bumped the version to `0.1.0b2` (package, installers, `server.json` and docs).
- Hardware adaptation: `doctor` checks the PATH, and llama.cpp runs a single model that is stopped and restored around image generation. The installer test no longer needs `sh` on Windows.

## 2026-10-31

- Prepared the public beta `0.1.0b1`: `install.sh` and `install.ps1`, package metadata, `server.json` for the MCP Registry, rewritten READMEs, troubleshooting, release and beta testing guides, contribution and security policies, and issue templates.
- Connected agents with `connect`, with `connect --print` for any other client and `docs/agents.md`, and reported progress so long generations aren't cut off.
- Replaced `generate_image` and `edit_image` with a single `create_image`, and made the essential instructions part of the server, for agents without skills.
- Added `setup_status` and `setup_start`, so an agent can run the installation after asking the user.
- Added `memory_mode` and memory providers for LM Studio, llama.cpp and vLLM, alongside Ollama.
- Made the catalog depend on what's installed: errors name the exact `setup` command, never another model. Added measured profiles, and macOS prepared without testing behind `--experimental`.
- Added `setup`, `doctor`, `update` and `uninstall`: pinned ComfyUI, resumable and verified model downloads, consent before downloading, and checks before starting.
- Made the core portable to Windows and macOS, and made Ollama optional. Fixed the status node, and never restarts a ComfyUI it didn't start.
- Packaged the project as `imagehearth-mcp`, with its configuration in `config.toml`. Added the licenses and third-party notices, and local checks with `scripts/check.sh`.

## 2026-10-30

- First state of the project as ImageEngine: session recovery, deadlines and validation, configuration, rotating logs, persistent state and the status node.
