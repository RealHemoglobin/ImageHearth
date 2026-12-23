import io
import os
import re
import shutil
import time
import uuid

import requests
from PIL import Image

from imagehearth_mcp.engine import config
from imagehearth_mcp.engine.log import get_logger
from imagehearth_mcp.platform import files

log = get_logger("comfyui")


def submit(workflow):
    response = requests.post(
        f"{config.COMFY_API}/prompt",
        json={"prompt": workflow},
        timeout=60,
    )

    if response.status_code == 400:
        raise RuntimeError(f"ComfyUI rejected the workflow: {_rejection(response)}")

    response.raise_for_status()
    result = response.json()

    if "prompt_id" not in result:
        raise RuntimeError(f"ComfyUI did not accept the workflow: {result}")

    return result["prompt_id"]


def wait_for_image(prompt_id, timeout, on_poll=None):
    """Espera al trabajo y devuelve la primera imagen de salida."""
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        response = requests.get(
            f"{config.COMFY_API}/history/{prompt_id}",
            timeout=15,
        )
        response.raise_for_status()

        history = response.json().get(prompt_id)

        if history:
            status = history.get("status", {})

            if status.get("status_str") == "error":
                raise RuntimeError(f"ComfyUI error: {_execution_error(status)}")

            if status.get("completed"):
                for node in history.get("outputs", {}).values():
                    for image in node.get("images", []):
                        if image.get("type") == "output":
                            return image

                raise RuntimeError("ComfyUI finished without producing images.")

        if on_poll:
            on_poll()

        time.sleep(config.POLL_INTERVAL)

    raise TimeoutError(f"ComfyUI did not finish within the {timeout} seconds available.")


def download_image(image, destination):
    """Descarga y verifica la imagen antes de publicarla en su destino."""
    response = requests.get(
        f"{config.COMFY_API}/view",
        params={
            "filename": image["filename"],
            "subfolder": image.get("subfolder", ""),
            "type": "output",
        },
        timeout=120,
    )
    response.raise_for_status()

    try:
        with Image.open(io.BytesIO(response.content)) as picture:
            picture.verify()
    except Exception as error:
        raise RuntimeError(
            f"ComfyUI returned an invalid image: {error}"
        ) from error

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{uuid.uuid4().hex}.tmp")

    try:
        temporary.write_bytes(response.content)
        files.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)

    return destination


def remove_output_copy(image):
    """Borra de ComfyUI/output la copia de una imagen ya guardada."""
    subfolder = image.get("subfolder", "")

    if subfolder != config.COMFY_SUBFOLDER:
        return

    filename = os.path.basename(image["filename"])
    (config.COMFY_DIR / "output" / subfolder / filename).unlink(missing_ok=True)


def wait_for_3d(prompt_id, timeout, on_poll=None):
    """Espera al trabajo 3D y devuelve el descriptor del artefacto exportado."""
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        response = requests.get(
            f"{config.COMFY_API}/history/{prompt_id}",
            timeout=15,
        )
        response.raise_for_status()

        history = response.json().get(prompt_id)

        if history:
            status = history.get("status", {})

            if status.get("status_str") == "error":
                raise RuntimeError(f"ComfyUI error: {_execution_error(status)}")

            if status.get("completed"):
                for node in history.get("outputs", {}).values():
                    for key in ("3d", "result"):
                        for item in node.get(key, ()):
                            if isinstance(item, dict) and item.get("type") == "output":
                                return item

                raise RuntimeError("ComfyUI finished without producing a 3D model.")

        if on_poll:
            on_poll()

        time.sleep(config.POLL_INTERVAL)

    raise TimeoutError(f"ComfyUI did not finish within the {timeout} seconds available.")


def _fetch_output_bytes(filename, subfolder):
    response = requests.get(
        f"{config.COMFY_API}/view",
        params={
            "filename": filename,
            "subfolder": subfolder,
            "type": "output",
        },
        timeout=120,
    )
    response.raise_for_status()
    return response.content


def _verify_3d_bytes(data, fmt):
    if fmt == "glb":
        if len(data) < 28 or data[:4] != b"glTF":
            raise RuntimeError("ComfyUI returned an invalid GLB file (missing glTF header).")

        return

    if fmt == "fbx":
        if len(data) < 27 or not data.startswith(b"Kaydara FBX Binary  \x00"):
            raise RuntimeError("ComfyUI returned an invalid binary FBX file.")

        return

    if fmt == "obj":
        text = data.decode("utf-8", errors="replace")

        if "\nv " not in f"\n{text}" or "\nf " not in f"\n{text}":
            raise RuntimeError("ComfyUI returned an empty or invalid OBJ mesh.")

        return

    raise RuntimeError(f"Unsupported 3D format: {fmt!r}")


def _atomic_write_bytes(destination, payload):
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{uuid.uuid4().hex}.tmp")

    try:
        temporary.write_bytes(payload)
        files.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def download_3d(artifact, destination):
    """Descarga y verifica el archivo 3D (y sus acompañantes .mtl/.png en OBJ) atómicamente."""
    subfolder = artifact.get("subfolder", "")
    main_name = artifact["filename"]
    fmt = (artifact.get("format") or destination.suffix.lstrip(".")).lower()
    raw = _fetch_output_bytes(main_name, subfolder)
    _verify_3d_bytes(raw, fmt)

    companions = list(artifact.get("companions") or ())

    if fmt == "obj" and companions:
        source_stem = os.path.splitext(os.path.basename(main_name))[0]
        target_stem = destination.stem
        rename_map = {}
        companion_blobs = {}

        for comp_name in companions:
            base_comp = os.path.basename(comp_name)

            if base_comp.startswith(source_stem):
                new_comp = target_stem + base_comp[len(source_stem) :]
            else:
                new_comp = f"{target_stem}_{base_comp}"

            rename_map[base_comp] = new_comp
            companion_blobs[base_comp] = _fetch_output_bytes(comp_name, subfolder)

        for old_comp, blob in companion_blobs.items():
            new_comp = rename_map[old_comp]

            if new_comp.lower().endswith(".mtl"):
                mtl_text = blob.decode("utf-8", errors="replace")

                for src, dst in rename_map.items():
                    mtl_text = mtl_text.replace(src, dst)

                blob = mtl_text.encode("utf-8")
            elif new_comp.lower().endswith(".png"):
                with Image.open(io.BytesIO(blob)) as pic:
                    pic.verify()

            _atomic_write_bytes(destination.with_name(new_comp), blob)

        obj_text = raw.decode("utf-8")

        for src, dst in rename_map.items():
            obj_text = obj_text.replace(src, dst)

        raw = obj_text.encode("utf-8")

    _atomic_write_bytes(destination, raw)
    return destination


def remove_3d_output_copy(artifact):
    """Borra de ComfyUI/output el archivo 3D temporal y sus acompañantes."""
    subfolder = artifact.get("subfolder", "")

    if subfolder != config.COMFY_SUBFOLDER:
        return

    names = [artifact["filename"], *(artifact.get("companions") or ())]

    for name in names:
        (config.COMFY_DIR / "output" / subfolder / os.path.basename(name)).unlink(
            missing_ok=True
        )


def run_input_subfolder(run_id):
    return f"{config.COMFY_SUBFOLDER}/{run_id}"


def remove_run_inputs(run_id):
    """Borra únicamente las referencias subidas por esta ejecución."""
    if not re.fullmatch(r"[0-9a-f]+", run_id or ""):
        return

    folder = config.COMFY_DIR / "input" / config.COMFY_SUBFOLDER / run_id

    if folder.exists():
        shutil.rmtree(folder)


def queue_prompt_ids():
    response = requests.get(f"{config.COMFY_API}/queue", timeout=10)
    response.raise_for_status()
    data = response.json()

    return {
        "running": [item[1] for item in data.get("queue_running", [])],
        "pending": [item[1] for item in data.get("queue_pending", [])],
    }


def cancel(prompt_id):
    """Cancela solo el trabajo indicado y espera a que abandone la cola."""
    queue = queue_prompt_ids()

    if prompt_id in queue["pending"]:
        requests.post(
            f"{config.COMFY_API}/queue",
            json={"delete": [prompt_id]},
            timeout=10,
        ).raise_for_status()

    if prompt_id in queue["running"]:
        log.warning("Interrupting job %s", prompt_id)
        requests.post(
            f"{config.COMFY_API}/interrupt",
            json={"prompt_id": prompt_id},
            timeout=10,
        ).raise_for_status()

    deadline = time.monotonic() + config.CANCEL_TIMEOUT

    while time.monotonic() < deadline:
        queue = queue_prompt_ids()

        if prompt_id not in queue["running"] + queue["pending"]:
            return True

        time.sleep(config.POLL_INTERVAL)

    return False


class StatusNodeMissing(RuntimeError):
    """El nodo imagehearth_status no está instalado o es una versión antigua."""


def status_node():
    """Datos del nodo imagehearth_status; StatusNodeMissing si no sirve."""
    response = requests.get(
        f"{config.COMFY_API}{config.STATUS_ROUTE}",
        timeout=10,
    )

    if response.status_code == 404:
        raise StatusNodeMissing(
            f"The {config.STATUS_NODE} node is not installed in ComfyUI."
        )

    response.raise_for_status()
    data = response.json()

    if data.get("version", 0) < config.STATUS_NODE_VERSION:
        raise StatusNodeMissing(
            f"The {config.STATUS_NODE} node in ComfyUI is outdated "
            f"(version {data.get('version')}, expected {config.STATUS_NODE_VERSION})."
        )

    return data


def free_models(timeout=None):
    """Pide liberar la VRAM y espera a que ComfyUI lo confirme.

    Lanza StatusNodeMissing si no hay nodo con el que confirmarlo.
    """
    timeout = config.FREE_TIMEOUT if timeout is None else timeout

    response = requests.post(
        f"{config.COMFY_API}/free",
        json={"unload_models": True, "free_memory": True},
        timeout=60,
    )
    response.raise_for_status()

    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        data = status_node()
        models = data.get("loaded_models", [])

        if data.get("models_loaded") == 0 and not models:
            return

        log.info("Waiting for ComfyUI to release models: %s", models)
        time.sleep(config.POLL_INTERVAL)

    raise RuntimeError("ComfyUI did not confirm that all its models were unloaded.")


def _rejection(response):
    try:
        data = response.json()
    except ValueError:
        return response.text[:500]

    details = [data.get("error", {}).get("message", "Invalid request")]

    for node_id, node in data.get("node_errors", {}).items():
        for error in node.get("errors", []):
            details.append(
                f"node {node_id} ({node.get('class_type')}): "
                f"{error.get('message')} {error.get('details', '')}".strip()
            )

    return "; ".join(details)


def _execution_error(status):
    for message in status.get("messages", []):
        if isinstance(message, list) and message[0] == "execution_error":
            detail = message[1]
            return (
                f"node {detail.get('node_id')} ({detail.get('node_type')}): "
                f"{detail.get('exception_message', '').strip()}"
            )

    return str(status)
