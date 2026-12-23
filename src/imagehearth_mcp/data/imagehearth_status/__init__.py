"""ImageHearth first-party ComfyUI extension: status route + offline 3D helpers & exporter."""

import copy
import io
import json
import math
import os
import re
import shutil
import struct
import sysconfig
import zlib

from aiohttp import web
from einops import rearrange
from PIL import Image
import numpy as np
import safetensors.torch
import torch
from torch import nn
import torch.nn.functional as F

import comfy.model_management
import comfy.utils
import folder_paths
from server import PromptServer

# An older ComfyUI (--attach) lacks these: keep the status route, skip the 3D nodes.
try:
    from comfy_api.latest import Types
    from comfy_extras.nodes_mesh_io import Get3DComponents
    from comfy_extras.nodes_mesh_postprocess import (
        ApplyTextureToMesh,
        MeshSmoothNormals,
        _compute_vertex_normals,
        _interp_vertex_attr,
        _jfa_fill_gpu,
        _normalize_uvs_to_unit,
        _pack_uv_meshes,
        _rasterize_uv_barycentric,
        _uv_unwrap,
    )
    from comfy_extras.nodes_save_3d import get_mesh_batch_item, mesh_item_to_glb_bytes

    HAS_3D = True
except ImportError:
    HAS_3D = False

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


def _find_model_file(category, filename):
    if category in folder_paths.folder_names_and_paths:
        found = folder_paths.get_full_path(category, filename)

        if found and os.path.isfile(found):
            return found

    for root in _model_roots(category):
        candidate = os.path.join(root, filename)

        if os.path.isfile(candidate):
            return candidate

    return None


# ---- Autodesk FBX (Binary v7100-v7700+ & ASCII) Mesh Reader -----------------------------


class _ParsedFBXNode:
    __slots__ = ("children", "name", "props")

    def __init__(self, name, props=None, children=None):
        self.name = name
        self.props = props if props is not None else []
        self.children = children if children is not None else []

    def child(self, name):
        for node in self.children:
            if node.name == name:
                return node

        return None

    def children_named(self, name):
        return [node for node in self.children if node.name == name]


def _read_fbx_binary_prop(data, pos):
    code = chr(data[pos])
    pos += 1

    if code == "C":
        return bool(data[pos]), pos + 1

    if code == "Y":
        return struct.unpack_from("<h", data, pos)[0], pos + 2

    if code == "I":
        return struct.unpack_from("<i", data, pos)[0], pos + 4

    if code == "F":
        return struct.unpack_from("<f", data, pos)[0], pos + 4

    if code == "D":
        return struct.unpack_from("<d", data, pos)[0], pos + 8

    if code == "L":
        return struct.unpack_from("<q", data, pos)[0], pos + 8

    if code in ("S", "R"):
        length = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        raw = data[pos : pos + length]

        if code == "S":
            return raw.decode("utf-8", errors="replace"), pos + length

        return raw, pos + length

    if code in ("f", "d", "l", "i", "b", "c"):
        arr_len, encoding, comp_len = struct.unpack_from("<III", data, pos)
        pos += 12
        payload = data[pos : pos + comp_len]
        pos += comp_len

        if encoding == 1:
            payload = zlib.decompress(payload)

        dtype = {
            "f": "<f4",
            "d": "<f8",
            "l": "<i8",
            "i": "<i4",
            "b": np.uint8,
            "c": np.uint8,
        }[code]
        arr = np.frombuffer(payload, dtype=dtype, count=arr_len).copy()
        return arr, pos

    raise ValueError(f"Unsupported binary FBX property type {code!r} at offset {pos - 1}")


def _parse_fbx_binary(data):
    if len(data) < 27:
        raise ValueError("Truncated binary FBX header.")

    version = struct.unpack_from("<I", data, 23)[0]
    is_64 = version >= 7500
    hdr_fmt = "<QQQB" if is_64 else "<IIIB"
    hdr_size = 25 if is_64 else 13
    null_record = b"\x00" * hdr_size

    def read_node(pos, limit):
        if pos + hdr_size > limit:
            return None, limit

        if data[pos : pos + hdr_size] == null_record:
            return None, pos + hdr_size

        end_offset, num_props, prop_list_len, name_len = struct.unpack_from(hdr_fmt, data, pos)
        pos += hdr_size

        if end_offset == 0:
            return None, pos

        name = data[pos : pos + name_len].decode("utf-8", errors="replace")
        pos += name_len
        props_end = pos + prop_list_len
        props = []

        for _ in range(num_props):
            val, pos = _read_fbx_binary_prop(data, pos)
            props.append(val)

        pos = props_end
        children = []

        while pos < end_offset:
            if pos + hdr_size <= end_offset and data[pos : pos + hdr_size] == null_record:
                pos += hdr_size
                break

            child, pos = read_node(pos, end_offset)

            if child is None:
                break

            children.append(child)

        return _ParsedFBXNode(name, props, children), end_offset

    pos = 27
    limit = len(data)
    roots = []

    while pos + hdr_size <= limit:
        if data[pos : pos + hdr_size] == null_record:
            break

        node, pos = read_node(pos, limit)

        if node is None:
            break

        roots.append(node)

    return _ParsedFBXNode("Root", [], roots)


_FBX_ASCII_TOKEN = re.compile(
    r"""
    ;[^\n]*                       | # comment
    "(?:\\.|[^"\\])*"             | # double-quoted string
    '(?:\\.|[^'\\])*'             | # single-quoted string
    \*[0-9]+                      | # array count *N
    [+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)? | # number
    [A-Za-z_][A-Za-z0-9_./-]*     | # identifier / node name
    [{}:,]                          # punctuation
    """,
    re.VERBOSE,
)


def _parse_fbx_ascii(data):
    text = data.decode("utf-8", errors="replace")
    tokens = [
        tok
        for tok in _FBX_ASCII_TOKEN.findall(text)
        if not tok.startswith(";")
    ]
    n = len(tokens)
    idx = 0

    def parse_scalar(tok):
        if (tok.startswith('"') and tok.endswith('"')) or (tok.startswith("'") and tok.endswith("'")):
            return tok[1:-1]

        if tok[0] in "+-0123456789.":
            if "." in tok or "e" in tok or "E" in tok:
                return float(tok)

            return int(tok)

        return tok

    def parse_block(stop_on_brace):
        nonlocal idx
        nodes = []

        while idx < n:
            tok = tokens[idx]

            if stop_on_brace and tok == "}":
                idx += 1
                break

            if tok == ",":
                idx += 1
                continue

            if idx + 1 < n and tokens[idx + 1] == ":":
                name = tok
                idx += 2
                props = []
                children = []

                # FBX 7.x ASCII array shorthand: Name: *count { a: 1, 2, 3 }
                if idx < n and tokens[idx].startswith("*") and idx + 1 < n and tokens[idx + 1] == "{":
                    idx += 2  # skip *count and '{'

                    if idx + 1 < n and tokens[idx] == "a" and tokens[idx + 1] == ":":
                        idx += 2

                    nums = []
                    is_float = False

                    while idx < n and tokens[idx] != "}":
                        t = tokens[idx]
                        idx += 1

                        if t == ",":
                            continue

                        if "." in t or "e" in t or "E" in t:
                            is_float = True

                        nums.append(float(t))

                    if idx < n and tokens[idx] == "}":
                        idx += 1

                    arr = np.array(nums, dtype=np.float64 if is_float else np.int64)
                    nodes.append(_ParsedFBXNode(name, [arr], []))
                    continue

                raw_scalars = []

                while idx < n and tokens[idx] != "{":
                    # Stop if next token starts a new sibling `OtherName:`
                    if idx + 1 < n and tokens[idx + 1] == ":":
                        break

                    if stop_on_brace and tokens[idx] == "}":
                        break

                    t = tokens[idx]
                    idx += 1

                    if t == ",":
                        continue

                    raw_scalars.append(parse_scalar(t))

                if len(raw_scalars) > 4 and all(isinstance(x, (int, float)) for x in raw_scalars):
                    is_fl = any(isinstance(x, float) for x in raw_scalars)
                    props = [np.array(raw_scalars, dtype=np.float64 if is_fl else np.int64)]
                else:
                    props = raw_scalars

                if idx < n and tokens[idx] == "{":
                    idx += 1
                    children = parse_block(stop_on_brace=True)

                nodes.append(_ParsedFBXNode(name, props, children))
            else:
                idx += 1

        return nodes

    return _ParsedFBXNode("Root", [], parse_block(stop_on_brace=False))


def _fbx_num_array(node, dtype):
    if node is None:
        return None

    if node.props and isinstance(node.props[0], np.ndarray):
        return node.props[0].astype(dtype, copy=False)

    a_child = node.child("a")

    if a_child is not None and a_child.props:
        if isinstance(a_child.props[0], np.ndarray):
            return a_child.props[0].astype(dtype, copy=False)

        return np.array(a_child.props, dtype=dtype)

    if node.props:
        return np.array(node.props, dtype=dtype)

    return None


def _fbx_euler_xyz_matrix(rx_deg, ry_deg, rz_deg):
    rx = math.radians(rx_deg)
    ry = math.radians(ry_deg)
    rz = math.radians(rz_deg)
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)
    mx = np.array([[1.0, 0.0, 0.0], [0.0, cx, -sx], [0.0, sx, cx]], dtype=np.float64)
    my = np.array([[cy, 0.0, sy], [0.0, 1.0, 0.0], [-sy, 0.0, cy]], dtype=np.float64)
    mz = np.array([[cz, -sz, 0.0], [sz, cz, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
    return mz @ my @ mx


def _fbx_model_local_matrix(model_node):
    trans = np.zeros(3, dtype=np.float64)
    rot = np.zeros(3, dtype=np.float64)
    scale = np.ones(3, dtype=np.float64)
    has_lcl_scale = False

    for p_container_name in ("Properties70", "Properties60"):
        p_container = model_node.child(p_container_name)

        if p_container is None:
            continue

        for p_node in p_container.children:
            if p_node.name not in ("P", "Property") or len(p_node.props) < 4:
                continue

            prop_name = str(p_node.props[0])
            vals = p_node.props[-3:]

            if not all(isinstance(v, (int, float, np.number)) for v in vals):
                continue

            vec = np.array([float(vals[0]), float(vals[1]), float(vals[2])], dtype=np.float64)

            if prop_name == "Lcl Translation":
                trans = vec
            elif prop_name == "Lcl Rotation":
                rot = vec
            elif prop_name == "Lcl Scaling":
                scale = vec
                has_lcl_scale = True

    mat = np.eye(4, dtype=np.float64)
    mat[:3, :3] = _fbx_euler_xyz_matrix(rot[0], rot[1], rot[2]) @ np.diag(scale)
    mat[:3, 3] = trans
    return mat, has_lcl_scale


def _extract_fbx_layer_2d_or_3d(layer_node, direct_name, index_name, width):
    if layer_node is None:
        return None, None, None

    mapping_node = layer_node.child("MappingInformationType")
    ref_node = layer_node.child("ReferenceInformationType")
    mapping = str(mapping_node.props[0]) if mapping_node and mapping_node.props else "ByPolygonVertex"
    ref_type = str(ref_node.props[0]) if ref_node and ref_node.props else "Direct"

    raw = _fbx_num_array(layer_node.child(direct_name), np.float32)

    if raw is None or raw.size == 0 or raw.size % width != 0:
        return None, None, None

    values = raw.reshape(-1, width)
    indices = None

    if "Index" in ref_type:
        idx_arr = _fbx_num_array(layer_node.child(index_name), np.int64)

        if idx_arr is not None and idx_arr.size > 0:
            indices = idx_arr

    return mapping, values, indices


def _decode_fbx_geometry(v_arr, raw_p, uv_info, nrm_info):
    n_ctrl = v_arr.shape[0]
    uv_map, uv_vals, uv_idx = uv_info
    nrm_map, nrm_vals, nrm_idx = nrm_info
    has_geom_uv = uv_vals is not None
    has_geom_nrm = nrm_vals is not None

    corner_map = {}
    out_pos = []
    out_uv = []
    out_nrm = []
    faces = []
    poly_v = []
    poly_c = []

    def resolve_attr(mapping, vals, indices_arr, vi, ci):
        if vals is None:
            return None

        lookup = vi if ("Vert" in mapping or "Control" in mapping) else ci

        if indices_arr is not None:
            if lookup < 0 or lookup >= len(indices_arr):
                return None

            target = int(indices_arr[lookup])
        else:
            target = lookup

        if target < 0 or target >= len(vals):
            return None

        return target

    def emit_corner(vi, ci):
        uvi = resolve_attr(uv_map, uv_vals, uv_idx, vi, ci) if has_geom_uv else None
        nri = resolve_attr(nrm_map, nrm_vals, nrm_idx, vi, ci) if has_geom_nrm else None
        key = (vi, uvi, nri)
        existing = corner_map.get(key)

        if existing is not None:
            return existing

        new_i = len(out_pos)
        out_pos.append(v_arr[vi])
        out_uv.append(uv_vals[uvi] if uvi is not None else np.zeros(2, dtype=np.float32))
        out_nrm.append(nrm_vals[nri] if nri is not None else np.zeros(3, dtype=np.float32))
        corner_map[key] = new_i
        return new_i

    for ci, raw_idx in enumerate(raw_p.tolist()):
        end_of_poly = raw_idx < 0
        vi = (-raw_idx - 1) if end_of_poly else raw_idx

        if vi < 0 or vi >= n_ctrl:
            raise ValueError(f"FBX PolygonVertexIndex {vi} out of bounds for {n_ctrl} vertices.")

        poly_v.append(vi)
        poly_c.append(ci)

        if end_of_poly:
            if len(poly_v) >= 3:
                c_indices = [emit_corner(pv, pc) for pv, pc in zip(poly_v, poly_c)]

                for k in range(1, len(c_indices) - 1):
                    faces.append((c_indices[0], c_indices[k], c_indices[k + 1]))

            poly_v.clear()
            poly_c.clear()

    return out_pos, out_uv, out_nrm, faces, has_geom_uv, has_geom_nrm


def _load_fbx_mesh(data):
    if data[:21] == b"Kaydara FBX Binary  \x00":
        root = _parse_fbx_binary(data)
    else:
        head = data[:512].decode("utf-8", errors="ignore")

        if "FBX" not in head and "Objects:" not in head and "Geometry:" not in head:
            raise ValueError("File is neither a valid Binary FBX nor an ASCII FBX document.")

        root = _parse_fbx_ascii(data)

    objects_node = root.child("Objects")
    search_parent = objects_node if objects_node is not None else root

    unit_scale = None
    gs = root.child("GlobalSettings")

    if gs is not None:
        for p_cont_name in ("Properties70", "Properties60"):
            p_cont = gs.child(p_cont_name)

            if p_cont is None:
                continue

            for p in p_cont.children:
                if p.props and str(p.props[0]) == "UnitScaleFactor" and isinstance(p.props[-1], (int, float, np.number)):
                    unit_scale = float(p.props[-1])

    geom_nodes = []
    model_matrices = {}
    any_lcl_scale = False

    for node in search_parent.children:
        if node.name == "Geometry" and node.child("Vertices") is not None and node.child("PolygonVertexIndex") is not None:
            gid = node.props[0] if node.props and isinstance(node.props[0], (int, np.integer)) else len(geom_nodes)
            geom_nodes.append((gid, node))
        elif node.name == "Model":
            mid = node.props[0] if node.props and isinstance(node.props[0], (int, np.integer)) else None
            mat, has_scale = _fbx_model_local_matrix(node)
            any_lcl_scale = any_lcl_scale or has_scale

            if mid is not None:
                model_matrices[int(mid)] = mat

    if not geom_nodes:
        raise ValueError("FBX file contains no triangle mesh Geometry nodes.")

    parent_of = {}
    geom_to_model = {}
    conn_node = root.child("Connections")

    if conn_node is not None:
        for c in conn_node.children:
            if c.name in ("C", "Connect") and len(c.props) >= 3:
                child_id = c.props[1]
                parent_id = c.props[2]

                if isinstance(child_id, (int, np.integer)) and isinstance(parent_id, (int, np.integer)):
                    cid, pid = int(child_id), int(parent_id)

                    if cid in model_matrices and pid in model_matrices:
                        parent_of[cid] = pid
                    elif pid in model_matrices:
                        geom_to_model[cid] = pid

    scene_scale = (unit_scale * 0.01) if (unit_scale is not None and any_lcl_scale) else 1.0

    def world_matrix_for_geom(gid):
        mid = geom_to_model.get(int(gid)) if isinstance(gid, (int, np.integer)) else None
        mat = np.eye(4, dtype=np.float64)
        visited = set()

        while mid is not None and mid not in visited and mid in model_matrices:
            visited.add(mid)
            mat = model_matrices[mid] @ mat
            mid = parent_of.get(mid)

        if abs(scene_scale - 1.0) > 1e-9:
            s_mat = np.diag([scene_scale, scene_scale, scene_scale, 1.0])
            mat = s_mat @ mat

        return mat

    merged_pos = []
    merged_faces = []
    merged_uvs = []
    merged_nrms = []
    any_uv_global = False
    all_nrm_global = True
    vert_offset = 0

    for gid, gnode in geom_nodes:
        raw_v = _fbx_num_array(gnode.child("Vertices"), np.float64)
        raw_p = _fbx_num_array(gnode.child("PolygonVertexIndex"), np.int64)

        if raw_v is None or raw_p is None or raw_v.size < 9 or raw_p.size < 3:
            continue

        v_arr = raw_v.reshape(-1, 3)
        wmat = world_matrix_for_geom(gid)

        if not np.allclose(wmat, np.eye(4)):
            v_h = np.concatenate([v_arr, np.ones((v_arr.shape[0], 1), dtype=np.float64)], axis=1)
            v_arr = (v_h @ wmat.T)[:, :3]

        uv_map, uv_vals, uv_idx = _extract_fbx_layer_2d_or_3d(
            gnode.child("LayerElementUV"), "UV", "UVIndex", 2
        )

        if uv_vals is not None:
            uv_vals = uv_vals.copy()
            uv_vals[:, 1] = 1.0 - uv_vals[:, 1]

        nrm_map, nrm_vals, nrm_idx = _extract_fbx_layer_2d_or_3d(
            gnode.child("LayerElementNormal"), "Normals", "NormalsIndex", 3
        )

        if nrm_vals is not None and not np.allclose(wmat[:3, :3], np.eye(3)):
            inv_t = np.linalg.pinv(wmat[:3, :3]).T
            nrm_tf = nrm_vals.astype(np.float64) @ inv_t.T
            norms = np.linalg.norm(nrm_tf, axis=1, keepdims=True)
            nrm_vals = (nrm_tf / np.maximum(norms, 1e-12)).astype(np.float32)

        out_pos, out_uv, out_nrm, faces, has_geom_uv, has_geom_nrm = _decode_fbx_geometry(
            v_arr,
            raw_p,
            (uv_map, uv_vals, uv_idx),
            (nrm_map, nrm_vals, nrm_idx),
        )

        if not faces:
            continue

        pos_np = np.array(out_pos, dtype=np.float32)
        faces_np = np.array(faces, dtype=np.int64) + vert_offset
        merged_pos.append(pos_np)
        merged_faces.append(faces_np)
        merged_uvs.append(np.array(out_uv, dtype=np.float32))
        merged_nrms.append(np.array(out_nrm, dtype=np.float32))
        any_uv_global = any_uv_global or has_geom_uv
        all_nrm_global = all_nrm_global and has_geom_nrm
        vert_offset += pos_np.shape[0]

    if not merged_faces:
        raise ValueError("FBX file contains no valid triangles.")

    all_v = np.concatenate(merged_pos, axis=0)
    all_f = np.concatenate(merged_faces, axis=0)
    all_uv = np.concatenate(merged_uvs, axis=0) if any_uv_global else None
    all_n = np.concatenate(merged_nrms, axis=0) if all_nrm_global else None

    return Types.MESH(
        vertices=torch.from_numpy(all_v)[None],
        faces=torch.from_numpy(all_f)[None],
        uvs=torch.from_numpy(all_uv)[None] if all_uv is not None else None,
        normals=torch.from_numpy(all_n)[None] if all_n is not None else None,
    )


class ImageHearthLoad3DFile:
    """Loads an uploaded .glb, .obj, or binary/ASCII .fbx from ComfyUI's input directory."""

    CATEGORY = "imagehearth/3d"
    FUNCTION = "load"
    RETURN_TYPES = ("MESH",)
    RETURN_NAMES = ("mesh",)

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "mesh_file": ("STRING", {"default": ""}),
            }
        }

    def load(self, mesh_file):
        if not mesh_file or not str(mesh_file).strip():
            raise ValueError("mesh_file cannot be empty.")

        in_root = os.path.abspath(folder_paths.get_input_directory())
        candidate = folder_paths.get_annotated_filepath(str(mesh_file))

        if not os.path.isfile(candidate):
            candidate = os.path.abspath(os.path.join(in_root, str(mesh_file)))

        resolved = os.path.abspath(candidate)

        if not (resolved == in_root or resolved.startswith(in_root + os.sep)):
            raise ValueError(f"3D input file must reside inside ComfyUI input directory: {mesh_file!r}")

        if not os.path.isfile(resolved):
            raise FileNotFoundError(f"3D input file not found: {resolved}")

        ext = os.path.splitext(resolved)[1].lower().lstrip(".")

        if ext not in ("glb", "obj", "fbx"):
            raise ValueError(f"Unsupported 3D input format '.{ext}' (supported: .glb, .obj, .fbx).")

        with open(resolved, "rb") as handle:
            raw = handle.read()

        if not raw:
            raise ValueError(f"3D input file is empty: {resolved}")

        if ext == "fbx":
            mesh = _load_fbx_mesh(raw)
        else:
            file3d = Types.File3D(io.BytesIO(raw), file_format=ext)
            mesh = Get3DComponents.execute(file3d)[0]

        verts, faces, *_ = get_mesh_batch_item(mesh, 0)

        if verts.shape[0] == 0 or faces.shape[0] == 0:
            raise ValueError(f"3D mesh '{mesh_file}' has 0 vertices or 0 faces.")

        if not torch.isfinite(verts).all():
            raise ValueError(f"3D mesh '{mesh_file}' contains NaN or Inf vertex coordinates.")

        return (mesh,)


# ---- Reference Image Preparation + Native MV-Adapter SDXL Multiview & UV Baker -----------


def _estimate_border_foreground_alpha(rgb_hwc):
    """Lightweight border-color background matting fallback when BiRefNet is not installed."""
    h, w, _ = rgb_hwc.shape

    if h < 16 or w < 16:
        return torch.ones((h, w), dtype=torch.float32)

    pad = max(2, min(h, w) // 32)
    border = torch.cat(
        [
            rgb_hwc[:pad, :, :].reshape(-1, 3),
            rgb_hwc[-pad:, :, :].reshape(-1, 3),
            rgb_hwc[:, :pad, :].reshape(-1, 3),
            rgb_hwc[:, -pad:, :].reshape(-1, 3),
        ],
        dim=0,
    )

    # Only segment when the image border forms a coherent studio/solid backdrop.
    if float(border.std(dim=0).mean().item()) > 0.10:
        return torch.ones((h, w), dtype=torch.float32)

    bg_color = border.median(dim=0).values
    dist = (rgb_hwc - bg_color[None, None, :]).norm(dim=-1)
    alpha = ((dist - 0.06) / 0.10).clamp(0.0, 1.0)

    if float((alpha > 0.2).float().mean().item()) < 0.02:
        return torch.ones((h, w), dtype=torch.float32)

    return alpha


def _center_foreground_on_grey(rgb_hwc, alpha_hw, size=768):
    rgb_np = (rgb_hwc.clamp(0.0, 1.0).cpu().numpy() * 255.0).round().astype(np.uint8)
    alpha_np = alpha_hw.clamp(0.0, 1.0).cpu().numpy()
    fg_mask = alpha_np > 0.05
    has_cutout = bool(fg_mask.any() and (alpha_np < 0.95).any())

    if has_cutout:
        rgba = np.concatenate([rgb_np, (alpha_np[..., None] * 255.0).round().astype(np.uint8)], axis=-1)
        ys, xs = np.where(fg_mask)
        h, w = fg_mask.shape
        y0, y1 = max(int(ys.min()) - 1, 0), min(int(ys.max()) + 2, h)
        x0, x1 = max(int(xs.min()) - 1, 0), min(int(xs.max()) + 2, w)
        crop = rgba[y0:y1, x0:x1]
        ch, cw, _ = crop.shape
        target = int(size * 0.90)

        if ch >= cw:
            nh = target
            nw = max(1, round(cw * nh / ch))
        else:
            nw = target
            nh = max(1, round(ch * nw / cw))

        resized = np.array(Image.fromarray(crop, mode="RGBA").resize((nw, nh), Image.Resampling.BICUBIC))
        canvas = np.zeros((size, size, 4), dtype=np.uint8)
        top = (size - nh) // 2
        left = (size - nw) // 2
        canvas[top : top + nh, left : left + nw] = resized
        f = canvas.astype(np.float32) / 255.0
        comp = f[..., :3] * f[..., 3:4] + (1.0 - f[..., 3:4]) * 0.5
        return torch.from_numpy(comp).unsqueeze(0).float().clamp(0.0, 1.0)

    # Opaque reference image: letterbox onto neutral 0.5 grey without aspect distortion.
    h, w, _ = rgb_np.shape

    if h >= w:
        nh = size
        nw = max(1, round(w * size / h))
    else:
        nw = size
        nh = max(1, round(h * size / w))

    resized_rgb = np.array(Image.fromarray(rgb_np, mode="RGB").resize((nw, nh), Image.Resampling.BICUBIC))
    canvas = np.full((size, size, 3), 0.5, dtype=np.float32)
    top = (size - nh) // 2
    left = (size - nw) // 2
    canvas[top : top + nh, left : left + nw] = resized_rgb.astype(np.float32) / 255.0
    return torch.from_numpy(canvas).unsqueeze(0).float().clamp(0.0, 1.0)


class ImageHearthPrepareReference:
    """Prepares a 768x768 neutral-grey reference image for MV-Adapter (optional BiRefNet cutout)."""

    CATEGORY = "imagehearth/3d"
    FUNCTION = "prepare"
    RETURN_TYPES = ("IMAGE",)
    RETURN_NAMES = ("image",)

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE",),
                "remove_bg": ("BOOLEAN", {"default": True}),
                "birefnet_name": ("STRING", {"default": "birefnet.safetensors"}),
            },
            "optional": {
                "mask": ("MASK",),
            },
        }

    @torch.inference_mode()
    def prepare(self, image, remove_bg=True, birefnet_name="birefnet.safetensors", mask=None):
        rgb = image[0, ..., :3].detach().float().cpu().clamp(0.0, 1.0)
        h, w, _ = rgb.shape

        file_alpha = torch.ones((h, w), dtype=torch.float32)
        has_file_alpha = False

        if mask is not None:
            m = mask[0] if mask.ndim == 3 else mask
            m = m.detach().float().cpu().clamp(0.0, 1.0)

            if m.shape[-2:] != (h, w):
                m = F.interpolate(m[None, None], size=(h, w), mode="bilinear", align_corners=False)[0, 0]

            # ComfyUI LoadImage outputs mask = 1 - alpha.
            candidate_alpha = 1.0 - m

            if bool((candidate_alpha < 0.99).any() and (candidate_alpha > 0.01).any()):
                file_alpha = candidate_alpha
                has_file_alpha = True

        if not remove_bg:
            alpha = file_alpha
        else:
            birefnet_path = _find_model_file("background_removal", str(birefnet_name)) if birefnet_name else None

            if birefnet_path is not None:
                from comfy.bg_removal_model import load as load_bg_removal_model

                bg_model = load_bg_removal_model(birefnet_path)

                if bg_model is None:
                    raise RuntimeError(f"Invalid background removal model: {birefnet_path}")

                pred_mask = bg_model.encode_image(image[:1])[0].detach().float().cpu().clamp(0.0, 1.0)

                if pred_mask.shape[-2:] != (h, w):
                    pred_mask = F.interpolate(
                        pred_mask[None, None], size=(h, w), mode="bilinear", align_corners=False
                    )[0, 0]

                alpha = pred_mask if float(pred_mask.max().item()) > 0.05 else file_alpha
            elif has_file_alpha:
                alpha = file_alpha
            else:
                alpha = _estimate_border_foreground_alpha(rgb)

        return (_center_foreground_on_grey(rgb, alpha, size=768),)


class _MVAdapterResnetBlock(nn.Module):
    def __init__(self, channels):
        super().__init__()
        self.block1 = nn.Conv2d(channels, channels, kernel_size=3, padding=1)
        self.act = nn.ReLU()
        self.block2 = nn.Conv2d(channels, channels, kernel_size=1)

    def forward(self, x):
        return self.block2(self.act(self.block1(x))) + x


class _MVAdapterBlock(nn.Module):
    def __init__(self, in_channels, out_channels, num_res_blocks, down=False):
        super().__init__()
        self.downsample = nn.AvgPool2d(kernel_size=2, stride=2, ceil_mode=True) if down else None
        self.in_conv = (
            nn.Conv2d(in_channels, out_channels, kernel_size=1)
            if in_channels != out_channels
            else None
        )
        self.resnets = nn.Sequential(*[_MVAdapterResnetBlock(out_channels) for _ in range(num_res_blocks)])

    def forward(self, x):
        if self.downsample is not None:
            x = self.downsample(x)

        if self.in_conv is not None:
            x = self.in_conv(x)

        return self.resnets(x)


class _MVFullAdapterXL(nn.Module):
    def __init__(self, in_channels=6, channels=(320, 640, 1280, 1280), num_res_blocks=2, downscale_factor=16):
        super().__init__()
        self.unshuffle = nn.PixelUnshuffle(downscale_factor)
        self.conv_in = nn.Conv2d(
            in_channels * (downscale_factor ** 2), channels[0], kernel_size=3, padding=1
        )
        body = []

        for idx in range(len(channels)):
            if idx == 1:
                body.append(_MVAdapterBlock(channels[idx - 1], channels[idx], num_res_blocks))
            elif idx == 2:
                body.append(_MVAdapterBlock(channels[idx - 1], channels[idx], num_res_blocks, down=True))
            else:
                body.append(_MVAdapterBlock(channels[idx], channels[idx], num_res_blocks))

        self.body = nn.ModuleList(body)

    def forward(self, x):
        x = self.conv_in(self.unshuffle(x))
        features = []

        for block in self.body:
            x = block(x)
            features.append(x)

        return features


class _DecoupledMVRowColBlock(nn.Module):
    def __init__(self, dim, use_ref):
        super().__init__()
        self.use_ref = use_ref
        self.to_q_mv = nn.Linear(dim, dim, bias=False)
        self.to_k_mv = nn.Linear(dim, dim, bias=False)
        self.to_v_mv = nn.Linear(dim, dim, bias=False)
        self.to_out_mv = nn.ModuleList([nn.Linear(dim, dim, bias=True), nn.Dropout(0.0)])

        if use_ref:
            self.to_q_ref = nn.Linear(dim, dim, bias=False)
            self.to_k_ref = nn.Linear(dim, dim, bias=False)
            self.to_v_ref = nn.Linear(dim, dim, bias=False)
            self.to_out_ref = nn.ModuleList([nn.Linear(dim, dim, bias=True), nn.Dropout(0.0)])

    def forward_mv_ref(
        self,
        hidden_states,
        n_heads,
        num_views=6,
        mv_scale=1.0,
        ref_hidden=None,
        ref_is_zero=False,
        ref_scale=1.0,
    ):
        bsz, seq_len, dim = hidden_states.shape
        head_dim = dim // n_heads
        side = math.isqrt(seq_len)

        q_mv = self.to_q_mv(hidden_states).view(bsz, seq_len, n_heads, head_dim)
        k_mv = self.to_k_mv(hidden_states).view(bsz, seq_len, n_heads, head_dim)
        v_mv = self.to_v_mv(hidden_states).view(bsz, seq_len, n_heads, head_dim)

        q_mv = rearrange(q_mv, "(b nv) (ih iw) h c -> b nv ih iw h c", nv=num_views, ih=side, iw=side)
        k_mv = rearrange(k_mv, "(b nv) (ih iw) h c -> b nv ih iw h c", nv=num_views, ih=side, iw=side)
        v_mv = rearrange(v_mv, "(b nv) (ih iw) h c -> b nv ih iw h c", nv=num_views, ih=side, iw=side)

        q_0123 = rearrange(q_mv[:, 0:4], "b nv ih iw h c -> (b ih) h (nv iw) c")
        k_0123 = rearrange(k_mv[:, 0:4], "b nv ih iw h c -> (b ih) h (nv iw) c")
        v_0123 = rearrange(v_mv[:, 0:4], "b nv ih iw h c -> (b ih) h (nv iw) c")
        h_0123 = F.scaled_dot_product_attention(q_0123, k_0123, v_0123, dropout_p=0.0, is_causal=False)
        h_0123 = rearrange(h_0123, "(b ih) h (nv iw) c -> b nv (ih iw) (h c)", ih=side, iw=side)

        q_0245 = torch.cat([torch.flip(q_mv[:, [0]], [3]), q_mv[:, [2, 4, 5]]], dim=1)
        k_0245 = torch.cat([torch.flip(k_mv[:, [0]], [3]), k_mv[:, [2, 4, 5]]], dim=1)
        v_0245 = torch.cat([torch.flip(v_mv[:, [0]], [3]), v_mv[:, [2, 4, 5]]], dim=1)
        q_0245 = rearrange(q_0245, "b nv ih iw h c -> (b iw) h (nv ih) c")
        k_0245 = rearrange(k_0245, "b nv ih iw h c -> (b iw) h (nv ih) c")
        v_0245 = rearrange(v_0245, "b nv ih iw h c -> (b iw) h (nv ih) c")
        h_0245 = F.scaled_dot_product_attention(q_0245, k_0245, v_0245, dropout_p=0.0, is_causal=False)
        h_0245 = rearrange(h_0245, "(b iw) h (nv ih) c -> b nv ih iw (h c)", ih=side, iw=side)
        h_0245 = torch.cat([torch.flip(h_0245[:, [0]], [3]), h_0245[:, [1, 2, 3]]], dim=1)
        h_0245 = h_0245.reshape(h_0245.shape[0], 4, seq_len, dim)

        h_mv = (
            torch.stack(
                [
                    (h_0123[:, 0] + h_0245[:, 0]) * 0.5,
                    h_0123[:, 1],
                    (h_0123[:, 2] + h_0245[:, 1]) * 0.5,
                    h_0123[:, 3],
                    h_0245[:, 2],
                    h_0245[:, 3],
                ],
                dim=1,
            )
            .reshape(bsz, seq_len, dim)
            .to(hidden_states.dtype)
        )
        out = self.to_out_mv[0](h_mv) * mv_scale

        if self.use_ref:
            if ref_is_zero:
                out = out + self.to_out_ref[0].bias.to(hidden_states.dtype)[None, None, :] * ref_scale
            elif ref_hidden is not None:
                ref_h = ref_hidden.to(device=hidden_states.device, dtype=hidden_states.dtype)

                if ref_h.shape[0] == 1 and bsz > 1:
                    ref_h = ref_h.expand(bsz, -1, -1)

                q_ref = self.to_q_ref(hidden_states).view(bsz, seq_len, n_heads, head_dim).transpose(1, 2)
                k_ref = self.to_k_ref(ref_h).view(bsz, -1, n_heads, head_dim).transpose(1, 2)
                v_ref = self.to_v_ref(ref_h).view(bsz, -1, n_heads, head_dim).transpose(1, 2)
                h_ref = F.scaled_dot_product_attention(q_ref, k_ref, v_ref, dropout_p=0.0, is_causal=False)
                h_ref = h_ref.transpose(1, 2).reshape(bsz, seq_len, dim).to(hidden_states.dtype)
                out = out + self.to_out_ref[0](h_ref) * ref_scale

        return out


def _build_sdxl_mv_block_map():
    mapping = {}

    for attn_idx, bid in enumerate((4, 5)):
        for tf in range(2):
            mapping[("input", bid, tf)] = (
                f"down_blocks.1.attentions.{attn_idx}.transformer_blocks.{tf}.attn1",
                640,
            )

    for attn_idx, bid in enumerate((7, 8)):
        for tf in range(10):
            mapping[("input", bid, tf)] = (
                f"down_blocks.2.attentions.{attn_idx}.transformer_blocks.{tf}.attn1",
                1280,
            )

    for tf in range(10):
        mapping[("middle", 0, tf)] = (f"mid_block.attentions.0.transformer_blocks.{tf}.attn1", 1280)

    for attn_idx, bid in enumerate((0, 1, 2)):
        for tf in range(10):
            mapping[("output", bid, tf)] = (
                f"up_blocks.0.attentions.{attn_idx}.transformer_blocks.{tf}.attn1",
                1280,
            )

    for attn_idx, bid in enumerate((3, 4, 5)):
        for tf in range(2):
            mapping[("output", bid, tf)] = (
                f"up_blocks.1.attentions.{attn_idx}.transformer_blocks.{tf}.attn1",
                640,
            )

    return mapping


_SDXL_MV_BLOCK_MAP = _build_sdxl_mv_block_map()


class _MVAdapterModule(nn.Module):
    def __init__(self, use_ref):
        super().__init__()
        self.use_ref = use_ref
        self.adapter = _MVFullAdapterXL(in_channels=6)
        self.procs = nn.ModuleDict(
            {
                f"{sec}_{bid}_{tf}": _DecoupledMVRowColBlock(dim, use_ref=use_ref)
                for (sec, bid, tf), (_prefix, dim) in _SDXL_MV_BLOCK_MAP.items()
            }
        )

    @classmethod
    def from_safetensors(cls, path, dtype=torch.float16):
        sd = safetensors.torch.load_file(str(path), device="cpu")
        use_ref = any(".to_q_ref." in key for key in sd)
        mod = cls(use_ref=use_ref)

        adapter_sd = {key.removeprefix("adapter."): val for key, val in sd.items() if key.startswith("adapter.")}
        missing, unexpected = mod.adapter.load_state_dict(adapter_sd, strict=True)

        if missing or unexpected:
            raise RuntimeError(
                f"Incompatible MV-Adapter geometry T2I-Adapter weights in {path} "
                f"(missing={len(missing)}, unexpected={len(unexpected)})."
            )

        for (sec, bid, tf), (prefix, _dim) in _SDXL_MV_BLOCK_MAP.items():
            proc_prefix = f"{prefix}.processor."
            proc_sd = {
                key.removeprefix(proc_prefix): val
                for key, val in sd.items()
                if key.startswith(proc_prefix)
            }
            p_missing, p_unexp = mod.procs[f"{sec}_{bid}_{tf}"].load_state_dict(proc_sd, strict=True)

            if p_missing or p_unexp:
                raise RuntimeError(
                    f"Incompatible MV-Adapter attention weights at {prefix} in {path}."
                )

        return mod.to(dtype=dtype).eval()


def _shifted_euler_schedule(num_steps, shift_scale=8.0):
    betas = torch.linspace(0.00085 ** 0.5, 0.012 ** 0.5, 1000, dtype=torch.float64) ** 2
    alphas_cumprod = torch.cumprod(1.0 - betas, dim=0)
    snr = alphas_cumprod / (1.0 - alphas_cumprod)
    w = torch.arange(1000, dtype=torch.float64) / 999.0
    interp_snr = torch.exp(torch.log(snr) * (1.0 - w) + torch.log(snr / shift_scale) * w)
    shifted_ac = interp_snr / (1.0 + interp_snr)
    sigmas_table = ((1.0 - shifted_ac) / shifted_ac) ** 0.5

    step_ratio = 1000 // int(num_steps)
    timesteps = (np.arange(0, int(num_steps)) * step_ratio).round()[::-1].copy().astype(np.int64) + 1
    sigmas = [float(sigmas_table[int(t)].item()) for t in timesteps] + [0.0]
    return timesteps, sigmas


def _mv_ortho_cameras(device):
    elev_deg = torch.tensor([0.0, 0.0, 0.0, 0.0, 89.99, -89.99], dtype=torch.float32, device=device)
    azim_deg = torch.tensor([-90.0, 0.0, 90.0, 180.0, 90.0, 90.0], dtype=torch.float32, device=device)
    dist = torch.full((6,), 1.8, dtype=torch.float32, device=device)

    el = elev_deg * (math.pi / 180.0)
    az = azim_deg * (math.pi / 180.0)
    cam_pos = torch.stack(
        [dist * torch.cos(el) * torch.cos(az), dist * torch.cos(el) * torch.sin(az), dist * torch.sin(el)],
        dim=-1,
    )
    up_world = torch.tensor([0.0, 0.0, 1.0], dtype=torch.float32, device=device).expand(6, 3)
    lookat = F.normalize(-cam_pos, dim=-1)
    right = F.normalize(torch.cross(lookat, up_world, dim=-1), dim=-1)
    up = F.normalize(torch.cross(right, lookat, dim=-1), dim=-1)

    c2w = torch.zeros((6, 4, 4), dtype=torch.float32, device=device)
    c2w[:, :3, 0] = right
    c2w[:, :3, 1] = up
    c2w[:, :3, 2] = -lookat
    c2w[:, :3, 3] = cam_pos
    c2w[:, 3, 3] = 1.0
    w2c = torch.linalg.inv(c2w)

    left, right_b, bottom, top, near, far = -0.55, 0.55, -0.55, 0.55, 0.1, 100.0
    proj = torch.zeros((6, 4, 4), dtype=torch.float32, device=device)
    proj[:, 0, 0] = 2.0 / (right_b - left)
    proj[:, 1, 1] = -2.0 / (top - bottom)
    proj[:, 2, 2] = -2.0 / (far - near)
    proj[:, 0, 3] = -(right_b + left) / (right_b - left)
    proj[:, 1, 3] = -(top + bottom) / (top - bottom)
    proj[:, 2, 3] = -(far + near) / (far - near)
    proj[:, 3, 3] = 1.0
    mvp = proj @ w2c
    return w2c, mvp


def _canonical_mv_vertices(verts, faces):
    vmin = verts.amin(dim=0)
    vmax = verts.amax(dim=0)
    center = (vmin + vmax) * 0.5
    centered = verts - center
    max_abs = float(centered.abs().amax().clamp_min(1e-6).item())
    scaled = centered * (0.5 / max_abs)
    # glTF (+X right, +Y up, +Z front) -> MV-Adapter canonical (+X right, -Y front, +Z up)
    v_std = torch.stack([scaled[:, 0], -scaled[:, 2], scaled[:, 1]], dim=-1)
    n_std = _compute_vertex_normals(v_std, faces.long())
    return v_std, n_std


def _has_usable_uvs(verts, faces, uvs):
    if uvs is None or uvs.ndim != 2 or uvs.shape[0] != verts.shape[0] or uvs.shape[1] < 2:
        return False

    if not torch.isfinite(uvs[:, :2]).all():
        return False

    uv_np = uvs[:, :2].detach().cpu().numpy().astype(np.float32)

    if float(uv_np.min()) < -0.02 or float(uv_np.max()) > 1.02:
        return False

    span = uv_np.max(axis=0) - uv_np.min(axis=0)

    if float(span.min()) < 0.05:
        return False

    faces_np = faces.detach().cpu().numpy().astype(np.int64)
    tri_uv = uv_np[faces_np]
    e1 = tri_uv[:, 1] - tri_uv[:, 0]
    e2 = tri_uv[:, 2] - tri_uv[:, 0]
    tri_areas = np.abs(e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0]) * 0.5
    total_tri_area = float(tri_areas.sum())

    if total_tri_area < 0.02 or float((tri_areas > 1e-10).mean()) < 0.85:
        return False

    _, _, uv_mask = _rasterize_uv_barycentric(faces_np, _normalize_uvs_to_unit(uv_np), 256)
    covered_area = float(uv_mask.float().mean().item())

    if covered_area < 0.02:
        return False

    # Reject heavily overlapping/mirrored UVs where multiview baking would collide.
    overlap_ratio = total_tri_area / max(covered_area, 1e-6)
    return overlap_ratio <= 1.25


def _prepare_mesh_with_uvs(mesh, uv_size, device):
    verts, faces, _colors, uvs, _normals = get_mesh_batch_item(mesh, 0)
    v_cpu = verts.detach().cpu().float()
    f_cpu = faces.detach().cpu().to(torch.int32)

    if _has_usable_uvs(v_cpu, f_cpu, uvs):
        uv_unit = _normalize_uvs_to_unit(uvs[:, :2].detach().cpu().numpy().astype(np.float32))
        clean_mesh = Types.MESH(
            vertices=v_cpu[None],
            faces=f_cpu[None],
            uvs=torch.from_numpy(uv_unit)[None],
        )
        return MeshSmoothNormals.execute(clean_mesh, crease_angle=180.0)[0]

    v_np = v_cpu.numpy().astype(np.float32)
    extent = float(np.linalg.norm(v_np.max(axis=0) - v_np.min(axis=0))) if v_np.shape[0] else 0.0
    vmapping, indices, uvs_raw = _uv_unwrap(
        v_cpu.to(device),
        f_cpu.to(device).long(),
        "pec",
        int(uv_size),
        2,
        0.0002 * extent,
    )
    uvs_flipped = uvs_raw.copy()
    uvs_flipped[:, 1] = 1.0 - uvs_flipped[:, 1]
    unwrapped = _pack_uv_meshes(
        [torch.from_numpy(v_np[vmapping])],
        [torch.from_numpy(indices).to(torch.int32)],
        [torch.from_numpy(uvs_flipped.astype(np.float32))],
        None,
    )
    return MeshSmoothNormals.execute(unwrapped, crease_angle=180.0)[0]


@torch.no_grad()
def _rasterize_ortho_views(v_std, faces, n_std, mvp, w2c, size=768):
    dev = v_std.device
    nv = mvp.shape[0]
    h = w = int(size)
    f_cnt = faces.shape[0]

    v_homo = torch.cat([v_std, torch.ones((v_std.shape[0], 1), device=dev, dtype=torch.float32)], dim=-1)
    clip = torch.matmul(v_homo[None], mvp.permute(0, 2, 1))
    ndc_x = clip[:, :, 0] / clip[:, :, 3]
    ndc_y = clip[:, :, 1] / clip[:, :, 3]
    ndc_z = clip[:, :, 2] / clip[:, :, 3]

    px = (ndc_x + 1.0) * (0.5 * w)
    py = (ndc_y + 1.0) * (0.5 * h)

    pos_out = torch.zeros((nv, h, w, 3), dtype=torch.float32, device=dev)
    nrm_out = torch.zeros((nv, h, w, 3), dtype=torch.float32, device=dev)
    dep_out = torch.full((nv, h, w), 100.0, dtype=torch.float32, device=dev)
    msk_out = torch.zeros((nv, h, w), dtype=torch.bool, device=dev)

    if f_cnt == 0:
        return pos_out, nrm_out, dep_out, msk_out

    f_long = faces.long()
    v_tri_pos = v_std[f_long]
    v_tri_nrm = n_std[f_long]

    tile = 64
    eps = 1e-6

    for vid in range(nv):
        comfy.model_management.throw_exception_if_processing_interrupted()
        tx_all = px[vid][f_long]
        ty_all = py[vid][f_long]
        tz_all = ndc_z[vid][f_long]

        x0, x1, x2 = tx_all[:, 0], tx_all[:, 1], tx_all[:, 2]
        y0, y1, y2 = ty_all[:, 0], ty_all[:, 1], ty_all[:, 2]
        z0, z1, z2 = tz_all[:, 0], tz_all[:, 1], tz_all[:, 2]

        denom = (y1 - y2) * (x0 - x2) + (x2 - x1) * (y0 - y2)
        nondegen = denom.abs() > 1e-12

        xmin = torch.minimum(torch.minimum(x0, x1), x2).floor().clamp_(0, w - 1).long()
        xmax = torch.maximum(torch.maximum(x0, x1), x2).ceil().clamp_(0, w - 1).long()
        ymin = torch.minimum(torch.minimum(y0, y1), y2).floor().clamp_(0, h - 1).long()
        ymax = torch.maximum(torch.maximum(y0, y1), y2).ceil().clamp_(0, h - 1).long()

        zbuf = torch.full((h, w), 1e9, dtype=torch.float32, device=dev)
        fidx_buf = torch.full((h, w), -1, dtype=torch.long, device=dev)
        bary_buf = torch.zeros((h, w, 3), dtype=torch.float32, device=dev)

        for ry in range(0, h, tile):
            ry_end = min(ry + tile, h)

            for rx in range(0, w, tile):
                rx_end = min(rx + tile, w)
                tmask = nondegen & (xmin < rx_end) & (xmax >= rx) & (ymin < ry_end) & (ymax >= ry)

                if not tmask.any():
                    continue

                idx_all = torch.nonzero(tmask, as_tuple=True)[0]
                ys = torch.arange(ry, ry_end, dtype=torch.float32, device=dev) + 0.5
                xs = torch.arange(rx, rx_end, dtype=torch.float32, device=dev) + 0.5
                yy, xx = torch.meshgrid(ys, xs, indexing="ij")

                tz = zbuf[ry:ry_end, rx:rx_end]
                tf = fidx_buf[ry:ry_end, rx:rx_end]
                tb = bary_buf[ry:ry_end, rx:rx_end]

                for start in range(0, idx_all.numel(), 2048):
                    idx = idx_all[start : start + 2048]
                    sx0, sy0, sz0 = x0[idx][:, None, None], y0[idx][:, None, None], z0[idx][:, None, None]
                    sx1, sy1, sz1 = x1[idx][:, None, None], y1[idx][:, None, None], z1[idx][:, None, None]
                    sx2, sy2, sz2 = x2[idx][:, None, None], y2[idx][:, None, None], z2[idx][:, None, None]
                    sden = denom[idx][:, None, None]

                    b0 = ((sy1 - sy2) * (xx - sx2) + (sx2 - sx1) * (yy - sy2)) / sden
                    b1 = ((sy2 - sy0) * (xx - sx2) + (sx0 - sx2) * (yy - sy2)) / sden
                    b2 = 1.0 - b0 - b1
                    inside = (b0 >= -eps) & (b1 >= -eps) & (b2 >= -eps)

                    if not inside.any():
                        continue

                    z_interp = torch.where(inside, b0 * sz0 + b1 * sz1 + b2 * sz2, 1e9)
                    min_z, best_local = z_interp.min(dim=0)
                    closer = min_z < tz

                    if not closer.any():
                        continue

                    tz[closer] = min_z[closer]
                    tf[closer] = idx[best_local[closer]]
                    bsel = torch.stack(
                        [
                            b0.gather(0, best_local[None]).squeeze(0),
                            b1.gather(0, best_local[None]).squeeze(0),
                            b2.gather(0, best_local[None]).squeeze(0),
                        ],
                        dim=-1,
                    )
                    tb[closer] = bsel[closer]

        hit = fidx_buf >= 0
        msk_out[vid] = hit

        if hit.any():
            hit_f = fidx_buf[hit]
            hit_b = bary_buf[hit][:, :, None]
            p_hit = (hit_b * v_tri_pos[hit_f]).sum(dim=1)
            n_hit = F.normalize((hit_b * v_tri_nrm[hit_f]).sum(dim=1), dim=-1)
            pos_out[vid][hit] = p_hit
            nrm_out[vid][hit] = n_hit
            p_homo = torch.cat([p_hit, torch.ones((p_hit.shape[0], 1), device=dev)], dim=-1)
            p_cam = torch.matmul(p_homo, w2c[vid].T)
            dep_out[vid][hit] = -p_cam[:, 2]

    return pos_out, nrm_out, dep_out, msk_out


@torch.no_grad()
def _bake_multiview_to_uv(
    views_rgb,
    v_std,
    faces,
    n_std,
    uvs,
    view_pos,
    view_nrm,
    view_dep,
    view_msk,
    mvp,
    w2c,
    uv_size=2048,
    prefer_front=False,
):
    dev = v_std.device
    faces_np = faces.detach().cpu().numpy().astype(np.int64)
    uvs_np = _normalize_uvs_to_unit(uvs.detach().cpu().numpy().astype(np.float32))

    face_idx, bary, uv_mask = _rasterize_uv_barycentric(faces_np, uvs_np, int(uv_size))
    f_long = faces.long().to(dev)
    uv_pos = _interp_vertex_attr(v_std, f_long, face_idx, bary, uv_mask)
    _ = _interp_vertex_attr(n_std, f_long, face_idx, bary, uv_mask)

    view_nrm_cs = F.normalize(torch.einsum("vhwc,vdc->vhwd", view_nrm, w2c[:, :3, :3]), dim=-1)
    view_aoi = view_nrm_cs[..., 2].clamp(0.0, 1.0) * view_msk.float()

    gx = torch.tensor([[1, 0, -1], [2, 0, -2], [1, 0, -1]], device=dev, dtype=torch.float32).view(1, 1, 3, 3)
    gy = torch.tensor([[1, 2, 1], [0, 0, 0], [-1, -2, -1]], device=dev, dtype=torch.float32).view(1, 1, 3, 3)
    dx = F.conv2d(view_dep[:, None], gx, padding=1)
    dy = F.conv2d(view_dep[:, None], gy, padding=1)
    dgrad = F.max_pool2d((dx * dx + dy * dy).sqrt(), kernel_size=5, stride=1, padding=2)

    fg = view_msk[:, None].float()
    views_chw = views_rgb.to(dev).float().permute(0, 3, 1, 2)
    fg_blur = F.avg_pool2d(fg, kernel_size=5, stride=1, padding=2).clamp_min(1e-5)
    rgb_fg_spread = F.avg_pool2d(views_chw * fg, kernel_size=5, stride=1, padding=2) / fg_blur
    views_clean = torch.where(fg > 0.5, views_chw, rgb_fg_spread)

    u_sz = int(uv_size)
    uv_homo = torch.cat([uv_pos.reshape(-1, 3), torch.ones((u_sz * u_sz, 1), device=dev)], dim=-1)
    uv_clip = torch.matmul(uv_homo[None], mvp.permute(0, 2, 1)).view(6, u_sz, u_sz, 4)
    uv_ndc = uv_clip[..., :2] / uv_clip[..., 3:4]

    sampled_pos = F.grid_sample(view_pos.permute(0, 3, 1, 2), uv_ndc, mode="bilinear", align_corners=False).permute(0, 2, 3, 1)
    sampled_aoi = F.grid_sample(view_aoi[:, None], uv_ndc, mode="bilinear", align_corners=False)[:, 0]
    sampled_dgrad = F.grid_sample(dgrad, uv_ndc, mode="bilinear", align_corners=False)[:, 0]
    sampled_msk = F.grid_sample(fg, uv_ndc, mode="bilinear", align_corners=False)[:, 0]
    sampled_rgb = F.grid_sample(views_clean, uv_ndc, mode="bilinear", align_corners=False).permute(0, 2, 3, 1)

    pos_err = (sampled_pos - uv_pos[None]).norm(dim=-1)

    valid_strict = uv_mask[None] & (pos_err < 0.015) & (sampled_aoi > 0.15) & (sampled_dgrad < 0.12) & (sampled_msk > 0.85)
    valid_relaxed = uv_mask[None] & (pos_err < 0.035) & (sampled_aoi > 0.03) & (sampled_msk > 0.5)

    view_priors = torch.tensor(
        [1.35, 1.0, 1.0, 1.0, 0.95, 0.95] if prefer_front else [1.0, 1.0, 1.0, 1.0, 0.95, 0.95],
        device=dev,
        dtype=torch.float32,
    )[:, None, None]

    w_strict = ((sampled_aoi.clamp_min(1e-4) ** 4.0) * view_priors) * valid_strict.float()
    w_sum = w_strict.sum(dim=0, keepdim=True)
    covered_strict = w_sum.squeeze(0) > 1e-6

    w_rel = ((sampled_aoi.clamp_min(1e-4) ** 3.0) * view_priors) * valid_relaxed.float()
    w_rel_sum = w_rel.sum(dim=0, keepdim=True)
    covered_rel = w_rel_sum.squeeze(0) > 1e-6

    blended_strict = (w_strict[..., None] * sampled_rgb).sum(dim=0) / w_sum.permute(1, 2, 0).clamp_min(1e-6)
    blended_rel = (w_rel[..., None] * sampled_rgb).sum(dim=0) / w_rel_sum.permute(1, 2, 0).clamp_min(1e-6)

    atlas = torch.where(covered_strict[..., None], blended_strict, blended_rel)
    covered = covered_strict | covered_rel

    unseen_uv = uv_mask & (~covered)

    if unseen_uv.any() and covered.any():
        from scipy.spatial import cKDTree

        seen_pts = uv_pos[covered].detach().cpu().numpy()
        seen_cols = atlas[covered].detach().cpu().numpy()
        unseen_pts = uv_pos[unseen_uv].detach().cpu().numpy()
        tree = cKDTree(seen_pts)
        dists, nn_idx = tree.query(unseen_pts, k=min(4, len(seen_pts)), workers=-1)

        if nn_idx.ndim == 1:
            filled_cols = seen_cols[nn_idx]
        else:
            inv_w = 1.0 / np.maximum(dists, 1e-4)
            inv_w /= inv_w.sum(axis=1, keepdims=True)
            filled_cols = (seen_cols[nn_idx] * inv_w[..., None]).sum(axis=1)

        atlas[unseen_uv] = torch.from_numpy(filled_cols.astype(np.float32)).to(dev)
        covered = uv_mask

    filled_np = _jfa_fill_gpu(
        np.ascontiguousarray(atlas.clamp(0.0, 1.0).detach().cpu().numpy(), dtype=np.float32),
        covered.detach().cpu().numpy(),
    )
    return torch.from_numpy(filled_np).unsqueeze(0).clamp(0.0, 1.0)


class ImageHearthMVAdapterTexture:
    """Geometry-conditioned 6-view SDXL MV-Adapter synthesizer + UV projection baker."""

    CATEGORY = "imagehearth/3d"
    FUNCTION = "texture_mesh"
    RETURN_TYPES = ("MESH",)
    RETURN_NAMES = ("mesh",)

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "model": ("MODEL",),
                "positive": ("CONDITIONING",),
                "negative": ("CONDITIONING",),
                "vae": ("VAE",),
                "mesh": ("MESH",),
                "adapter_name": ("STRING", {"default": "mvadapter_tg2mv_sdxl.safetensors"}),
                "seed": ("INT", {"default": 0, "min": 0, "max": 0xFFFFFFFFFFFFFFFF}),
                "steps": ("INT", {"default": 28, "min": 1, "max": 100}),
                "cfg": ("FLOAT", {"default": 5.0, "min": 1.0, "max": 20.0}),
                "uv_size": ("INT", {"default": 2048, "min": 512, "max": 4096}),
            },
            "optional": {
                "reference_image": ("IMAGE",),
            },
        }

    @torch.inference_mode()
    def texture_mesh(
        self,
        model,
        positive,
        negative,
        vae,
        mesh,
        adapter_name,
        seed,
        steps,
        cfg,
        uv_size,
        reference_image=None,
    ):
        comfy.model_management.throw_exception_if_processing_interrupted()

        if not isinstance(mesh, Types.MESH):
            mesh = ImageHearthToComfyMesh().convert(mesh)[0]

        adapter_path = _find_model_file("diffusion_models", str(adapter_name))

        if adapter_path is None:
            raise FileNotFoundError(
                f"MV-Adapter weights '{adapter_name}' not found in {_model_roots('diffusion_models')}."
            )

        device = comfy.model_management.get_torch_device()
        effective_vram_mib = (
            (
                comfy.model_management.get_total_memory(device)
                - comfy.model_management.extra_reserved_memory()
            )
            / (1024.0 * 1024.0)
            if device.type == "cuda"
            else 0.0
        )
        stream_adapter = bool(
            device.type == "cuda" and (effective_vram_mib < 13000.0 or int(uv_size) <= 1024)
        )

        # 1. Ensure clean UVs while keeping original world-space vertex positions.
        mesh_uv = _prepare_mesh_with_uvs(mesh, int(uv_size), device)
        comfy.model_management.throw_exception_if_processing_interrupted()

        # 2. Render 6 orthogonal 768x768 position + normal maps, then park geometry maps on CPU during diffusion.
        verts_u, faces_u, _cols_u, uvs_u, _nrms_u = get_mesh_batch_item(mesh_uv, 0)
        verts_d = verts_u.to(device).float()
        faces_d = faces_u.to(device).long()
        v_std, n_std = _canonical_mv_vertices(verts_d, faces_d)
        w2c, mvp = _mv_ortho_cameras(device)

        pos_6, nrm_6, dep_6, msk_6 = _rasterize_ortho_views(v_std, faces_d, n_std, mvp, w2c, size=768)
        pos_vis = torch.where(msk_6[..., None], (pos_6 + 0.5).clamp(0.0, 1.0), 0.5)
        nrm_vis = torch.where(msk_6[..., None], (nrm_6 * 0.5 + 0.5).clamp(0.0, 1.0), 0.5)
        control_6ch_cpu = torch.cat([pos_vis, nrm_vis], dim=-1).permute(0, 3, 1, 2).contiguous().cpu()
        del pos_vis, nrm_vis, verts_d, faces_d

        pos_6_cpu = pos_6.cpu()
        nrm_6_cpu = nrm_6.cpu()
        dep_6_cpu = dep_6.cpu()
        msk_6_cpu = msk_6.cpu()
        v_std_cpu = v_std.cpu()
        n_std_cpu = n_std.cpu()
        w2c_cpu = w2c.cpu()
        mvp_cpu = mvp.cpu()
        del pos_6, nrm_6, dep_6, msk_6, v_std, n_std, w2c, mvp
        comfy.model_management.soft_empty_cache()

        # 3. Load MV-Adapter module on CPU and VAE-encode reference image (if ig2mv) before loading UNet.
        mv_mod = _MVAdapterModule.from_safetensors(adapter_path, dtype=torch.float16)
        ref_latents_cpu = None

        if mv_mod.use_ref and reference_image is not None:
            ref_rgb = reference_image[:1, :, :, :3]

            if ref_rgb.shape[1:3] != (768, 768):
                ref_rgb = F.interpolate(
                    ref_rgb.permute(0, 3, 1, 2), size=(768, 768), mode="bicubic", align_corners=False
                ).permute(0, 2, 3, 1).clamp(0.0, 1.0)

            raw_ref_lat = vae.encode(ref_rgb)
            ref_latents_cpu = model.model.process_latent_in(raw_ref_lat).detach().cpu()
            del raw_ref_lat
            comfy.model_management.soft_empty_cache()

        # 4. Load SDXL UNet (with any offset + user LoRA patches applied!) via ComfyUI model_management.
        num_views = 6
        h_img = w_img = 768
        comfy.model_management.load_models_gpu([model])
        base_model = model.model
        dtype = base_model.get_dtype_inference()
        stream_adapter = stream_adapter or model.is_dynamic()

        pos_cond = positive[0][0].to(device=device, dtype=dtype)
        pos_pooled = positive[0][1]["pooled_output"]
        neg_cond = negative[0][0].to(device=device, dtype=dtype)
        neg_pooled = negative[0][1]["pooled_output"]

        pos_y = base_model.encode_adm(
            pooled_output=pos_pooled,
            width=w_img,
            height=h_img,
            crop_w=0,
            crop_h=0,
            target_width=w_img,
            target_height=h_img,
        ).to(device=device, dtype=dtype)
        neg_y = base_model.encode_adm(
            pooled_output=neg_pooled,
            width=w_img,
            height=h_img,
            crop_w=0,
            crop_h=0,
            target_width=w_img,
            target_height=h_img,
        ).to(device=device, dtype=dtype)

        # Compute 6-view T2I-Adapter residuals once, then move adapter body back to CPU.
        mv_mod.adapter.to(device=device, dtype=dtype)
        raw_ctrl = mv_mod.adapter(control_6ch_cpu.to(device=device, dtype=dtype))
        mv_mod.adapter.to("cpu")
        del control_6ch_cpu

        if stream_adapter:
            ctrl_feats = [feat.detach().cpu() for feat in raw_ctrl]
            mv_mod.procs.to(dtype=dtype, device="cpu")
        else:
            ctrl_feats = [feat.detach().to(device=device, dtype=dtype) for feat in raw_ctrl]
            mv_mod.procs.to(device=device, dtype=dtype)

        del raw_ctrl

        state = {
            "mode": "denoise",
            "saved_n": {},
            "ref_cache": {},
            "ref_is_zero": False,
            "use_control": True,
        }

        def _block_key(extra_opts):
            blk = extra_opts.get("block")
            tfi = extra_opts.get("block_index", 0)

            if blk is None:
                return None

            key = f"{blk[0]}_{blk[1]}_{tfi}"
            return key if key in mv_mod.procs else None

        def attn1_in_patch(n, context_attn1, value_attn1, extra_options):
            key = _block_key(extra_options)

            if key is not None:
                if state["mode"] == "ref":
                    cached = n.detach().cpu() if stream_adapter else n.detach().clone()
                    state["ref_cache"][key] = cached
                else:
                    state["saved_n"][key] = n

            return n, context_attn1, value_attn1

        def attn1_out_patch(n_out, extra_options):
            if state["mode"] == "ref":
                return n_out

            key = _block_key(extra_options)

            if key is None:
                return n_out

            n_in = state["saved_n"].pop(key, None)

            if n_in is None:
                return n_out

            proc = mv_mod.procs[key]

            if stream_adapter:
                proc.to(device=n_in.device, dtype=n_in.dtype)

            try:
                delta = proc.forward_mv_ref(
                    n_in,
                    n_heads=extra_options["n_heads"],
                    num_views=num_views,
                    mv_scale=1.0,
                    ref_hidden=state["ref_cache"].get(key),
                    ref_is_zero=state["ref_is_zero"],
                    ref_scale=1.0,
                )
            finally:
                if stream_adapter:
                    proc.to("cpu")

            return n_out + delta.to(n_out.dtype)

        def input_after_skip_patch(h, transformer_options):
            if state["use_control"] and transformer_options.get("block") == ("input", 3):
                return h + ctrl_feats[0].to(device=h.device, dtype=h.dtype)

            return h

        def input_patch(h, transformer_options):
            if not state["use_control"]:
                return h

            blk = transformer_options.get("block")

            if blk == ("input", 5):
                return h + ctrl_feats[1].to(device=h.device, dtype=h.dtype)

            if blk == ("input", 8):
                return h + ctrl_feats[2].to(device=h.device, dtype=h.dtype)

            return h

        def middle_after_patch(args):
            if state["use_control"]:
                h = args["h"]
                return {"h": h + ctrl_feats[3].to(device=h.device, dtype=h.dtype)}

            return args

        base_t_opts = copy.deepcopy(model.model_options.get("transformer_options", {}))
        patches = copy.copy(base_t_opts.get("patches", {}))
        patches["attn1_patch"] = list(patches.get("attn1_patch", [])) + [attn1_in_patch]
        patches["attn1_output_patch"] = list(patches.get("attn1_output_patch", [])) + [attn1_out_patch]
        patches["input_block_patch_after_skip"] = list(patches.get("input_block_patch_after_skip", [])) + [
            input_after_skip_patch
        ]
        patches["input_block_patch"] = list(patches.get("input_block_patch", [])) + [input_patch]
        patches["middle_block_after_patch"] = list(patches.get("middle_block_after_patch", [])) + [
            middle_after_patch
        ]
        base_t_opts["patches"] = patches
        base_t_opts["prefetch_dynamic_vbars"] = model.is_dynamic()

        try:
            if mv_mod.use_ref and ref_latents_cpu is not None:
                comfy.model_management.throw_exception_if_processing_interrupted()
                state["mode"] = "ref"
                state["use_control"] = False
                t_zero = torch.zeros((1,), device=device, dtype=torch.float32)
                base_model.diffusion_model(
                    ref_latents_cpu.to(device=device, dtype=dtype),
                    t_zero,
                    context=pos_cond[:1],
                    y=pos_y[:1],
                    control=None,
                    transformer_options=copy.copy(base_t_opts),
                )
                del ref_latents_cpu

            num_steps = int(steps)
            cfg_val = float(cfg)
            timesteps, sigmas = _shifted_euler_schedule(num_steps, shift_scale=8.0)
            gen = torch.Generator(device="cpu").manual_seed(int(seed) & 0xFFFFFFFFFFFFFFFF)
            latents = (
                torch.randn((num_views, 4, h_img // 8, w_img // 8), generator=gen, dtype=torch.float32).to(device)
                * sigmas[0]
            )

            pos_ctx_6 = pos_cond.expand(num_views, -1, -1)
            neg_ctx_6 = neg_cond.expand(num_views, -1, -1)
            pos_y_6 = pos_y.expand(num_views, -1)
            neg_y_6 = neg_y.expand(num_views, -1)

            state["mode"] = "denoise"
            state["use_control"] = True
            pbar = comfy.utils.ProgressBar(num_steps)

            for step_i, t_int in enumerate(timesteps):
                comfy.model_management.throw_exception_if_processing_interrupted()
                sigma = sigmas[step_i]
                sigma_next = sigmas[step_i + 1]
                xc = (latents / ((sigma * sigma + 1.0) ** 0.5)).to(dtype)
                t_vec = torch.full((num_views,), float(t_int), device=device, dtype=torch.float32)

                if cfg_val > 1.0:
                    state["ref_is_zero"] = True
                    state["saved_n"].clear()
                    eps_uncond = base_model.diffusion_model(
                        xc,
                        t_vec,
                        context=neg_ctx_6,
                        y=neg_y_6,
                        control=None,
                        transformer_options=copy.copy(base_t_opts),
                    ).float()

                    comfy.model_management.throw_exception_if_processing_interrupted()
                    state["ref_is_zero"] = False
                    state["saved_n"].clear()
                    eps_cond = base_model.diffusion_model(
                        xc,
                        t_vec,
                        context=pos_ctx_6,
                        y=pos_y_6,
                        control=None,
                        transformer_options=copy.copy(base_t_opts),
                    ).float()
                    eps = eps_uncond + cfg_val * (eps_cond - eps_uncond)
                else:
                    state["ref_is_zero"] = False
                    state["saved_n"].clear()
                    eps = base_model.diffusion_model(
                        xc,
                        t_vec,
                        context=pos_ctx_6,
                        y=pos_y_6,
                        control=None,
                        transformer_options=copy.copy(base_t_opts),
                    ).float()

                latents = latents + eps * (sigma_next - sigma)
                pbar.update(1)

            decoded_lat = base_model.process_latent_out(latents).detach().cpu()
            del latents
        finally:
            mv_mod.to("cpu")
            state["saved_n"].clear()
            state["ref_cache"].clear()
            ctrl_feats.clear()
            comfy.model_management.soft_empty_cache()

        # 5. Decode 6 multiview latents via SDXL VAE one view at a time to keep VRAM low.
        comfy.model_management.throw_exception_if_processing_interrupted()
        views_list = []

        for view_idx in range(num_views):
            decoded_view = vae.decode(decoded_lat[view_idx : view_idx + 1]).clamp(0.0, 1.0).detach().cpu()
            views_list.append(decoded_view)

        views_rgb = torch.cat(views_list, dim=0)
        del decoded_lat, views_list
        comfy.model_management.soft_empty_cache()

        # 6. Project & bake 6 orthogonal views onto UV atlas + seam-dilate gutters.
        comfy.model_management.throw_exception_if_processing_interrupted()
        prefer_front = bool(mv_mod.use_ref and reference_image is not None)
        atlas = _bake_multiview_to_uv(
            views_rgb=views_rgb,
            v_std=v_std_cpu.to(device),
            faces=faces_u.to(device).long(),
            n_std=n_std_cpu.to(device),
            uvs=uvs_u.to(device).float(),
            view_pos=pos_6_cpu.to(device),
            view_nrm=nrm_6_cpu.to(device),
            view_dep=dep_6_cpu.to(device),
            view_msk=msk_6_cpu.to(device),
            mvp=mvp_cpu.to(device),
            w2c=w2c_cpu.to(device),
            uv_size=int(uv_size),
            prefer_front=prefer_front,
        ).cpu()
        comfy.model_management.soft_empty_cache()

        textured_mesh = ApplyTextureToMesh.execute(mesh_uv, atlas)[0]
        textured_mesh.vertex_colors = None
        textured_mesh.metallic_roughness = None
        textured_mesh.normal_map = None
        return (textured_mesh,)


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


def _add_cuda12_dll_directories():
    """En Windows, Python no busca las DLL de una extensión en el PATH: registra las de CUDA 12
    que spconv-cu126 necesita (paquetes nvidia-cuda-*-cu12)."""
    if os.name != "nt":
        return

    site_packages = sysconfig.get_paths()["purelib"]

    for package in ("cuda_runtime", "cuda_nvrtc"):
        folder = os.path.join(site_packages, "nvidia", package, "bin")

        if os.path.isdir(folder):
            os.add_dll_directory(folder)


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
        _add_cuda12_dll_directories()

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
    "ImageHearthLoad3DFile": ImageHearthLoad3DFile,
    "ImageHearthPrepareReference": ImageHearthPrepareReference,
    "ImageHearthMVAdapterTexture": ImageHearthMVAdapterTexture,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "ImageHearthLoadHi3DGen": "ImageHearth Load Hi3DGen (Offline)",
    "ImageHearthTripoSRColor": "ImageHearth TripoSR Vertex Color",
    "ImageHearthToComfyMesh": "ImageHearth Convert to Comfy Mesh",
    "ImageHearthSave3D": "ImageHearth Save 3D (GLB/OBJ/FBX)",
    "ImageHearthLoad3DFile": "ImageHearth Load 3D File (GLB/OBJ/FBX)",
    "ImageHearthPrepareReference": "ImageHearth Prepare 3D Reference Image",
    "ImageHearthMVAdapterTexture": "ImageHearth MV-Adapter 3D Texture",
}

if not HAS_3D:
    NODE_CLASS_MAPPINGS = {}
    NODE_DISPLAY_NAME_MAPPINGS = {}

if getattr(PromptServer, "instance", None) is not None:
    PromptServer.instance.routes.get("/imagehearth/status")(imagehearth_status)
