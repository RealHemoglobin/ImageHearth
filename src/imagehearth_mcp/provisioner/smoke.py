"""Prueba de humo: una imagen pequeña a través del motor real.

Corre en un proceso aparte porque `config` se calcula al importarse y setup
acaba de escribir `config.toml`.
"""

import struct
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, UnidentifiedImageError

from imagehearth_mcp.provisioner import ProvisionError

SIZE = 512
TIMEOUT = 1800
PROMPT = "a red bicycle on a beach"

# Primera coincidencia: indicio en el error -> capa afectada.
LAYERS = (
    ("not found in", "ComfyUI"),
    ("Python not found", "ComfyUI environment"),
    ("exited at startup", "ComfyUI environment"),
    ("did not respond", "ComfyUI"),
    ("Port ", "port"),
    ("safetensors", "models"),
    (".gguf", "models"),
    ("is not installed", "models"),
    ("out of memory", "GPU"),
    ("CUDA", "GPU"),
    ("MPS", "GPU"),
)


def affected_layer(message):
    for hint, layer in LAYERS:
        if hint in message:
            return layer

    return "engine"


def _verify_glb(path):
    data = path.read_bytes()

    if len(data) < 28 or data[:4] != b"glTF":
        raise ValueError("missing glTF binary header")

    version, total_len, chunk_len, chunk_type = struct.unpack("<IIII", data[4:20])

    if version != 2 or total_len != len(data) or chunk_type != 0x4E4F534A or chunk_len <= 0:
        raise ValueError("corrupt GLB chunk layout")


def run_smoke(run=subprocess.run):
    """Genera la imagen (o malla 3D en --only-3d) y devuelve su ruta tras verificarla."""
    print("Generating a test asset...")

    try:
        result = run(
            [sys.executable, "-m", "imagehearth_mcp.provisioner.smoke"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise ProvisionError(
            f"The test generation failed in the engine layer: {error}. "
            "Run `imagehearth-mcp doctor` for details."
        ) from error

    if result.returncode != 0:
        lines = (result.stderr or "").strip().splitlines()
        message = lines[-1] if lines else f"exit code {result.returncode}"
        raise ProvisionError(
            f"The test generation failed in the {affected_layer(message)} layer: {message} "
            "Run `imagehearth-mcp doctor` for details."
        )

    lines = result.stdout.strip().splitlines()
    path = Path(lines[0]) if lines else None

    try:
        if path is not None and path.suffix.lower() == ".glb":
            _verify_glb(path)
        else:
            with Image.open(path) as image:
                image.verify()
    except (OSError, TypeError, AttributeError, ValueError, UnidentifiedImageError) as error:
        raise ProvisionError(
            f"The test output at {path} is not valid: {error}. "
            "Run `imagehearth-mcp doctor` for details."
        ) from error

    return path


def _synthetic_rgba_reference(folder):
    """Simple shaded RGBA object on a transparent background for --only-3d smoke tests."""
    image = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.ellipse((48, 48, 208, 208), fill=(195, 70, 55, 255), outline=(90, 25, 20, 255), width=4)
    draw.ellipse((80, 72, 136, 120), fill=(245, 160, 140, 255))
    path = Path(folder) / "smoke_ref.png"
    image.save(path, format="PNG")
    return path


def main():
    from imagehearth_mcp.engine import catalog
    from imagehearth_mcp.engine.image_router import create_image
    from imagehearth_mcp.engine.mesh_router import create_3d

    try:
        if catalog.installed_models("fast") or catalog.installed_models("high"):
            print(create_image(PROMPT, mode="generate", width=SIZE, height=SIZE))
        else:
            with tempfile.TemporaryDirectory() as folder:
                ref = _synthetic_rgba_reference(folder)
                print(create_3d(image_paths=[str(ref)], format="glb"))
    except Exception as error:
        print(str(error).replace("\n", " "), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
