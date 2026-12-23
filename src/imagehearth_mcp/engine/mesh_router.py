"""3D generation router and executor: direct (`image_paths` -> 3D) and concatenated (`prompt` -> 2D -> 3D)."""

import json
import random
import uuid
from dataclasses import dataclass, field
from pathlib import Path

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

VOLUMETRIC_3D_CUES = (
    "single complete isolated 3D object centered in frame, clean 3/4 view, "
    "entire subject fully visible without cropping, plain solid neutral light gray "
    "background, soft even studio lighting, no cast shadows, no background clutter"
)
VOLUMETRIC_3D_NEGATIVE = (
    "cropped, cut off, partial object, multiple objects, busy background, "
    "harsh shadows, text, watermark, frame, border, close-up"
)

STAGE_DIRECT = "Generating 3D model"
STAGE_2D = "Generating reference image (1/2)"
STAGE_3D = "Generating 3D model (2/2)"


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
    mode: str  # "direct" or "concatenated"
    model_3d: object
    format: str
    references: list[Path] = field(default_factory=list)
    prepared_2d: object = None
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

    fmt = _validate_format(format)
    has_images = image_paths is not None and (
        not isinstance(image_paths, (list, tuple)) or len(image_paths) > 0
    )
    has_prompt = bool((prompt or "").strip())

    if not has_images and not has_prompt:
        raise ValueError(
            "Provide either image_paths (direct image-to-3D) or a non-empty prompt "
            "(text-to-3D)."
        )

    requested_loras = lora_module.normalize(loras)

    if has_images:
        if requested_loras:
            raise ValueError(
                "loras only apply to text-to-3D generation (prompt without image_paths), "
                "not direct image-to-3D."
            )

        if (quality_model or "").strip():
            raise ValueError(
                "quality_model only applies to text-to-3D generation (prompt without "
                "image_paths)."
            )

        references = _validate_reference_paths(image_paths)
        chosen_3d = catalog.resolve_model("3d", model or "")

        if fmt not in chosen_3d.formats:
            raise ValueError(
                f"{chosen_3d.title} supports formats {', '.join(chosen_3d.formats)}, not {fmt!r}."
            )

        _check_view_count(references, chosen_3d)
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

    selected_loras = ()

    if requested_loras:
        _check_lora_model(chosen_2d.workflow, chosen_2d)
        selected_loras = tuple(lora_module.resolve(requested_loras))

    framed_prompt, framed_negative = _frame_3d_prompt(prompt, negative_prompt or "")
    prepared_2d = workflow_runner.prepare_generation(
        f"{chosen_2d.workflow}.json",
        framed_prompt,
        negative_prompt=framed_negative if (negative_prompt or "").strip() else "",
        width=1024,
        height=1024,
        style="none",
        loras=selected_loras,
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
                loras=selected_loras,
                model=chosen_2d,
            )

    return Planned3DRequest(
        mode="concatenated",
        model_3d=chosen_3d,
        format=fmt,
        prepared_2d=prepared_2d,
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


def _run_3d_stage(session, model_3d, reference_paths, fmt, timeout):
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

    destination = config.OUTPUT_DIR / f"{asset_id}.{fmt}"
    comfyui_client.download_3d(artifact, destination)
    log.info("3D model saved: %s", destination)

    try:
        comfyui_client.remove_3d_output_copy(artifact)
    except OSError as error:
        session.warn(f"Could not delete the ComfyUI 3D copy: {error}")

    return destination


def _release_intermediate_vram(session):
    """Unload 2D models cached by ComfyUI before loading the 3D pipeline in the same session."""
    try:
        comfyui_client.free_models()
    except comfyui_client.StatusNodeMissing as error:
        session.warn(
            f"{error} Could not verify intermediate VRAM release between 2D and 3D stages."
        )


def execute_3d(planned: Planned3DRequest, timeout: int = config.KONTEXT_TIMEOUT) -> MeshResult:
    warnings = list(planned.warnings)

    if planned.mode == "direct":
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

    workflows = (planned.prepared_2d.name, planned.model_3d.workflow)

    with generation_session(workflows=workflows) as session:
        session.generating_stage = STAGE_2D
        image_result = workflow_runner.run_in_session(session, planned.prepared_2d)
        warnings.extend(image_result.warnings)

        progress.raise_if_cancelled()
        _release_intermediate_vram(session)
        progress.raise_if_cancelled()

        session.generating_stage = STAGE_3D
        mesh_path = _run_3d_stage(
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
        path=mesh_path,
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
) -> str:
    """Validate and generate a 3D model (`glb`, `obj` or `fbx`), returning its formatted result."""
    planned = plan_3d_request(
        prompt=prompt,
        image_paths=image_paths,
        model=model,
        format=format,
        quality_model=quality_model,
        loras=loras,
        negative_prompt=negative_prompt,
    )
    return str(execute_3d(planned))
