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


def _synthetic_untextured_glb(folder):
    """Minimal valid untextured triangle cube GLB for texture-only smoke tests."""
    import json

    verts = [
        -0.4, -0.4, -0.4,  0.4, -0.4, -0.4,  0.4,  0.4, -0.4, -0.4,  0.4, -0.4,
        -0.4, -0.4,  0.4,  0.4, -0.4,  0.4,  0.4,  0.4,  0.4, -0.4,  0.4,  0.4,
    ]
    indices = [
        0, 2, 1, 0, 3, 2,  4, 5, 6, 4, 6, 7,  0, 1, 5, 0, 5, 4,
        2, 3, 7, 2, 7, 6,  0, 4, 7, 0, 7, 3,  1, 2, 6, 1, 6, 5,
    ]
    v_bin = struct.pack(f"<{len(verts)}f", *verts)
    i_bin = struct.pack(f"<{len(indices)}H", *indices)
    bin_chunk = v_bin + i_bin
    bin_pad = (4 - (len(bin_chunk) % 4)) % 4
    bin_chunk += b"\x00" * bin_pad

    gltf = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [
            {
                "primitives": [
                    {
                        "attributes": {"POSITION": 0},
                        "indices": 1,
                    }
                ]
            }
        ],
        "buffers": [{"byteLength": len(bin_chunk)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(v_bin)},
            {"buffer": 0, "byteOffset": len(v_bin), "byteLength": len(i_bin)},
        ],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5126,
                "count": 8,
                "type": "VEC3",
                "min": [-0.4, -0.4, -0.4],
                "max": [0.4, 0.4, 0.4],
            },
            {
                "bufferView": 1,
                "componentType": 5123,
                "count": len(indices),
                "type": "SCALAR",
            },
        ],
    }
    json_bytes = json.dumps(gltf).encode("utf-8")
    json_pad = (4 - (len(json_bytes) % 4)) % 4
    json_chunk = json_bytes + (b" " * json_pad)
    total = 12 + 8 + len(json_chunk) + 8 + len(bin_chunk)
    glb = (
        struct.pack("<4sII", b"glTF", 2, total)
        + struct.pack("<II", len(json_chunk), 0x4E4F534A)
        + json_chunk
        + struct.pack("<II", len(bin_chunk), 0x004E4942)
        + bin_chunk
    )
    path = Path(folder) / "smoke_mesh.glb"
    path.write_bytes(glb)
    return path


def main():
    from imagehearth_mcp.engine import catalog
    from imagehearth_mcp.engine.image_router import create_image
    from imagehearth_mcp.engine.mesh_router import create_3d

    try:
        if catalog.installed_models("fast"):
            print(create_image(PROMPT, mode="generate", width=SIZE, height=SIZE))
        elif catalog.installed_models("3d"):
            with tempfile.TemporaryDirectory() as folder:
                ref = _synthetic_rgba_reference(folder)
                print(create_3d(image_paths=[str(ref)], format="glb"))
        elif catalog.installed_texture_3d() is not None:
            with tempfile.TemporaryDirectory() as folder:
                mesh_in = _synthetic_untextured_glb(folder)
                print(create_3d(mesh_path=str(mesh_in), prompt=PROMPT, format="glb"))
        elif catalog.installed_models("high"):
            print(create_image(PROMPT, mode="generate", quality="high", width=SIZE, height=SIZE))
        else:
            print(create_image(PROMPT, mode="generate", width=SIZE, height=SIZE))
    except Exception as error:
        print(str(error).replace("\n", " "), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
