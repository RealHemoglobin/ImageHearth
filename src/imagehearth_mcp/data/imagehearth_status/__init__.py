"""ImageHearth first-party ComfyUI extension: status route + offline 3D helpers & exporter."""

import copy
import io
import json
import os
import shutil
import struct
import zlib

from aiohttp import web
from PIL import Image
import numpy as np
import torch
from torch import nn
import torch.nn.functional as F

import comfy.model_management
import folder_paths
from comfy_api.latest import Types
from comfy_extras.nodes_mesh_io import Get3DComponents
from comfy_extras.nodes_save_3d import get_mesh_batch_item, mesh_item_to_glb_bytes
from server import PromptServer

# Debe coincidir con STATUS_NODE_VERSION de imagehearth_mcp.engine.config.
VERSION = 2


async def imagehearth_status(request):
    models = comfy.model_management.loaded_models()

    return web.json_response({
        "version": VERSION,
        "models_loaded": len(models),
        "loaded_models": [
            {
                "class": model.__class__.__name__,
            }
            for model in models
        ],
    })


def _model_roots(category):
    roots = []

    if category in folder_paths.folder_names_and_paths:
        roots.extend(folder_paths.get_folder_paths(category))

    default = os.path.join(folder_paths.models_dir, category)

    if default not in roots:
        roots.append(default)

    return roots


def _find_model_dir(category, subdir, marker_file):
    for root in _model_roots(category):
        candidate = os.path.join(root, subdir)

        if os.path.isfile(os.path.join(candidate, marker_file)):
            return candidate

    raise FileNotFoundError(
        f"Local model directory '{category}/{subdir}' (expected {marker_file}) was not found "
        f"in {_model_roots(category)}."
    )


class _Dinov2WithRegistersAdapter(nn.Module):
    """Offline HuggingFace Dinov2WithRegistersModel matching facebookresearch/dinov2's API."""

    def __init__(self, backbone):
        super().__init__()
        self.backbone = backbone

    def forward(self, x, is_training=False):
        hidden = self.backbone.embeddings(x)
        unnormed = self.backbone.encoder(hidden).last_hidden_state

        if is_training:
            return {"x_prenorm": unnormed}

        return self.backbone.layernorm(unnormed)[:, 0]


def _load_local_dinov2_vitl14_reg():
    from transformers import Dinov2WithRegistersModel

    local_dir = _find_model_dir("classifiers", "dinov2-with-registers-large", "model.safetensors")
    backbone = Dinov2WithRegistersModel.from_pretrained(local_dir, local_files_only=True)
    return _Dinov2WithRegistersAdapter(backbone).eval()


_ORIG_TORCH_HUB_LOAD = torch.hub.load


def _guarded_torch_hub_load(repo_or_dir, model, *args, **kwargs):
    if "dinov2" in str(repo_or_dir) and model == "dinov2_vitl14_reg":
        return _load_local_dinov2_vitl14_reg()

    return _ORIG_TORCH_HUB_LOAD(repo_or_dir, model, *args, **kwargs)


torch.hub.load = _guarded_torch_hub_load


class ImageHearthAnyType(str):
    def __ne__(self, _other):
        return False


ANY_TYPE = ImageHearthAnyType("*")


class ImageHearthLoadHi3DGen:
    """Offline loader for Hi3DGen (YOSO normal bridge + TRELLIS-normal) across extra_model_paths."""

    CATEGORY = "imagehearth/3d"
    FUNCTION = "load"
    RETURN_TYPES = ("YOSOPIPE", "TRELLIS_MODEL")
    RETURN_NAMES = ("yoso_pipeline", "trellis_model")

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "yoso_model": (["yoso-normal-v1-8-1"],),
                "trellis_model": (["trellis-normal-v0-1"],),
                "dinov2_model": (["dinov2_vitl14_reg"],),
            }
        }

    def load(self, yoso_model, trellis_model, dinov2_model):
        import safetensors.torch
        from accelerate import init_empty_weights
        from accelerate.utils import set_module_tensor_to_device
        from diffusers.models import AutoencoderKL, UNet2DConditionModel

        from stablex.controlnetvae import ControlNetVAEModel
        from stablex.pipeline_yoso import YosoPipeline
        from trellis.backend_config import set_attention_backend, set_sparse_backend
        from trellis.pipelines.trellis_image_to_3d import TrellisImageTo3DPipeline
        import trellis_model_manager

        device = comfy.model_management.get_torch_device()
        offload_device = comfy.model_management.unet_offload_device()

        yoso_dir = _find_model_dir("diffusers", yoso_model, "model_index.json")
        trellis_dir = _find_model_dir("checkpoints", trellis_model, "pipeline.json")

        with open(os.path.join(yoso_dir, "unet", "config.json"), encoding="utf-8") as handle:
            unet_cfg = json.load(handle)

        with init_empty_weights():
            unet = UNet2DConditionModel(**unet_cfg)

        unet_sd = safetensors.torch.load_file(
            os.path.join(yoso_dir, "unet", "diffusion_pytorch_model.fp16.safetensors")
        )

        for name, _ in unet.named_parameters():
            set_module_tensor_to_device(
                unet, name, device=offload_device, dtype=torch.float16, value=unet_sd[name]
            )

        vae = AutoencoderKL.from_pretrained(
            yoso_dir,
            subfolder="vae",
            variant="fp16",
            torch_dtype=torch.float16,
            local_files_only=True,
        ).to(offload_device)
        controlnet = ControlNetVAEModel.from_pretrained(
            yoso_dir,
            subfolder="controlnet",
            variant="fp16",
            torch_dtype=torch.float16,
            local_files_only=True,
        ).to(offload_device)
        yoso_pipe = YosoPipeline(unet=unet, vae=vae, controlnet=controlnet)

        set_attention_backend("xformers")
        set_sparse_backend("spconv", "implicit_gemm")

        saved_load_dinov2 = trellis_model_manager.TrellisModelManager.load_dinov2

        def _offline_load_dinov2(manager_self, _name):
            dino = _load_local_dinov2_vitl14_reg().to(manager_self.device).half()
            return dino

        trellis_model_manager.TrellisModelManager.load_dinov2 = _offline_load_dinov2

        try:
            trellis_pipe = TrellisImageTo3DPipeline.from_pretrained(
                trellis_dir, dinov2_model=dinov2_model
            )
        finally:
            trellis_model_manager.TrellisModelManager.load_dinov2 = saved_load_dinov2

        trellis_pipe._device = device

        if device.type == "cuda":
            if hasattr(trellis_pipe, "cuda"):
                trellis_pipe.cuda()

            if hasattr(trellis_pipe, "half"):
                trellis_pipe.half()

            # Keep submodels in _models_cpu between stages to minimize peak VRAM.
            trellis_pipe.unload_models(list(trellis_pipe.models.keys()))

        return (yoso_pipe, trellis_pipe)


def _triposr_foreground(image, mask):
    rgb = image[..., :3].float().clamp(0.0, 1.0)

    if mask is not None:
        alpha = mask.float().clamp(0.0, 1.0)

        if alpha.shape[-2:] != rgb.shape[:2]:
            alpha = F.interpolate(
                alpha[None, None], size=rgb.shape[:2], mode="bilinear", align_corners=False
            )[0, 0]
    elif image.shape[-1] == 4:
        alpha = image[..., 3].float().clamp(0.0, 1.0)
    else:
        alpha = torch.ones(rgb.shape[:2], device=rgb.device, dtype=rgb.dtype)

    return rgb, alpha


def _triposr_prepare_image(rgb, alpha):
    y, x = torch.where(alpha > alpha.max() * 0.01)

    if not len(y):
        raise ValueError("Empty TripoSR foreground")

    data = ((rgb - 0.5) * alpha[..., None]).movedim(-1, 0)
    crop = data[:, y.min() : y.max() + 1, x.min() : x.max() + 1]
    h, w = crop.shape[-2:]
    side = int(max(h, w) / 0.85)
    dy, dx = (side - h) // 2, (side - w) // 2
    padded = F.pad(crop, (dx, side - w - dx, dy, side - h - dy)) + 0.5
    return F.interpolate(padded[None], (512, 512), mode="bilinear", align_corners=False, antialias=True)


class ImageHearthTripoSRColor:
    """Samples TripoSR triplane RGB colors at the mesh vertices after mesh cleanup."""

    CATEGORY = "imagehearth/3d"
    FUNCTION = "paint"
    RETURN_TYPES = ("MESH",)
    RETURN_NAMES = ("mesh",)

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "model": ("TRIPOSR_MODEL",),
                "image": ("IMAGE",),
                "mesh": ("MESH",),
            },
            "optional": {
                "mask": ("MASK",),
            },
        }

    @torch.inference_mode()
    def paint(self, model, image, mesh, mask=None):
        device = comfy.model_management.get_torch_device()
        verts, _faces, *_ = get_mesh_batch_item(mesh, 0)

        if verts.shape[0] == 0:
            return (mesh,)

        mask_item = mask[0] if mask is not None and mask.ndim == 3 else mask
        rgb, alpha = _triposr_foreground(image[0], mask_item)
        prepared = _triposr_prepare_image(rgb, alpha).to(device)

        try:
            model.to(device)
            planes = model.planes(prepared, comfy.model_management.throw_exception_if_processing_interrupted)
            v = verts.to(device).float()
            # Inverse of vendor/triposr surface() mapping: (vx, vy, vz) = (gy, gz, gx) * 0.87.
            gx = (v[:, 2] / 0.87).clamp(-1.0, 1.0)
            gy = (v[:, 0] / 0.87).clamp(-1.0, 1.0)
            gz = (v[:, 1] / 0.87).clamp(-1.0, 1.0)

            chunks = []

            for start in range(0, v.shape[0], 65536):
                end = min(start + 65536, v.shape[0])
                x, y, z = gx[start:end], gy[start:end], gz[start:end]
                grid = torch.stack((x, y, x, z, y, z), 0).reshape(3, 2, -1).transpose(1, 2)
                features = F.grid_sample(planes, grid[:, None], align_corners=False).reshape(120, -1).T
                srgb = torch.sigmoid(model.decoder.layers(features)[:, 1:4]).clamp(0.0, 1.0)
                # ComfyUI Types.MESH stores vertex_colors in linear RGB (matching PaintMesh).
                chunks.append(torch.pow(srgb, 2.2).cpu())

            linear_colors = torch.cat(chunks, dim=0).unsqueeze(0)
        finally:
            model.to("cpu")
            comfy.model_management.soft_empty_cache()

        colored = copy.copy(mesh)
        colored.vertex_colors = linear_colors
        return (colored,)


class ImageHearthToComfyMesh:
    """Normalizes MESH, File3D, trimesh lists (SF3D) or output GLB paths (Hi3DGen) to Types.MESH."""

    CATEGORY = "imagehearth/3d"
    FUNCTION = "convert"
    RETURN_TYPES = ("MESH",)
    RETURN_NAMES = ("mesh",)

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "source": (ANY_TYPE,),
            }
        }

    def convert(self, source):
        if isinstance(source, Types.MESH):
            return (source,)

        if isinstance(source, Types.File3D):
            return (Get3DComponents.execute(source)[0],)

        if isinstance(source, str):
            out_root = os.path.abspath(folder_paths.get_output_directory())
            candidate = source if os.path.isabs(source) else os.path.join(out_root, source)
            resolved = os.path.abspath(candidate)

            if not os.path.isfile(resolved):
                raise FileNotFoundError(f"3D output file not found: {resolved}")

            with open(resolved, "rb") as handle:
                glb_bytes = handle.read()

            # Clean temporary folder created inside ComfyUI/output by IF_TrellisImageTo3D.
            if resolved.startswith(out_root + os.sep):
                parent = os.path.dirname(resolved)

                try:
                    os.remove(resolved)

                    if parent != out_root and not os.listdir(parent):
                        shutil.rmtree(parent, ignore_errors=True)
                except OSError:
                    pass

            file3d = Types.File3D(io.BytesIO(glb_bytes), file_format="glb")
            return (Get3DComponents.execute(file3d)[0],)

        import trimesh
        from trimesh.exchange import gltf

        item = source[0] if isinstance(source, (list, tuple)) and source else source

        if isinstance(item, (trimesh.Trimesh, trimesh.Scene)):
            scene = item if isinstance(item, trimesh.Scene) else trimesh.Scene(item)
            glb_bytes = gltf.export_glb(scene, include_normals=True)
            file3d = Types.File3D(io.BytesIO(glb_bytes), file_format="glb")
            return (Get3DComponents.execute(file3d)[0],)

        raise TypeError(f"Unsupported 3D mesh output type: {type(source)!r}")


def _mesh_png_bytes(tensor_batch, index=0, channel=None):
    if tensor_batch is None:
        return None

    arr = tensor_batch[index].detach().float().clamp(0.0, 1.0).cpu().numpy()

    if channel is not None:
        gray = (arr[..., channel] * 255.0).round().astype(np.uint8)
        image = Image.fromarray(gray, mode="L")
    else:
        rgb = (arr[..., :3] * 255.0).round().astype(np.uint8)
        image = Image.fromarray(rgb, mode="RGB")

    buf = io.BytesIO()
    image.save(buf, format="PNG", compress_level=4)
    return buf.getvalue()


def _write_obj_bundle(mesh, folder, base_stem):
    verts, faces, colors, uvs, normals = get_mesh_batch_item(mesh, 0)
    v_np = verts.detach().cpu().numpy().astype(np.float32)
    f_np = faces.detach().cpu().numpy().astype(np.int64)
    uv_np = uvs.detach().cpu().numpy().astype(np.float32) if uvs is not None else None
    n_np = normals.detach().cpu().numpy().astype(np.float32) if normals is not None else None
    c_np = None

    if colors is not None:
        # Convert linear RGB stored on ComfyUI Types.MESH back to sRGB for OBJ vertex colors.
        lin = np.clip(colors.detach().cpu().numpy().astype(np.float32)[..., :3], 0.0, 1.0)
        c_np = np.power(lin, 1.0 / 2.2)

    has_uv = uv_np is not None and uv_np.shape[0] == v_np.shape[0]
    has_n = n_np is not None and n_np.shape[0] == v_np.shape[0]
    base_png = _mesh_png_bytes(getattr(mesh, "texture", None)) if has_uv else None
    mr_tensor = getattr(mesh, "metallic_roughness", None) if has_uv else None
    nm_png = _mesh_png_bytes(getattr(mesh, "normal_map", None)) if has_uv else None

    companions = []
    lines = ["# Generated by ImageHearth"]

    if base_png is not None:
        mtl_name = f"{base_stem}.mtl"
        tex_name = f"{base_stem}_basecolor.png"
        with open(os.path.join(folder, tex_name), "wb") as handle:
            handle.write(base_png)
        companions.append(tex_name)

        mtl_lines = [
            "# Generated by ImageHearth",
            "newmtl material_0",
            "Ka 1.000 1.000 1.000",
            "Kd 1.000 1.000 1.000",
            "Ks 0.000 0.000 0.000",
            "d 1.0",
            "illum 2",
            f"map_Kd {tex_name}",
        ]

        if mr_tensor is not None:
            rough_png = _mesh_png_bytes(mr_tensor, channel=1)
            metal_png = _mesh_png_bytes(mr_tensor, channel=2)

            if rough_png is not None:
                rough_name = f"{base_stem}_roughness.png"
                with open(os.path.join(folder, rough_name), "wb") as handle:
                    handle.write(rough_png)
                companions.append(rough_name)
                mtl_lines.append(f"map_Pr {rough_name}")

            if metal_png is not None:
                metal_name = f"{base_stem}_metallic.png"
                with open(os.path.join(folder, metal_name), "wb") as handle:
                    handle.write(metal_png)
                companions.append(metal_name)
                mtl_lines.append(f"map_Pm {metal_name}")

            if getattr(mesh, "occlusion_in_mr", False):
                ao_png = _mesh_png_bytes(mr_tensor, channel=0)

                if ao_png is not None:
                    ao_name = f"{base_stem}_ao.png"
                    with open(os.path.join(folder, ao_name), "wb") as handle:
                        handle.write(ao_png)
                    companions.append(ao_name)
                    mtl_lines.append(f"map_Ka {ao_name}")

        if nm_png is not None:
            nm_name = f"{base_stem}_normal.png"
            with open(os.path.join(folder, nm_name), "wb") as handle:
                handle.write(nm_png)
            companions.append(nm_name)
            mtl_lines.append(f"norm {nm_name}")

        with open(os.path.join(folder, mtl_name), "w", encoding="utf-8") as handle:
            handle.write("\n".join(mtl_lines) + "\n")

        companions.insert(0, mtl_name)
        lines.append(f"mtllib {mtl_name}")

    if c_np is not None and base_png is None:
        vc = np.concatenate([v_np, c_np], axis=1)
        lines.extend(
            f"v {row[0]:.6f} {row[1]:.6f} {row[2]:.6f} {row[3]:.4f} {row[4]:.4f} {row[5]:.4f}"
            for row in vc
        )
    else:
        lines.extend(f"v {row[0]:.6f} {row[1]:.6f} {row[2]:.6f}" for row in v_np)

    if has_uv:
        lines.extend(f"vt {row[0]:.6f} {1.0 - row[1]:.6f}" for row in uv_np)

    if has_n:
        lines.extend(f"vn {row[0]:.6f} {row[1]:.6f} {row[2]:.6f}" for row in n_np)

    if base_png is not None:
        lines.append("usemtl material_0")

    f1 = f_np + 1

    if has_uv and has_n:
        lines.extend(
            f"f {tri[0]}/{tri[0]}/{tri[0]} {tri[1]}/{tri[1]}/{tri[1]} {tri[2]}/{tri[2]}/{tri[2]}"
            for tri in f1
        )
    elif has_uv:
        lines.extend(f"f {tri[0]}/{tri[0]} {tri[1]}/{tri[1]} {tri[2]}/{tri[2]}" for tri in f1)
    elif has_n:
        lines.extend(f"f {tri[0]}//{tri[0]} {tri[1]}//{tri[1]} {tri[2]}//{tri[2]}" for tri in f1)
    else:
        lines.extend(f"f {tri[0]} {tri[1]} {tri[2]}" for tri in f1)

    obj_name = f"{base_stem}.obj"
    with open(os.path.join(folder, obj_name), "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")

    return obj_name, companions


# ---- Autodesk FBX 7.4 (v7400) Binary writer ---------------------------------------------

_FBX_HEADER = b"Kaydara FBX Binary  \x00\x1a\x00" + struct.pack("<I", 7400)
_FBX_NULL = b"\x00" * 13
_FBX_FOOTER_MAGIC = b"\xfa\xbc\xab\x09\xd0\xc8\xd4\x66\xb1\x76\xfb\x83\x1c\xf7\x26\x7e"


def _fbx_prop(kind, value):
    if kind == "C":
        return b"C" + struct.pack("<?", bool(value))

    if kind == "Y":
        return b"Y" + struct.pack("<h", int(value))

    if kind == "I":
        return b"I" + struct.pack("<i", int(value))

    if kind == "L":
        return b"L" + struct.pack("<q", int(value))

    if kind == "F":
        return b"F" + struct.pack("<f", float(value))

    if kind == "D":
        return b"D" + struct.pack("<d", float(value))

    if kind == "S":
        raw = value.encode("utf-8") if isinstance(value, str) else bytes(value)
        return b"S" + struct.pack("<I", len(raw)) + raw

    if kind == "R":
        raw = bytes(value)
        return b"R" + struct.pack("<I", len(raw)) + raw

    if kind in ("d", "f", "i", "l"):
        dtype = {"d": "<f8", "f": "<f4", "i": "<i4", "l": "<i8"}[kind]
        arr = np.ascontiguousarray(value, dtype=dtype)
        raw = arr.tobytes()
        compressed = zlib.compress(raw, level=6)
        return (
            kind.encode("ascii")
            + struct.pack("<III", int(arr.size), 1, len(compressed))
            + compressed
        )

    raise ValueError(f"Unknown FBX property type: {kind!r}")


class _FBXNode:
    def __init__(self, name, props=(), children=()):
        self.name = name.encode("utf-8")
        self.props = list(props)
        self.children = list(children)

    def serialize(self, offset):
        prop_bytes = b"".join(_fbx_prop(kind, val) for kind, val in self.props)
        header_len = 13 + len(self.name) + len(prop_bytes)
        cur = offset + header_len
        child_chunks = []

        for child in self.children:
            chunk = child.serialize(cur)
            child_chunks.append(chunk)
            cur += len(chunk)

        # Force block sentinel on container nodes or empty section nodes without properties.
        if self.children or not self.props:
            child_chunks.append(_FBX_NULL)
            cur += 13

        header = (
            struct.pack("<IIIB", cur, len(self.props), len(prop_bytes), len(self.name))
            + self.name
            + prop_bytes
        )
        return header + b"".join(child_chunks)


def _mesh_to_fbx_bytes(mesh):
    verts, faces, colors, uvs, normals = get_mesh_batch_item(mesh, 0)
    v_np = verts.detach().cpu().numpy().astype(np.float64)
    f_np = faces.detach().cpu().numpy().astype(np.int32)

    if v_np.shape[0] == 0 or f_np.shape[0] == 0:
        raise ValueError("Cannot export empty mesh to FBX.")

    poly = f_np.copy()
    poly[:, 2] = -poly[:, 2] - 1

    geom_id = 1000001
    model_id = 1000002
    mat_id = 1000003

    geom_children = [
        _FBXNode("Vertices", [("d", v_np.reshape(-1))]),
        _FBXNode("PolygonVertexIndex", [("i", poly.reshape(-1))]),
        _FBXNode("GeometryVersion", [("I", 124)]),
    ]
    layer_elements = []

    if normals is not None and normals.shape[0] == v_np.shape[0]:
        n_np = normals.detach().cpu().numpy().astype(np.float64)
        geom_children.append(
            _FBXNode(
                "LayerElementNormal",
                [("I", 0)],
                [
                    _FBXNode("Version", [("I", 101)]),
                    _FBXNode("Name", [("S", "Normals")]),
                    _FBXNode("MappingInformationType", [("S", "ByVertice")]),
                    _FBXNode("ReferenceInformationType", [("S", "Direct")]),
                    _FBXNode("Normals", [("d", n_np.reshape(-1))]),
                ],
            )
        )
        layer_elements.append(("LayerElementNormal", 0))

    has_uv = uvs is not None and uvs.shape[0] == v_np.shape[0]

    if has_uv:
        uv_np = uvs.detach().cpu().numpy().astype(np.float64).copy()
        uv_np[:, 1] = 1.0 - uv_np[:, 1]
        geom_children.append(
            _FBXNode(
                "LayerElementUV",
                [("I", 0)],
                [
                    _FBXNode("Version", [("I", 101)]),
                    _FBXNode("Name", [("S", "UVMap")]),
                    _FBXNode("MappingInformationType", [("S", "ByVertice")]),
                    _FBXNode("ReferenceInformationType", [("S", "Direct")]),
                    _FBXNode("UV", [("d", uv_np.reshape(-1))]),
                ],
            )
        )
        layer_elements.append(("LayerElementUV", 0))

    if colors is not None and colors.shape[0] == v_np.shape[0]:
        lin = np.clip(colors.detach().cpu().numpy().astype(np.float64)[..., :3], 0.0, 1.0)
        srgb = np.power(lin, 1.0 / 2.2)
        rgba = np.concatenate([srgb, np.ones((srgb.shape[0], 1), dtype=np.float64)], axis=1)
        geom_children.append(
            _FBXNode(
                "LayerElementColor",
                [("I", 0)],
                [
                    _FBXNode("Version", [("I", 101)]),
                    _FBXNode("Name", [("S", "Col")]),
                    _FBXNode("MappingInformationType", [("S", "ByVertice")]),
                    _FBXNode("ReferenceInformationType", [("S", "Direct")]),
                    _FBXNode("Colors", [("d", rgba.reshape(-1))]),
                ],
            )
        )
        layer_elements.append(("LayerElementColor", 0))

    geom_children.append(
        _FBXNode(
            "LayerElementMaterial",
            [("I", 0)],
            [
                _FBXNode("Version", [("I", 101)]),
                _FBXNode("Name", [("S", "")]),
                _FBXNode("MappingInformationType", [("S", "AllSame")]),
                _FBXNode("ReferenceInformationType", [("S", "IndexToDirect")]),
                _FBXNode("Materials", [("i", np.array([0], dtype=np.int32))]),
            ],
        )
    )
    layer_elements.append(("LayerElementMaterial", 0))

    geom_children.append(
        _FBXNode(
            "Layer",
            [("I", 0)],
            [
                _FBXNode("Version", [("I", 100)]),
                *[
                    _FBXNode(
                        "LayerElement",
                        [],
                        [
                            _FBXNode("Type", [("S", elem_type)]),
                            _FBXNode("TypedIndex", [("I", elem_idx)]),
                        ],
                    )
                    for elem_type, elem_idx in layer_elements
                ],
            ],
        )
    )

    objects = [
        _FBXNode("Geometry", [("L", geom_id), ("S", "Mesh\x00\x01Geometry"), ("S", "Mesh")], geom_children),
        _FBXNode(
            "Model",
            [("L", model_id), ("S", "ImageHearthModel\x00\x01Model"), ("S", "Mesh")],
            [
                _FBXNode("Version", [("I", 232)]),
                _FBXNode(
                    "Properties70",
                    [],
                    [
                        _FBXNode("P", [("S", "DefaultAttributeIndex"), ("S", "int"), ("S", "Integer"), ("S", ""), ("I", 0)]),
                        _FBXNode("P", [("S", "Lcl Scaling"), ("S", "Lcl Scaling"), ("S", ""), ("S", "A"), ("D", 100.0), ("D", 100.0), ("D", 100.0)]),
                    ],
                ),
                _FBXNode("Shading", [("C", True)]),
                _FBXNode("Culling", [("S", "CullingOff")]),
            ],
        ),
        _FBXNode(
            "Material",
            [("L", mat_id), ("S", "Material\x00\x01Material"), ("S", "")],
            [
                _FBXNode("Version", [("I", 102)]),
                _FBXNode("ShadingModel", [("S", "Phong")]),
                _FBXNode("MultiLayer", [("I", 0)]),
                _FBXNode(
                    "Properties70",
                    [],
                    [
                        _FBXNode("P", [("S", "DiffuseColor"), ("S", "Color"), ("S", ""), ("S", "A"), ("D", 0.8), ("D", 0.8), ("D", 0.8)]),
                        _FBXNode("P", [("S", "SpecularFactor"), ("S", "Number"), ("S", ""), ("S", "A"), ("D", 0.2)]),
                        _FBXNode("P", [("S", "ShininessExponent"), ("S", "Number"), ("S", ""), ("S", "A"), ("D", 20.0)]),
                    ],
                ),
            ],
        ),
    ]

    connections = [
        _FBXNode("C", [("S", "OO"), ("L", model_id), ("L", 0)]),
        _FBXNode("C", [("S", "OO"), ("L", geom_id), ("L", model_id)]),
        _FBXNode("C", [("S", "OO"), ("L", mat_id), ("L", model_id)]),
    ]

    tex_count = 0
    vid_count = 0

    def _embed_png_texture(png_bytes, filename, mat_prop, next_id):
        nonlocal tex_count, vid_count
        vid_id = next_id
        tex_id = next_id + 1
        vid_count += 1
        tex_count += 1
        objects.append(
            _FBXNode(
                "Video",
                [("L", vid_id), ("S", f"{filename}\x00\x01Video"), ("S", "Clip")],
                [
                    _FBXNode("Type", [("S", "Clip")]),
                    _FBXNode("Properties70", [], [_FBXNode("P", [("S", "Path"), ("S", "KString"), ("S", "XRefUrl"), ("S", ""), ("S", filename)])]),
                    _FBXNode("UseMipMap", [("I", 0)]),
                    _FBXNode("Filename", [("S", filename)]),
                    _FBXNode("RelativeFilename", [("S", filename)]),
                    _FBXNode("Content", [("R", png_bytes)]),
                ],
            )
        )
        objects.append(
            _FBXNode(
                "Texture",
                [("L", tex_id), ("S", f"{filename}\x00\x01Texture"), ("S", "")],
                [
                    _FBXNode("Type", [("S", "TextureVideoClip")]),
                    _FBXNode("Version", [("I", 202)]),
                    _FBXNode("TextureName", [("S", f"{filename}\x00\x01Texture")]),
                    _FBXNode("Media", [("S", f"{filename}\x00\x01Video")]),
                    _FBXNode("FileName", [("S", filename)]),
                    _FBXNode("RelativeFilename", [("S", filename)]),
                    _FBXNode("Properties70", [], [_FBXNode("P", [("S", "UVSet"), ("S", "KString"), ("S", ""), ("S", ""), ("S", "UVMap")])]),
                ],
            )
        )
        connections.append(_FBXNode("C", [("S", "OP"), ("L", tex_id), ("L", mat_id), ("S", mat_prop)]))
        connections.append(_FBXNode("C", [("S", "OO"), ("L", vid_id), ("L", tex_id)]))
        return next_id + 2

    next_obj_id = 1000010

    if has_uv:
        base_png = _mesh_png_bytes(getattr(mesh, "texture", None))

        if base_png is not None:
            next_obj_id = _embed_png_texture(base_png, "basecolor.png", "DiffuseColor", next_obj_id)

        nm_png = _mesh_png_bytes(getattr(mesh, "normal_map", None))

        if nm_png is not None:
            next_obj_id = _embed_png_texture(nm_png, "normal.png", "NormalMap", next_obj_id)

        mr_tensor = getattr(mesh, "metallic_roughness", None)

        if mr_tensor is not None:
            rough_png = _mesh_png_bytes(mr_tensor, channel=1)

            if rough_png is not None:
                next_obj_id = _embed_png_texture(rough_png, "roughness.png", "ShininessExponent", next_obj_id)

            metal_png = _mesh_png_bytes(mr_tensor, channel=2)

            if metal_png is not None:
                next_obj_id = _embed_png_texture(metal_png, "metallic.png", "ReflectionFactor", next_obj_id)

    definitions = [
        _FBXNode("Version", [("I", 100)]),
        _FBXNode("Count", [("I", 4 + tex_count + vid_count)]),
        _FBXNode("ObjectType", [("S", "GlobalSettings")], [_FBXNode("Count", [("I", 1)])]),
        _FBXNode("ObjectType", [("S", "Geometry")], [_FBXNode("Count", [("I", 1)])]),
        _FBXNode("ObjectType", [("S", "Model")], [_FBXNode("Count", [("I", 1)])]),
        _FBXNode("ObjectType", [("S", "Material")], [_FBXNode("Count", [("I", 1)])]),
    ]

    if tex_count:
        definitions.append(_FBXNode("ObjectType", [("S", "Texture")], [_FBXNode("Count", [("I", tex_count)])]))

    if vid_count:
        definitions.append(_FBXNode("ObjectType", [("S", "Video")], [_FBXNode("Count", [("I", vid_count)])]))

    top_nodes = [
        _FBXNode(
            "FBXHeaderExtension",
            [],
            [
                _FBXNode("FBXHeaderVersion", [("I", 1003)]),
                _FBXNode("FBXVersion", [("I", 7400)]),
                _FBXNode("EncryptionType", [("I", 0)]),
                _FBXNode("Creator", [("S", "ImageHearth")]),
            ],
        ),
        _FBXNode(
            "GlobalSettings",
            [],
            [
                _FBXNode("Version", [("I", 1000)]),
                _FBXNode(
                    "Properties70",
                    [],
                    [
                        _FBXNode("P", [("S", "UpAxis"), ("S", "int"), ("S", "Integer"), ("S", ""), ("I", 1)]),
                        _FBXNode("P", [("S", "UpAxisSign"), ("S", "int"), ("S", "Integer"), ("S", ""), ("I", 1)]),
                        _FBXNode("P", [("S", "FrontAxis"), ("S", "int"), ("S", "Integer"), ("S", ""), ("I", 2)]),
                        _FBXNode("P", [("S", "FrontAxisSign"), ("S", "int"), ("S", "Integer"), ("S", ""), ("I", 1)]),
                        _FBXNode("P", [("S", "CoordAxis"), ("S", "int"), ("S", "Integer"), ("S", ""), ("I", 0)]),
                        _FBXNode("P", [("S", "CoordAxisSign"), ("S", "int"), ("S", "Integer"), ("S", ""), ("I", 1)]),
                        _FBXNode("P", [("S", "UnitScaleFactor"), ("S", "double"), ("S", "Number"), ("S", ""), ("D", 1.0)]),
                    ],
                ),
            ],
        ),
        _FBXNode(
            "Documents",
            [],
            [
                _FBXNode("Count", [("I", 1)]),
                _FBXNode(
                    "Document",
                    [("L", 1000000), ("S", ""), ("S", "Scene")],
                    [_FBXNode("RootNode", [("L", 0)])],
                ),
            ],
        ),
        _FBXNode("References"),
        _FBXNode("Definitions", [], definitions),
        _FBXNode("Objects", [], objects),
        _FBXNode("Connections", [], connections),
    ]

    chunks = [_FBX_HEADER]
    cur = len(_FBX_HEADER)

    for node in top_nodes:
        data = node.serialize(cur)
        chunks.append(data)
        cur += len(data)

    chunks.append(_FBX_NULL)
    cur += len(_FBX_NULL)
    chunks.append(_FBX_FOOTER_MAGIC)
    cur += len(_FBX_FOOTER_MAGIC)
    pad = (16 - (cur % 16)) % 16 or 16
    chunks.append(b"\x00" * (pad + 4) + struct.pack("<I", 7400) + b"\x00" * 120 + _FBX_FOOTER_MAGIC)
    return b"".join(chunks)


class ImageHearthSave3D:
    """Exports a ComfyUI Types.MESH as GLB, OBJ (+ MTL + PNGs) or binary FBX 7.4."""

    CATEGORY = "imagehearth/3d"
    FUNCTION = "save"
    RETURN_TYPES = ()
    OUTPUT_NODE = True

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "mesh": ("MESH",),
                "format": (["glb", "obj", "fbx"], {"default": "glb"}),
                "filename_prefix": ("STRING", {"default": "imagehearth/model"}),
            }
        }

    def save(self, mesh, format, filename_prefix):
        if not isinstance(mesh, Types.MESH):
            mesh = ImageHearthToComfyMesh().convert(mesh)[0]

        verts, faces, *_ = get_mesh_batch_item(mesh, 0)

        if verts.shape[0] == 0 or faces.shape[0] == 0:
            raise ValueError("Generated 3D mesh is empty (0 vertices or 0 faces).")

        if not torch.isfinite(verts).all():
            raise ValueError("Generated 3D mesh contains NaN or Inf vertex coordinates.")

        fmt = str(format).lower()
        out_dir = folder_paths.get_output_directory()
        folder, filename, counter, subfolder, _ = folder_paths.get_save_image_path(
            filename_prefix, out_dir
        )
        os.makedirs(folder, exist_ok=True)
        stem = f"{filename}_{counter:05}_"
        companions = []

        if fmt == "glb":
            glb = mesh_item_to_glb_bytes(mesh, 0)

            if glb is None:
                raise ValueError("Failed to serialize GLB mesh.")

            main_name = f"{stem}.glb"
            with open(os.path.join(folder, main_name), "wb") as handle:
                handle.write(glb)
        elif fmt == "obj":
            main_name, companions = _write_obj_bundle(mesh, folder, stem)
        elif fmt == "fbx":
            fbx = _mesh_to_fbx_bytes(mesh)
            main_name = f"{stem}.fbx"
            with open(os.path.join(folder, main_name), "wb") as handle:
                handle.write(fbx)
        else:
            raise ValueError(f"Unsupported 3D export format: {format!r}")

        return {
            "ui": {
                "3d": [
                    {
                        "filename": main_name,
                        "subfolder": subfolder,
                        "type": "output",
                        "format": fmt,
                        "companions": companions,
                    }
                ]
            }
        }


NODE_CLASS_MAPPINGS = {
    "ImageHearthLoadHi3DGen": ImageHearthLoadHi3DGen,
    "ImageHearthTripoSRColor": ImageHearthTripoSRColor,
    "ImageHearthToComfyMesh": ImageHearthToComfyMesh,
    "ImageHearthSave3D": ImageHearthSave3D,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "ImageHearthLoadHi3DGen": "ImageHearth Load Hi3DGen (Offline)",
    "ImageHearthTripoSRColor": "ImageHearth TripoSR Vertex Color",
    "ImageHearthToComfyMesh": "ImageHearth Convert to Comfy Mesh",
    "ImageHearthSave3D": "ImageHearth Save 3D (GLB/OBJ/FBX)",
}

if getattr(PromptServer, "instance", None) is not None:
    PromptServer.instance.routes.get("/imagehearth/status")(imagehearth_status)
