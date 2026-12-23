import asyncio
import io
import time
from pathlib import Path

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.utilities.types import Image
from PIL import Image as PILImage

from imagehearth_mcp.engine import batch, catalog, config, jobs, orchestrator
from imagehearth_mcp.engine import loras as loras_module
from imagehearth_mcp.engine.image_router import create_image as route_image
from imagehearth_mcp.engine.mesh_router import create_3d as route_3d
from imagehearth_mcp.engine.mesh_router import plan_3d_request
from imagehearth_mcp.engine.status import get_status

INSTRUCTIONS = """\
ImageHearth generates and edits 2D images and 3D models locally on this computer.

create_image is the only 2D image tool. When the user wants more than one image, or \
you have several to make, make ONE create_image call with a list of prompts in \
prompt, e.g. prompt=["a fox", "an owl"]. Never call it once per image: the single \
call returns when all are done and is much faster. For one image, pass a string. To \
edit, pass the existing files in image_paths.

create_3d is the dedicated 3D model and 3D texturing tool (one 3D asset per call, in glb, obj or fbx):
- Direct image-to-3D: pass image_paths=["/path/object.png"] (or multiple views of \
the SAME object for multiview models like trellis-2). Automatic BiRefNet background \
removal runs when the image has no clean alpha channel.
- Text-to-3D: pass prompt="a carved wooden chest" without image_paths. ImageHearth \
renders a clean 3D-framed 2D reference image with a quality model (supporting \
optional SDXL style LoRAs), frees ComfyUI VRAM, and reconstructs the 3D model in a \
single GPU session, returning the 3D file path on line 1 and REFERENCE_IMAGE: \
/path.png on line 2.
- 3D mesh texturing with SDXL 1.0 + MV-Adapter (when 3d_texture is installed): pass \
texture=True when generating a new 3D model (essential to paint untextured geometry \
from triposg or hi3dgen, or to retexture sf3d / triposr with up to 3 SDXL style \
LoRAs), OR pass mesh_path="/path/existing.glb" (.glb, .obj or .fbx) with prompt \
and/or a single reference image in image_paths and optional loras=[...] to write a \
new textured copy without touching the input file.

Don't call ComfyUI directly or unload language models yourself: ImageHearth frees \
the GPU and gives the memory back when it finishes. If you are a local model, this \
works while you are loaded, so calling it is safe.

A generation can take minutes, so it runs in the background. create_image and \
create_3d wait a while and then return one of two things: the result, or a line \
starting with "RUNNING:" and a job id. RUNNING means the asset is still being made. \
It has NOT failed and nothing was lost: call get_image_job with that job id (as many \
times as it takes, it waits for you) until it returns the result. Never call \
create_image or create_3d again for a job that is RUNNING, and never report it as \
failed or cut off. cancel_image_job stops a job, only if the user asks for it.

After a tool returns:
- For create_image with one prompt, line 1 is the image path. For create_3d, line 1 \
is the .glb/.obj/.fbx path (and line 2 is REFERENCE_IMAGE: /path.png on text-to-3D). \
Always tell the user every returned path.
- For create_image with a list of prompts, there is one line per prompt in order: \
"3: /path.png" or "3: ERROR: reason". Retry only failed items.
- Lines starting with WARNING: mean the output exists but something needs attention \
(including non-commercial license notices such as Pixal3D). Tell the user and don't \
regenerate because of a warning.
- Only say an image or 3D file exists if a tool returned a path.

If a tool fails:
- If the error names an `imagehearth-mcp setup` command, tell the user. Never use a \
different model instead.
- Otherwise call get_engine_status. recovery_required: call recover_engine, then \
retry once. busy: another job is running (jobs lists it), so wait before retrying. \
stopped ComfyUI: call ensure_comfyui. If it still fails, report the actual error.
- A call that fails or times out on the client side does not mean the job failed: \
get_image_job with no job id shows the latest job and what happened to it.
- memory_mode manual: ImageHearth does not touch the user's models, so the user \
must free GPU memory.

Models: more than one model can be installed for fast, high-quality, editing and 3d. \
Without `model`, create_image and create_3d use the default of what the request \
needs. Call list_workflows to see installed models (for 3d: output_type pbr / \
basic_texture / geometry_only, multiview, max_references, formats, commercial_use \
and license_notice — note Pixal3D is strictly non-commercial / research only). Never \
invent a model name, and don't combine model with workflow.

Styles: when the user asks for a style (pixel art, anime, clay...), call \
list_workflows and, if "sdxl" or "mv-adapter" (3d_texture) has a matching "loras" \
entry, pass it in loras=[...] (in create_image with quality="high" and SDXL 1.0, or \
in create_3d with texture=True, mesh_path=..., or text-to-3D with SDXL 1.0). LoRAs \
only work with SDXL 1.0.

Installing: setup_status shows hardware-compatible models (CUDA-only 3D models are \
only offered on NVIDIA CUDA systems), texture_3d availability and net download cost, \
recommended choices for this GPU, sizes, licenses and license_notice. Before calling \
setup_start you MUST tell the user the profile (or only_3d=True for 3D only), the \
models (fast_models, quality_models, edit_models, models_3d), texture_3d (if \
enabled), style LoRAs (if SDXL 1.0 or texture_3d is chosen), total download size, \
licenses, non-commercial notices (especially Pixal3D), GPU fit warnings and \
install_dir options, and wait for a clear yes. Never accept licenses or choose models \
on their behalf. Passing a capability's list fixes its set (unlisted installed models \
are deleted; models_3d=["none"] removes 3D models).
"""

mcp = FastMCP("imagehearth", instructions=INSTRUCTIONS)

HEARTBEAT_SECONDS = 5
# Lado máximo de la copia que viaja al modelo; el original sigue en la ruta devuelta.
PREVIEW_SIDE = 1568


async def _wait(ctx, job):
    """Wait up to `config.JOB_WAIT_SECONDS` for the job, reporting its stage.

    Enviar progreso mantiene viva la petición en los clientes que reinician su plazo
    con él. Cancelar la espera no cancela el trabajo: sigue en segundo plano.
    """
    async def heartbeat():
        elapsed = 0

        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            elapsed += HEARTBEAT_SECONDS
            await ctx.report_progress(elapsed, message=f"{job.stage} ({elapsed}s)")

    reporter = asyncio.create_task(heartbeat()) if ctx is not None else None
    deadline = time.monotonic() + config.JOB_WAIT_SECONDS

    try:
        while not job.done.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
    finally:
        if reporter is not None:
            reporter.cancel()


def _running_message(job):
    tool_name = "create_3d" if job.kind == "3d" else "create_image"
    noun = "3D model" if job.kind == "3d" else "image"
    return (
        f"RUNNING: image job {job.id} is still being generated "
        f"({job.stage}, {job.elapsed}s so far). It has NOT failed and keeps running in "
        f'the background. Call get_image_job(job_id="{job.id}") to keep waiting for it; '
        f"do not call {tool_name} again for this {noun}."
    )


async def _respond(job, include_image):
    """What the agent is told about a job: the result, a failure or that it runs on."""
    if not job.done.is_set():
        return _running_message(job)

    if job.status == jobs.COMPLETED:
        result = job.result

        if not include_image or job.kind != "single":
            return result if isinstance(result, str) else str(result)

        result = str(result)
        path = Path(result.splitlines()[0])

        try:
            return [result, await asyncio.to_thread(_preview, path)]
        except OSError as error:
            return f"{result}\nWARNING: The image could not be attached: {error}"

    if job.status == jobs.CANCELLED:
        message = f"CANCELLED: image job {job.id} was cancelled."
        return f"{message}\n{job.result}" if job.result else message

    if job.status == jobs.INTERRUPTED:
        raise RuntimeError(
            f"Image job {job.id} was interrupted: the ImageHearth server that was "
            "making it stopped before it finished, so there is no image. Call "
            "get_engine_status; if it says recovery_required, call recover_engine; "
            "then run create_image again once."
        )

    if job.exception is not None:
        raise job.exception

    raise RuntimeError(job.error or f"Image job {job.id} failed.")


def _preview(path):
    with PILImage.open(path) as image:
        copy = image.convert("RGB")

    copy.thumbnail((PREVIEW_SIDE, PREVIEW_SIDE))
    buffer = io.BytesIO()
    copy.save(buffer, "JPEG", quality=85)
    return Image(data=buffer.getvalue(), format="jpeg")


# Sin salida estructurada: la imagen opcional no cabe en un esquema de texto.
@mcp.tool(structured_output=False)
async def create_image(
    prompt: str | list[str | dict],
    mode: str = "auto",
    quality: str = "fast",
    image_paths: list[str] | None = None,
    workflow: str = "",
    width: int = 0,
    height: int = 0,
    negative_prompt: str = "",
    include_image: bool = False,
    style: str = "auto",
    loras: list[str | dict] | None = None,
    model: str = "",
    ctx: Context = None,
):
    """Create or edit images. If you need more than one image, make ONE call with
    a list of prompts in prompt: never one call per image. All are made in a single
    session, which is much faster than separate calls.

    The generation runs in the background and this call waits for it a while (under
    a minute). If it finishes, you get the result. If not, you get a line starting
    with "RUNNING:" and a job id: the image has NOT failed, it keeps being made. Call
    get_image_job with that id until it returns the result; never call create_image
    again for it.

    One image: create_image(prompt="a red fox")
    Several:   create_image(prompt=["a red fox", "a blue whale", "an owl"])

    To edit, put the existing files in image_paths.

    prompt: One image: a string, what to draw or the change to make.
      Several images: a list with one string per image (up to 20 unless the user
      changed it), generated together in a single session. A list item can also be
      an object {"prompt": ..., "quality": ..., "width": ..., "height": ...,
      "negative_prompt": ..., "style": ..., "loras": ..., "image_paths": ..., "model": ...}
      to differ from the common values below. Items are independent: none can use the result of another
      (editing a result is a later call), and a list is all new images or all
      edits, never both.
    quality: "fast" (seconds) for drafts, "high" (a slower quality model) when the user
      wants a detailed result. Which model each uses is the default of that capability
      unless you pass model. Ignored when editing.
    model: An installed model name from list_workflows, to use instead of the default of
      what the request needs (fast, high or editing). Empty uses the default. It must be
      installed and have that capability, and can't be combined with workflow. Applies
      to every item of a list that doesn't have its own "model".
    image_paths: Existing image files to edit (up to six; some editing models take
      one). Giving any makes this an edit with the installed editing model.
    width, height: Size in pixels, 64 to 4096. Default 1024x1024; editing keeps
      the size of the first image.
    mode: Leave as "auto". "generate" or "edit" force one of them.
    style: "auto" (default) adds photographic cues for the FLUX Schnell and SDXL 1.0
      quality models, which otherwise draw in a painterly way, unless the prompt asks
      for another medium (painting, anime, illustration...). "photo" always adds
      them; "none" sends the prompt as written. Other models are never changed. For
      realism, still describe the scene like a photograph: subject, light, lens.
    loras: Style LoRAs, only with quality="high" and the SDXL 1.0 model (model="sdxl",
      or when it is the default; never with fast, FLUX or other models, or editing). A list of names, or objects with a weight:
      loras=["pixel-art", {"name": "watercolor", "weight": 0.6}]. Use only the
      names listed in list_workflows (the "loras" of the "sdxl" item), as
      they are installed; a name alone uses its recommended weight. At most 3 per image,
      each once, weight 0 to 2. The activation words are added to the prompt for you.
      Choose one when the user asks for the style it gives (pixel art, watercolor,
      anime...). Empty or omitted: none.
    workflow: Leave empty. Only for a name returned by list_workflows.
    negative_prompt: What to avoid. SDXL, Chroma, Qwen-Image and HiDream apply it; the
      FLUX and Z-Image models and editing ignore it.
    include_image: true also returns the picture to you, for models with vision.
      It uses context, so leave it false unless you need to look at the result.
      Only for a single prompt.

    If the models are missing, the error names the setup command to run; another
    model is never used instead.
    Returns the image path on the first line (or RUNNING: and a job id, see above).
    Tell the user that path. Later lines
    starting with WARNING mean the image exists but something needs attention.
    With a list of prompts, the whole list is checked first (nothing is made if an
    item is invalid) and the result has one line per prompt in order:
    "1: /path/image.png" or "1: ERROR: reason". A failing item doesn't stop the
    others. "| WARNING: ..." after a path is about that image; WARNING lines at the
    end are about the whole call.
    """
    if isinstance(prompt, list):
        if include_image:
            raise ValueError("include_image only works with a single prompt.")

        job = jobs.start(
            batch.run,
            "batch",
            items=prompt,
            quality=quality,
            width=width,
            height=height,
            negative_prompt=negative_prompt,
            image_paths=image_paths,
            workflow=workflow,
            mode=mode,
            style=style,
            loras=loras,
            model=model,
        )
    else:
        job = jobs.start(
            route_image,
            "single",
            include_image=include_image,
            prompt=prompt,
            mode=mode,
            quality=quality,
            image_paths=image_paths,
            workflow=workflow,
            width=width,
            height=height,
            negative_prompt=negative_prompt,
            style=style,
            loras=loras,
            model=model,
        )

    await _wait(ctx, job)
    return await _respond(job, include_image)


@mcp.tool(structured_output=False)
async def create_3d(
    prompt: str = "",
    image_paths: list[str] | None = None,
    model: str = "",
    format: str = "glb",
    quality_model: str = "",
    loras: list[str | dict] | None = None,
    negative_prompt: str = "",
    texture: bool = False,
    mesh_path: str = "",
    ctx: Context = None,
):
    """Generate or texture a local 3D model (.glb, .obj or .fbx) from text, image(s) or an existing mesh.

    Generates ONE 3D asset per call, running in the background like create_image: if it
    takes longer than the wait window, returns "RUNNING:" with a job id — poll with
    get_image_job(job_id=...) until finished (and cancel with cancel_image_job only if
    asked). All inputs are validated before touching the GPU or unloading local LLMs.

    Flows (all executed in a single GPU session with intermediate ComfyUI VRAM release):
    1. Direct image-to-3D (pass image_paths, no mesh_path):
       - Single view: image_paths=["/path/to/object.png"] (works on all 6 3D models,
         even on --only-3d installations without 2D models).
       - Multiview: image_paths=["/front.png", "/side.png", ...] representing multiple
         views of the SAME object (supported on multiview models such as trellis-2, up
         to 4 views). Automatic BiRefNet background removal runs whenever an input
         image does not already have a clean alpha channel.
       - Add texture=True to paint untextured geometry (triposg, hi3dgen) or retexture
         a mesh (sf3d, triposr) with SDXL 1.0 + MV-Adapter (i2mv_sdxl) and up to 3
         SDXL style LoRAs.
    2. Text-to-3D (pass prompt without image_paths or mesh_path):
       - Generates a 3D-framed 2D reference image with an installed high-quality 2D
         model, frees ComfyUI VRAM, reconstructs the 3D mesh, and (when texture=True)
         frees 3D VRAM and bakes a coherent UV texture with SDXL 1.0 + MV-Adapter.
    3. Texture an existing 3D mesh (pass mesh_path="/path/to/mesh.glb"):
       - Accepts an existing .glb, .obj or .fbx file (never modified in place) plus a
         prompt (uses t2mv_sdxl directly without requiring a 2D quality model), a
         single style/reference image in image_paths (uses i2mv_sdxl), or both, with
         up to 3 SDXL style LoRAs. Automatically unwraps UVs if missing or invalid.

    model: Installed 3D model name from list_workflows (triposr, sf3d, triposg, hi3dgen,
      trellis-2, pixal3d). Empty uses the default installed 3D model. Omit when passing
      mesh_path. Note: pixal3d is strictly non-commercial / research only; sf3d uses
      Stability AI Community License; trellis-2, sf3d and pixal3d export PBR textures,
      triposr exports vertex colors, and triposg / hi3dgen export untextured geometry
      unless texture=True is set.
    format: "glb" (default, recommended), "obj" (writes .obj + .mtl + PNG textures
      when textured) or "fbx" (binary FBX 7.4).
    quality_model: Installed high-quality 2D model for text-to-3D (empty uses the default;
      omit with image_paths or mesh_path).
    loras: Optional SDXL 1.0 style LoRAs (up to 3). Valid when texture=True, when
      mesh_path is set, or in text-to-3D when quality_model resolves to "sdxl".
    negative_prompt: Optional elements to avoid in 2D reference generation and/or
      MV-Adapter 3D texturing.
    texture: Set True when generating a new 3D model to run the SDXL 1.0 + MV-Adapter
      multiview UV painting stage afterwards (default False).
    mesh_path: Path to an existing .glb, .obj or .fbx file to texture into a new output
      file without modifying the input file.

    Returns the absolute path of the .glb/.obj/.fbx file on the first line. On text-to-3D,
    the second line is "REFERENCE_IMAGE: /path/to/reference.png". Any following "WARNING:"
    lines report non-fatal notices (such as license notices): tell the user every path and
    warning.
    """
    # Validate synchronously before spawning a background job or touching the GPU.
    plan_3d_request(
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
    job = jobs.start(
        route_3d,
        "3d",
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
    await _wait(ctx, job)
    return await _respond(job, False)


def _known_job(job_id):
    job = jobs.get(job_id)

    if job is None:
        known = ", ".join(jobs.known_ids()) or "none"
        raise ValueError(f"There is no image job {job_id!r}. Known jobs: {known}.")

    return job


# Sin salida estructurada: la imagen opcional no cabe en un esquema de texto.
@mcp.tool(structured_output=False)
async def get_image_job(
    job_id: str = "",
    include_image: bool = False,
    ctx: Context = None,
):
    """Wait for an image that create_image reported as RUNNING, and get its result.

    job_id: The id create_image gave. Empty means the latest job, which is how to find
      out what happened to an image if a call was cut off.
    include_image: true also returns the picture of a single image, as in create_image.

    Waits a while and returns the same as create_image: the result (the image path
    first), or another line starting with "RUNNING:" if it is still being made. Then
    call this again; the image is not lost and nothing is generated twice. If the job
    failed, the error says why. If the server that was making it stopped, the error
    says so and what to do.
    """
    job = _known_job(job_id)
    await _wait(ctx, job)
    return await _respond(job, include_image or job.include_image)


@mcp.tool()
async def cancel_image_job(job_id: str = "") -> str:
    """Stop an image that is being generated. Only when the user asks for it.

    job_id: Empty means the latest job. The job ends by itself once it has freed the
    GPU and restored the language models; get_image_job confirms it.
    """
    job = _known_job(job_id)

    if job.status != jobs.RUNNING:
        return f"Image job {job.id} is not running: it is {job.status}."

    if not jobs.cancel(job):
        return (
            f"Image job {job.id} belongs to another ImageHearth server process, which "
            "is the only one that can stop it."
        )

    return f"Cancelling image job {job.id}; it ends once the GPU is released."


@mcp.tool()
def list_workflows() -> list:
    """List the installed models, one item per model. create_image doesn't need this.

    It is checked on every call, so a later setup shows up without a restart. Each item:
    model (the name to pass in create_image(model=...) or create_3d(model=...)),
    capability (fast, high, edit, 3d or 3d_texture), precision, default (true if used when
    you don't pass model), license, commercial_use, seconds (measured time on this GPU,
    when known) and workflow (internal name). 3D items also include output_type ("pbr",
    "basic_texture" or "geometry_only"), multiview (bool), max_references (int), formats
    (["glb", "obj", "fbx"]) and, when special terms apply (such as Pixal3D non-commercial
    or SF3D Community License), license_notice. When 3D mesh texturing is installed, a
    "3d_texture" item ("mv-adapter") reports guides (["text", "image"]), supports_loras,
    formats and (when "sdxl" is not already in high) installed "loras". The SDXL 1.0 item
    (model "sdxl") also has "loras" for create_image / create_3d(loras=[...]). If nothing
    is installed the only item has a next_step saying what to do.
    """
    items = catalog.installed_models()
    tex_3d = catalog.installed_texture_3d()

    if not items and tex_3d is None:
        return [{"next_step": catalog.missing_installation()}]

    found = []
    has_high_sdxl = False

    for item in items:
        entry = {
            "model": item.name,
            "capability": item.capability,
            "precision": item.precision,
            "default": item.default,
            "workflow": item.workflow,
            "license": item.license,
            "commercial_use": item.commercial_use,
        }

        if item.license_notice:
            entry["license_notice"] = item.license_notice

        if item.seconds is not None:
            entry["seconds"] = item.seconds

        if item.capability == "3d":
            entry["output_type"] = item.output_type
            entry["multiview"] = item.multiview
            entry["max_references"] = item.max_references
            entry["formats"] = list(item.formats)

        if item.capability == "high" and item.workflow == loras_module.WORKFLOW:
            entry["loras"] = loras_module.describe_installed()
            has_high_sdxl = True

        found.append(entry)

    if tex_3d is not None:
        tex_entry = {
            "model": tex_3d.name,
            "capability": "3d_texture",
            "precision": tex_3d.precision,
            "installed": True,
            "default": True,
            "workflow": tex_3d.workflows["image"],
            "workflows": dict(tex_3d.workflows),
            "guides": list(tex_3d.guides),
            "supports_loras": tex_3d.supports_loras,
            "formats": list(tex_3d.formats),
            "license": tex_3d.license,
            "commercial_use": tex_3d.commercial_use,
        }

        if not has_high_sdxl:
            tex_entry["loras"] = loras_module.describe_installed()

        if tex_3d.seconds is not None:
            tex_entry["seconds"] = tex_3d.seconds

        found.append(tex_entry)

    return found


@mcp.tool()
async def get_engine_status() -> dict:
    """Check why an image failed: ImageHearth, ComfyUI and local model servers.

    imageengine.status is one of:
    ready: working. busy: an image is being made, wait: imageengine.jobs says which
    (id, stage, seconds) and get_image_job waits for it.
    not_installed: see imageengine.issues, or call setup_status.
    degraded: a problem, see imageengine.issues.
    recovery_required: a session was interrupted (imageengine.session.reason says
    how): call recover_engine.
    imageengine.quality_model is the model quality="high" generates with, its license
    and whether it allows commercial use (null if none is installed).
    memory.mode says how local models are handled: auto, off or manual.
    """
    return await asyncio.to_thread(get_status)


@mcp.tool()
async def ensure_comfyui() -> str:
    """Start ComfyUI when get_engine_status says it is stopped.

    create_image starts it by itself, so this is rarely needed. If ComfyUI is not
    installed, the error names the command that installs it.
    """
    await asyncio.to_thread(orchestrator.ensure_comfyui)
    return f"ComfyUI is ready at {config.COMFY_API}"


@mcp.tool()
async def recover_engine() -> dict:
    """Fix an interrupted session. Only when get_engine_status says recovery_required.

    Releases ComfyUI and restores the language models that were unloaded.
    Never reloads them while ComfyUI may still hold the GPU memory.
    """
    return await asyncio.to_thread(orchestrator.recover)


@mcp.tool()
async def setup_status() -> dict:
    """Show what is installed, what is missing, and the progress of an installation.

    Lists each profile with its download size, licenses and whether it suits this
    hardware. models has, per capability (fast, high = quality, edit), every model of the
    catalog with its precisions: download size, measured seconds per image for this GPU
    level, GPU memory and RAM use, license, commercial use, whether it fits this GPU, which
    one is recommended, and which are installed (and the default). installed_models
    summarizes what is installed. loras lists the style LoRAs for SDXL 1.0 (name,
    description, category, size, license) and which are installed. install_folder has the
    usual install folder, the disks found with their free space and, if installed, the
    current folder. Nothing is changed or downloaded.
    """
    # Se importa al usarse: el arranque del servidor no carga el provisioner.
    from imagehearth_mcp.provisioner import agent_setup

    return await asyncio.to_thread(agent_setup.status)


@mcp.tool()
async def setup_start(
    profile: str,
    accept_licenses: bool,
    existing_comfyui: str = "",
    quality_model: str = "",
    install_dir: str = "",
    loras: list[str] | None = None,
    fast_models: list[str] | None = None,
    quality_models: list[str] | None = None,
    edit_models: list[str] | None = None,
    models_3d: list[str] | None = None,
    only_3d: bool = False,
    texture_3d: bool | None = None,
) -> dict:
    """Install ComfyUI and models. Downloads many GB: ask the user first.

    Before calling this, tell the user the profile (or only_3d=True), models, texture_3d
    (if enabled, including its net download cost from setup_status), size, licenses and
    any license_notice (such as Pixal3D's non-commercial restriction) shown by
    setup_status, and wait for their clear yes. Never decide for them.
    profile: A profile from setup_status ("fast", "quality", "full"), or "3d" / "" when
      only_3d=True. Experimental profiles are refused.
    accept_licenses: true only if the user accepted the licenses.
    existing_comfyui: Folder of a ComfyUI to reuse, if setup_status found one and
      the user wants it. Empty installs a separate one.
    fast_models, quality_models, edit_models, models_3d: The models to have for each
      capability, as names from setup_status "models" with an optional precision
      ("klein-4b", "qwen-image:q4_k_m", "trellis-2:int8"). The first of each list is the
      default. models_3d is optional on any 2D profile (and required or defaulted to the
      recommended 3D model when only_3d=True unless texture_3d=True with models_3d=["none"]);
      models_3d=["none"] removes installed 3D models. On an existing installation a list
      fixes the set of that capability: missing models are downloaded and verified first,
      then unlisted ones are deleted, so include the installed ones the user wants to keep.
    only_3d: true installs or updates only ComfyUI and 3D models (and optional texture_3d)
      without requiring or downloading 2D models (keeping any previously installed 2D
      models untouched).
    texture_3d: true installs the SDXL 1.0 + MV-Adapter 3D mesh texturing module (sharing
      sdxl_base if already installed or chosen in quality_models); false removes it (while
      keeping sdxl_base and LoRAs if sdxl remains in quality_models); None keeps the
      current state.
    quality_model: One quality model name, from earlier versions. Same as
      quality_models=[name].
    install_dir: Absolute folder where ComfyUI and the models go (ComfyUI ends up in
      install_dir/comfyui), if the user chose one from setup_status's install_folder.
      Empty uses the usual place.
    loras: With sdxl among the quality models OR texture_3d=True: the style LoRAs to
      install, by name from setup_status (or ["all"]), as the user chose.
    Returns at once, with the models used and any GPU fit or license notice: tell the
    user. The installation continues even if you disconnect; follow it with setup_status.
    """
    from imagehearth_mcp.provisioner import agent_setup

    return await asyncio.to_thread(
        agent_setup.start,
        profile,
        accept_licenses,
        existing_comfyui,
        quality_model,
        install_dir,
        loras,
        fast_models,
        quality_models,
        edit_models,
        models_3d,
        only_3d,
        texture_3d,
    )
