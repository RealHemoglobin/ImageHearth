"""3D generation & MV-Adapter texturing router and executor."""

import json
import random
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import requests
from PIL import Image

from imagehearth_mcp.engine import (
    catalog,
    comfyui_client,
    config,
    gpu,
    kontext,
    progress,
    workflow_runner,
)
from imagehearth_mcp.engine import loras as lora_module
from imagehearth_mcp.engine.image_router import _check_lora_model
from imagehearth_mcp.engine.log import get_logger
from imagehearth_mcp.engine.orchestrator import generation_session
from imagehearth_mcp.engine.validation import validate_prompt

log = get_logger("mesh")

FORMATS = ("glb", "obj", "fbx")
MESH_INPUT_SUFFIXES = (".glb", ".obj", ".fbx")

VOLUMETRIC_3D_CUES = (
    "single complete isolated 3D object centered in frame, clean 3/4 view, "
    "entire subject fully visible without cropping, plain solid neutral light gray "
    "background, soft even studio lighting, no cast shadows, no background clutter"
)
VOLUMETRIC_3D_NEGATIVE = (
    "cropped, cut off, partial object, multiple objects, busy background, "
    "harsh shadows, text, watermark, frame, border, close-up"
)
DEFAULT_TEXTURE_PROMPT = (
    "high quality, clean detailed 3D surface texture, coherent material, even studio lighting"
)
DEFAULT_TEXTURE_NEGATIVE = (
    "watermark, text, blurry, noisy, deformed, ugly, low contrast, harsh cast shadows"
)

STAGE_DIRECT = "Generating 3D model"
STAGE_2D = "Generating reference image (1/2)"
STAGE_3D = "Generating 3D model (2/2)"

STAGE_MESH_TEXTURE = "Texturing 3D mesh"
STAGE_DIRECT_GEOM_1_2 = "Generating 3D geometry (1/2)"
STAGE_DIRECT_TEX_2_2 = "Texturing 3D mesh (2/2)"
STAGE_CONCAT_2D_1_3 = "Generating reference image (1/3)"
STAGE_CONCAT_GEOM_2_3 = "Generating 3D geometry (2/3)"
STAGE_CONCAT_TEX_3_3 = "Texturing 3D mesh (3/3)"


@dataclass
class MeshResult:
    path: Path
    reference_image: Path | None = None
    warnings: list[str] = field(default_factory=list)

    def __str__(self):
        lines = [str(self.path)]

        if self.reference_image is not None:
            lines.append(f"REFERENCE_IMAGE: {self.reference_image}")

        lines.extend(f"WARNING: {warning}" for warning in self.warnings)
        return "\n".join(lines)


@dataclass
class Planned3DRequest:
    mode: str  # "direct", "concatenated", or "mesh_only"
    model_3d: object
    format: str
    references: list[Path] = field(default_factory=list)
    prepared_2d: object = None
    texture: bool = False
    mesh_source: Path | None = None
    texture_module: object = None
    texture_prompt: str = ""
    texture_negative: str = ""
    texture_loras: tuple = ()
    warnings: list[str] = field(default_factory=list)


def has_useful_alpha(image_path):
    """True when `image_path` has a real alpha channel with both transparent and opaque regions."""
    with Image.open(image_path) as image:
        if "A" in image.getbands():
            alpha = image.getchannel("A")
        elif "transparency" in image.info:
            alpha = image.convert("RGBA").getchannel("A")
        else:
            return False

        lo, hi = alpha.getextrema()
        return lo <= 32 and hi >= 128


def _validate_format(fmt):
    if not isinstance(fmt, str) or fmt.strip().lower() not in FORMATS:
        raise ValueError(f"format must be one of {', '.join(FORMATS)}.")

    return fmt.strip().lower()


def _validate_mesh_path(raw_mesh_path):
    path = Path(str(raw_mesh_path).strip()).expanduser().resolve()

    if not path.is_file():
        raise FileNotFoundError(path)

    suffix = path.suffix.lower()

    if suffix not in MESH_INPUT_SUFFIXES:
        allowed = ", ".join(MESH_INPUT_SUFFIXES)
        raise ValueError(
            f"Unsupported mesh_path format {suffix or '<none>'!r}: mesh_path must be one of {allowed}."
        )

    if path.stat().st_size == 0:
        raise ValueError(f"3D mesh file is empty: {path}")

    return path


def _validate_reference_paths(image_paths):
    if isinstance(image_paths, (str, Path)) or not isinstance(image_paths, (list, tuple)):
        raise ValueError("image_paths must be a list of image file paths.")

    resolved = []

    for raw in image_paths:
        if not isinstance(raw, (str, Path)) or not str(raw).strip():
            raise ValueError("Each item in image_paths must be a non-empty file path.")

        path = Path(raw).expanduser().resolve()

        if not path.is_file():
            raise FileNotFoundError(path)

        try:
            with Image.open(path) as image:
                image.verify()
        except Exception as error:
            raise ValueError(f"Invalid image: {path}: {error}") from error

        resolved.append(path)

    return resolved


def _check_view_count(references, model_3d):
    limit = model_3d.max_references or 1

    if len(references) <= limit:
        return

    multiview = catalog.multiview_3d_models()
    mv_text = (
        ", ".join(f"{name} (up to {cap} views)" for name, cap in multiview)
        if multiview
        else "none"
    )

    if limit == 1:
        raise ValueError(
            f"{model_3d.title} ({model_3d.name}) only accepts a single reference image "
            f"and this request gave {len(references)}. Multiview-capable 3D models: {mv_text}."
        )

    raise ValueError(
        f"{model_3d.title} ({model_3d.name}) accepts at most {limit} reference views "
        f"and this request gave {len(references)}."
    )


def _frame_3d_prompt(prompt, negative_prompt):
    clean = prompt.strip().rstrip(",.")
    framed = f"{clean}, {VOLUMETRIC_3D_CUES}"
    combined_neg = ", ".join(
        part for part in (negative_prompt.strip(), VOLUMETRIC_3D_NEGATIVE) if part
    )
    return framed, combined_neg


def plan_3d_request(
    prompt: str = "",
    image_paths=None,
    model: str = "",
    format: str = "glb",
    quality_model: str = "",
    loras=None,
    negative_prompt: str = "",
    texture: bool = False,
    mesh_path: str = "",
):
    """Validate everything about a `create_3d` call before touching GPU, LLMs or ComfyUI."""
    if isinstance(prompt, list):
        raise ValueError(
            "create_3d generates one 3D model per call: pass a single prompt string, or "
            "pass multiple views of the same object in image_paths."
        )

    if prompt is not None and not isinstance(prompt, str):
        raise ValueError("prompt must be a string.")

    if model is not None and not isinstance(model, str):
        raise ValueError("model must be a 3D model name.")

    if quality_model is not None and not isinstance(quality_model, str):
        raise ValueError("quality_model must be a quality model name.")

    if not isinstance(texture, bool):
        raise ValueError("texture must be a boolean.")

    if mesh_path is not None and not isinstance(mesh_path, (str, Path)):
        raise ValueError("mesh_path must be a single 3D file path string.")

    fmt = _validate_format(format)
    has_images = image_paths is not None and (
        not isinstance(image_paths, (list, tuple)) or len(image_paths) > 0
    )
    has_prompt = bool((prompt or "").strip())
    has_mesh_path = bool(str(mesh_path or "").strip())
    requested_loras = lora_module.normalize(loras)

    # Flow 2: texture or retexture an existing local 3D file (`mesh_path`).
    if has_mesh_path:
        if (model or "").strip():
            raise ValueError(
                "model only applies when generating new 3D geometry, not when texturing an "
                "existing mesh_path."
            )

        if (quality_model or "").strip():
            raise ValueError(
                "quality_model only applies to text-to-3D generation, not when texturing an "
                "existing mesh_path."
            )

        resolved_mesh = _validate_mesh_path(mesh_path)

        if not has_images and not has_prompt:
            raise ValueError(
                "Provide a prompt, a reference image in image_paths, or both to texture "
                "mesh_path."
            )

        if has_prompt:
            validate_prompt(prompt)

        references = []

        if has_images:
            references = _validate_reference_paths(image_paths)

            if len(references) > 1:
                raise ValueError(
                    "3D mesh texturing with mesh_path accepts a single reference image in "
                    f"image_paths (got {len(references)})."
                )

        tex_mod = catalog.require_texture_3d()
        selected_loras = tuple(lora_module.resolve(requested_loras)) if requested_loras else ()

        return Planned3DRequest(
            mode="mesh_only",
            model_3d=None,
            format=fmt,
            references=references,
            texture=True,
            mesh_source=resolved_mesh,
            texture_module=tex_mod,
            texture_prompt=(prompt or "").strip(),
            texture_negative=(negative_prompt or "").strip(),
            texture_loras=selected_loras,
        )

    if not has_images and not has_prompt:
        raise ValueError(
            "Provide either image_paths (direct image-to-3D), a non-empty prompt "
            "(text-to-3D), or mesh_path with a prompt/reference image (3D texturing)."
        )

    # Flow 1a: direct image-to-3D (`image_paths`), optionally followed by MV-Adapter texturing.
    if has_images:
        if (quality_model or "").strip():
            raise ValueError(
                "quality_model only applies to text-to-3D generation (prompt without "
                "image_paths)."
            )

        if not texture and requested_loras:
            raise ValueError(
                "loras only apply to text-to-3D generation (prompt without image_paths) "
                "or when texture=True."
            )

        if texture and has_prompt:
            validate_prompt(prompt)

        references = _validate_reference_paths(image_paths)
        chosen_3d = catalog.resolve_model("3d", model or "")

        if fmt not in chosen_3d.formats:
            raise ValueError(
                f"{chosen_3d.title} supports formats {', '.join(chosen_3d.formats)}, not {fmt!r}."
            )

        _check_view_count(references, chosen_3d)

        if texture:
            tex_mod = catalog.require_texture_3d()
            selected_loras = tuple(lora_module.resolve(requested_loras)) if requested_loras else ()
            return Planned3DRequest(
                mode="direct",
                model_3d=chosen_3d,
                format=fmt,
                references=references,
                texture=True,
                texture_module=tex_mod,
                texture_prompt=(prompt or "").strip(),
                texture_negative=(negative_prompt or "").strip(),
                texture_loras=selected_loras,
            )

        warnings = []

        if (negative_prompt or "").strip():
            warnings.append("Direct image-to-3D ignores negative_prompt.")

        if has_prompt:
            warnings.append("Direct image-to-3D uses image_paths and ignores prompt.")

        return Planned3DRequest(
            mode="direct",
            model_3d=chosen_3d,
            format=fmt,
            references=references,
            warnings=warnings,
        )

    # Flow 1b: concatenated text -> 2D -> 3D, optionally followed by MV-Adapter texturing.
    validate_prompt(prompt)
    chosen_3d = catalog.resolve_model("3d", model or "")

    if fmt not in chosen_3d.formats:
        raise ValueError(
            f"{chosen_3d.title} supports formats {', '.join(chosen_3d.formats)}, not {fmt!r}."
        )

    try:
        chosen_2d = catalog.resolve_model("high", quality_model or "")
    except ValueError as error:
        if not (quality_model or "").strip():
            raise ValueError(
                "Text-to-3D generation requires an installed high-quality 2D model to render "
                "the reference image first, and none is installed. Install one with "
                "`imagehearth-mcp setup --profile quality`, or pass an existing image in "
                "image_paths."
            ) from None

        raise ValueError(str(error)) from None

    tex_mod = catalog.require_texture_3d() if texture else None
    selected_loras = ()
    loras_for_2d = ()

    if requested_loras:
        if not texture:
            _check_lora_model(chosen_2d.workflow, chosen_2d)

        selected_loras = tuple(lora_module.resolve(requested_loras))

        if chosen_2d.workflow == lora_module.WORKFLOW:
            loras_for_2d = selected_loras

    framed_prompt, framed_negative = _frame_3d_prompt(prompt, negative_prompt or "")
    prepared_2d = workflow_runner.prepare_generation(
        f"{chosen_2d.workflow}.json",
        framed_prompt,
        negative_prompt=framed_negative if (negative_prompt or "").strip() else "",
        width=1024,
        height=1024,
        style="none",
        loras=loras_for_2d,
        model=chosen_2d,
    )

    if not (negative_prompt or "").strip():
        # Inject volumetric negative cues only when the 2D workflow actually uses negative_prompt.
        raw_2d = json.loads(
            (config.WORKFLOWS_DIR / f"{chosen_2d.workflow}.json").read_text(encoding="utf-8")
        )

        if workflow_runner.negative_prompt_applies(raw_2d):
            prepared_2d = workflow_runner.prepare_generation(
                f"{chosen_2d.workflow}.json",
                framed_prompt,
                negative_prompt=VOLUMETRIC_3D_NEGATIVE,
                width=1024,
                height=1024,
                style="none",
                loras=loras_for_2d,
                model=chosen_2d,
            )

    return Planned3DRequest(
        mode="concatenated",
        model_3d=chosen_3d,
        format=fmt,
        prepared_2d=prepared_2d,
        texture=texture,
        texture_module=tex_mod,
        texture_prompt=(prompt or "").strip(),
        texture_negative=(negative_prompt or "").strip(),
        texture_loras=selected_loras if texture else (),
    )


def adaptive_3d_params(total_vram_mib=None):
    """Adaptive texture, remesh, upsample and normal resolutions by GPU VRAM."""
    vram = total_vram_mib if total_vram_mib is not None else (gpu.total_mib() or 16000)
    return {
        "TEXRES": 2048 if vram >= 12000 else 1024,
        "REMESHRES": 384 if vram >= 12000 else 256,
        "UPSAMPLERES": 1024,
        "NORMALRES": 2048 if vram >= 20000 else 1024,
        "DECIMATEFACES": 150000 if vram >= 12000 else 80000,
    }


def adaptive_texture_uv_size(total_vram_mib=None):
    """Adaptive UV baking atlas resolution: 1024 on <14 GB VRAM, 2048 on >=14 GB VRAM."""
    vram = total_vram_mib if total_vram_mib is not None else (gpu.total_mib() or 16000)
    return 1024 if vram < 14000 else 2048


def upload_mesh(mesh_path, run_id):
    """Upload a local 3D mesh file read-only into this session's isolated ComfyUI input folder."""
    source = Path(mesh_path)
    subfolder = comfyui_client.run_input_subfolder(run_id)
    name = f"mesh_source{source.suffix.lower()}"

    with source.open("rb") as handle:
        response = requests.post(
            f"{config.COMFY_API}/upload/image",
            files={"image": (name, handle)},
            data={"subfolder": subfolder, "type": "input"},
            timeout=120,
        )

    response.raise_for_status()
    uploaded = response.json()
    return f"{uploaded['subfolder']}/{uploaded['name']}"


def expand_trellis2_multiview(workflow, uploaded_views, remove_bg_flags):
    """Add ConditioningCombine chains for views 2..N on TRELLIS.2 multiview requests."""
    if len(uploaded_views) <= 1:
        return workflow

    prev_pos = ["8", 0]
    prev_neg = ["8", 1]

    for index in range(1, len(uploaded_views)):
        tag = f"mv{index + 1}"
        load_id = f"{tag}_load"
        inv_id = f"{tag}_inv"
        rmbg_id = f"{tag}_rmbg"
        sw_id = f"{tag}_sw"
        crop_id = f"{tag}_crop"
        cond_id = f"{tag}_cond"
        pos_id = f"{tag}_pos"
        neg_id = f"{tag}_neg"

        workflow[load_id] = {
            "class_type": "LoadImage",
            "inputs": {"image": uploaded_views[index]},
        }
        workflow[inv_id] = {
            "class_type": "InvertMask",
            "inputs": {"mask": [load_id, 1]},
        }
        workflow[rmbg_id] = {
            "class_type": "RemoveBackground",
            "inputs": {
                "bg_removal_model": ["3", 0],
                "image": [load_id, 0],
                "resolution": 1024,
            },
        }
        workflow[sw_id] = {
            "class_type": "ComfySwitchNode",
            "inputs": {
                "switch": bool(remove_bg_flags[index]),
                "on_false": [inv_id, 0],
                "on_true": [rmbg_id, 0],
            },
        }
        workflow[crop_id] = {
            "class_type": "ImageCropToMask",
            "inputs": {
                "images": [load_id, 0],
                "masks": [sw_id, 0],
                "width": 1024,
                "height": 1024,
                "pad_factor": 1.0,
                "grow_mask": 0,
                "background": "#000000",
            },
        }
        workflow[cond_id] = {
            "class_type": "Trellis2Conditioning",
            "inputs": {
                "clip_vision_model": ["7", 0],
                "image": [crop_id, 0],
            },
        }
        workflow[pos_id] = {
            "class_type": "ConditioningCombine",
            "inputs": {
                "conditioning_1": prev_pos,
                "conditioning_2": [cond_id, 0],
            },
        }
        workflow[neg_id] = {
            "class_type": "ConditioningCombine",
            "inputs": {
                "conditioning_1": prev_neg,
                "conditioning_2": [cond_id, 1],
            },
        }
        prev_pos = [pos_id, 0]
        prev_neg = [neg_id, 0]

    workflow["16"]["inputs"]["positive"] = prev_pos
    workflow["16"]["inputs"]["negative"] = prev_neg
    workflow["20"]["inputs"]["positive"] = prev_pos
    workflow["20"]["inputs"]["negative"] = prev_neg
    return workflow


def build_3d_workflow(model_3d, uploaded_views, remove_bg_flags, fmt, asset_id, total_vram_mib=None):
    """Fill a 3D workflow template with its uploaded reference image(s), loaders and parameters."""
    template_path = config.WORKFLOWS_DIR / f"{model_3d.workflow}.json"
    template = json.loads(template_path.read_text(encoding="utf-8"))
    seed = random.randint(0, 2**63 - 1)
    values = {
        "IMAGE": uploaded_views[0],
        "REMOVEBG": bool(remove_bg_flags[0]),
        "FORMAT": fmt,
        "PREFIX": f"{config.COMFY_SUBFOLDER}/{asset_id}",
        "TMPNAME": f"ih_tmp_{asset_id}",
        "SEED": seed,
        "SEED31": seed & 0x7FFFFFFF,
        **adaptive_3d_params(total_vram_mib),
        **workflow_runner.loader_values(model_3d),
    }
    filled = workflow_runner.fill_markers(template, values)

    if model_3d.workflow == "trellis_2" and len(uploaded_views) > 1:
        filled = expand_trellis2_multiview(filled, uploaded_views, remove_bg_flags)

    return filled


def build_texture_3d_workflow(
    tex_mod,
    uploaded_mesh,
    fmt,
    asset_id,
    prompt="",
    negative_prompt="",
    loras=(),
    uploaded_reference=None,
    remove_bg=True,
    total_vram_mib=None,
):
    """Fill an MV-Adapter SDXL 3D texturing workflow (`i2mv` with image or `t2mv` with text)."""
    use_image = uploaded_reference is not None
    workflow_name = tex_mod.workflows["image" if use_image else "text"]
    adapter_file = tex_mod.loaders["i2mv_adapter" if use_image else "t2mv_adapter"]

    base_prompt = (prompt or "").strip() or DEFAULT_TEXTURE_PROMPT
    full_prompt = lora_module.with_trigger_words(base_prompt, loras) if loras else base_prompt
    combined_negative = ", ".join(
        part for part in ((negative_prompt or "").strip(), DEFAULT_TEXTURE_NEGATIVE) if part
    )

    template_path = config.WORKFLOWS_DIR / f"{workflow_name}.json"
    template = json.loads(template_path.read_text(encoding="utf-8"))
    values = {
        "CHECKPOINT": tex_mod.loaders["checkpoint"],
        "OFFSET_LORA": tex_mod.loaders["offset_lora"],
        "ADAPTER": adapter_file,
        "PROMPT": full_prompt,
        "NEGATIVE": combined_negative,
        "MESH": uploaded_mesh,
        "SEED": random.randint(0, 2**63 - 1),
        "UVSIZE": adaptive_texture_uv_size(total_vram_mib),
        "FORMAT": fmt,
        "PREFIX": f"{config.COMFY_SUBFOLDER}/{asset_id}",
    }

    if use_image:
        values["IMAGE"] = uploaded_reference
        values["REMOVEBG"] = bool(remove_bg)
        values["BIREFNET"] = tex_mod.birefnet_filename or "birefnet.safetensors"

    filled = workflow_runner.fill_markers(template, values)
    return workflow_runner.apply_loras(filled, loras), workflow_name


def _run_3d_stage(session, model_3d, reference_paths, fmt, timeout, output_dir=None):
    asset_id = f"mesh_{model_3d.name.replace('-', '_')}_{uuid.uuid4().hex[:10]}"
    uploaded = [
        kontext.upload_image(path, idx, session.run_id)
        for idx, path in enumerate(reference_paths, start=1)
    ]
    remove_bg_flags = [not has_useful_alpha(path) for path in reference_paths]
    workflow = build_3d_workflow(model_3d, uploaded, remove_bg_flags, fmt, asset_id)

    prompt_id = session.submit(workflow)
    log.info("3D generation started (%s, %s): %s", model_3d.name, fmt, prompt_id)
    artifact = comfyui_client.wait_for_3d(
        prompt_id,
        timeout,
        on_poll=session.check_ollama,
    )
    session.prompt_finished()

    target_root = output_dir if output_dir is not None else config.OUTPUT_DIR
    destination = target_root / f"{asset_id}.{fmt}"
    comfyui_client.download_3d(artifact, destination)
    log.info("3D model saved: %s", destination)

    try:
        comfyui_client.remove_3d_output_copy(artifact)
    except OSError as error:
        session.warn(f"Could not delete the ComfyUI 3D copy: {error}")

    return destination


def _run_texture_stage(
    session,
    tex_mod,
    mesh_file_path,
    fmt,
    timeout,
    prompt="",
    negative_prompt="",
    loras=(),
    reference_image_path=None,
    tag="textured",
):
    asset_id = f"mesh_{tag}_{uuid.uuid4().hex[:10]}"
    uploaded_mesh = upload_mesh(mesh_file_path, session.run_id)
    uploaded_ref = None
    remove_bg = True

    if reference_image_path is not None:
        uploaded_ref = kontext.upload_image(reference_image_path, 99, session.run_id)
        remove_bg = not has_useful_alpha(reference_image_path)

    workflow, wf_name = build_texture_3d_workflow(
        tex_mod=tex_mod,
        uploaded_mesh=uploaded_mesh,
        fmt=fmt,
        asset_id=asset_id,
        prompt=prompt,
        negative_prompt=negative_prompt,
        loras=loras,
        uploaded_reference=uploaded_ref,
        remove_bg=remove_bg,
    )

    prompt_id = session.submit(workflow)
    log.info("3D texturing started (%s, %s): %s", wf_name, fmt, prompt_id)
    artifact = comfyui_client.wait_for_3d(
        prompt_id,
        timeout,
        on_poll=session.check_ollama,
    )
    session.prompt_finished()

    destination = config.OUTPUT_DIR / f"{asset_id}.{fmt}"
    comfyui_client.download_3d(artifact, destination)
    log.info("Textured 3D model saved: %s", destination)

    try:
        comfyui_client.remove_3d_output_copy(artifact)
    except OSError as error:
        session.warn(f"Could not delete the ComfyUI 3D copy: {error}")

    return destination


def _release_intermediate_vram(session):
    """Unload cached models in ComfyUI between multi-stage 2D / 3D / MV-Adapter steps."""
    try:
        comfyui_client.free_models()
    except comfyui_client.StatusNodeMissing as error:
        session.warn(
            f"{error} Could not verify intermediate VRAM release between 2D and 3D stages."
        )


def execute_3d(planned: Planned3DRequest, timeout: int = config.KONTEXT_TIMEOUT) -> MeshResult:
    warnings = list(planned.warnings)

    # Flow 2: texture an existing local 3D mesh (`mesh_path`) without modifying the original.
    if planned.mode == "mesh_only":
        tex_wf = planned.texture_module.workflows[
            "image" if planned.references else "text"
        ]
        ref_img = planned.references[0] if planned.references else None

        with generation_session(tex_wf) as session:
            session.generating_stage = STAGE_MESH_TEXTURE
            path = _run_texture_stage(
                session=session,
                tex_mod=planned.texture_module,
                mesh_file_path=planned.mesh_source,
                fmt=planned.format,
                timeout=timeout,
                prompt=planned.texture_prompt,
                negative_prompt=planned.texture_negative,
                loras=planned.texture_loras,
                reference_image_path=ref_img,
                tag="textured",
            )

        warnings.extend(session.warnings)
        return MeshResult(path=path, warnings=warnings)

    # Flow 1a: direct image-to-3D (`image_paths`), with or without MV-Adapter texturing.
    if planned.mode == "direct":
        if not planned.texture:
            with generation_session(planned.model_3d.workflow) as session:
                session.generating_stage = STAGE_DIRECT
                path = _run_3d_stage(
                    session,
                    planned.model_3d,
                    planned.references,
                    planned.format,
                    timeout,
                )

            if not planned.model_3d.commercial_use and planned.model_3d.license_notice:
                warnings.append(planned.model_3d.license_notice)

            warnings.extend(session.warnings)
            return MeshResult(path=path, warnings=warnings)

        tex_wf = planned.texture_module.workflows["image"]
        workflows = (planned.model_3d.workflow, tex_wf)

        with tempfile.TemporaryDirectory(prefix="imagehearth-geom-") as tmp_dir:
            tmp_root = Path(tmp_dir)

            with generation_session(workflows=workflows) as session:
                session.generating_stage = STAGE_DIRECT_GEOM_1_2
                geom_glb = _run_3d_stage(
                    session,
                    planned.model_3d,
                    planned.references,
                    "glb",
                    timeout,
                    output_dir=tmp_root,
                )

                progress.raise_if_cancelled()
                _release_intermediate_vram(session)
                progress.raise_if_cancelled()

                session.generating_stage = STAGE_DIRECT_TEX_2_2
                path = _run_texture_stage(
                    session=session,
                    tex_mod=planned.texture_module,
                    mesh_file_path=geom_glb,
                    fmt=planned.format,
                    timeout=timeout,
                    prompt=planned.texture_prompt,
                    negative_prompt=planned.texture_negative,
                    loras=planned.texture_loras,
                    reference_image_path=planned.references[0],
                    tag=f"{planned.model_3d.name.replace('-', '_')}_tex",
                )

        if not planned.model_3d.commercial_use and planned.model_3d.license_notice:
            warnings.append(planned.model_3d.license_notice)

        warnings.extend(session.warnings)
        return MeshResult(path=path, warnings=warnings)

    # Flow 1b: concatenated text -> 2D -> 3D, with or without MV-Adapter texturing.
    if not planned.texture:
        workflows = (planned.prepared_2d.name, planned.model_3d.workflow)

        with generation_session(workflows=workflows) as session:
            session.generating_stage = STAGE_2D
            image_result = workflow_runner.run_in_session(session, planned.prepared_2d)
            warnings.extend(image_result.warnings)

            progress.raise_if_cancelled()
            _release_intermediate_vram(session)
            progress.raise_if_cancelled()

            session.generating_stage = STAGE_3D
            out_path = _run_3d_stage(
                session,
                planned.model_3d,
                [image_result.path],
                planned.format,
                timeout,
            )

        if not planned.model_3d.commercial_use and planned.model_3d.license_notice:
            warnings.append(planned.model_3d.license_notice)

        warnings.extend(session.warnings)
        return MeshResult(
            path=out_path,
            reference_image=image_result.path,
            warnings=warnings,
        )

    tex_wf = planned.texture_module.workflows["image"]
    workflows = (planned.prepared_2d.name, planned.model_3d.workflow, tex_wf)

    with tempfile.TemporaryDirectory(prefix="imagehearth-geom-") as tmp_dir:
        tmp_root = Path(tmp_dir)

        with generation_session(workflows=workflows) as session:
            session.generating_stage = STAGE_CONCAT_2D_1_3
            image_result = workflow_runner.run_in_session(session, planned.prepared_2d)
            warnings.extend(image_result.warnings)

            progress.raise_if_cancelled()
            _release_intermediate_vram(session)
            progress.raise_if_cancelled()

            session.generating_stage = STAGE_CONCAT_GEOM_2_3
            geom_glb = _run_3d_stage(
                session,
                planned.model_3d,
                [image_result.path],
                "glb",
                timeout,
                output_dir=tmp_root,
            )

            progress.raise_if_cancelled()
            _release_intermediate_vram(session)
            progress.raise_if_cancelled()

            session.generating_stage = STAGE_CONCAT_TEX_3_3
            out_path = _run_texture_stage(
                session=session,
                tex_mod=planned.texture_module,
                mesh_file_path=geom_glb,
                fmt=planned.format,
                timeout=timeout,
                prompt=planned.texture_prompt,
                negative_prompt=planned.texture_negative,
                loras=planned.texture_loras,
                reference_image_path=image_result.path,
                tag=f"{planned.model_3d.name.replace('-', '_')}_tex",
            )

    if not planned.model_3d.commercial_use and planned.model_3d.license_notice:
        warnings.append(planned.model_3d.license_notice)

    warnings.extend(session.warnings)
    return MeshResult(
        path=out_path,
        reference_image=image_result.path,
        warnings=warnings,
    )


def create_3d(
    prompt: str = "",
    image_paths=None,
    model: str = "",
    format: str = "glb",
    quality_model: str = "",
    loras=None,
    negative_prompt: str = "",
    texture: bool = False,
    mesh_path: str = "",
) -> str:
    """Validate and generate or texture a 3D model (`glb`, `obj` or `fbx`)."""
    planned = plan_3d_request(
        prompt=prompt,
        image_paths=image_paths,
        model=model,
        format=format,
        quality_model=quality_model,
        loras=loras,
        negative_prompt=negative_prompt,
        texture=texture,
        mesh_path=mesh_path,
    )
    return str(execute_3d(planned))
