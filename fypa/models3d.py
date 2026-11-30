"""Triangle meshes of component 3D bodies, for the viewer's 3D view.

A mesh is a plain dict of numpy arrays so it pickles into the extract cache
and the solve metadata without a class to keep importable:

``pos``  (N, 3) float32  vertex positions, mm
``nrm``  (N, 3) float32  unit vertex normals
``rgb``  (N, 3) uint8    vertex colour (sRGB)
``idx``  (M,)   uint32   triangle indices, three per triangle

STEP models are tessellated by ``wn-geometer`` (an altium-monkey runtime
dependency, so nothing new to install); extruded and cylinder bodies are
built here.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import struct
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

_DEFAULT_RGB = (128, 128, 128)
# glTF accessor componentType -> numpy dtype, and type -> component count.
_GLTF_DTYPES = {5120: np.int8, 5121: np.uint8, 5122: np.int16,
                5123: np.uint16, 5125: np.uint32, 5126: np.float32}
_GLTF_WIDTHS = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}


def empty_mesh() -> dict:
    return {"pos": np.zeros((0, 3), np.float32),
            "nrm": np.zeros((0, 3), np.float32),
            "rgb": np.zeros((0, 3), np.uint8),
            "idx": np.zeros((0,), np.uint32)}


def merge_meshes(meshes) -> dict:
    """One mesh holding every triangle of ``meshes``."""
    meshes = [m for m in meshes if len(m["idx"])]
    if not meshes:
        return empty_mesh()
    offsets = np.cumsum([0] + [len(m["pos"]) for m in meshes[:-1]])
    return {
        "pos": np.concatenate([m["pos"] for m in meshes]),
        "nrm": np.concatenate([m["nrm"] for m in meshes]),
        "rgb": np.concatenate([m["rgb"] for m in meshes]),
        "idx": np.concatenate([m["idx"] + np.uint32(o)
                               for m, o in zip(meshes, offsets)]),
    }


# --- STEP -> mesh ---------------------------------------------------------------

def _node_matrix(node: dict) -> np.ndarray:
    if "matrix" in node:
        return np.asarray(node["matrix"], np.float64).reshape(4, 4).T
    m = np.eye(4)
    if "rotation" in node:
        x, y, z, w = node["rotation"]
        m[:3, :3] = [
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
        ]
    if "scale" in node:
        m[:3, :3] *= np.asarray(node["scale"], np.float64)[None, :]
    if "translation" in node:
        m[:3, 3] = node["translation"]
    return m


def read_glb(glb: bytes) -> dict:
    """Flatten a binary glTF into one mesh in millimetres (glTF is metres).

    Node transforms are baked in; each primitive takes its material's base
    colour. Only indexed-or-not triangle primitives are read - lines and
    points carry nothing a solid body needs."""
    magic, _version, _length = struct.unpack_from("<4sII", glb, 0)
    if magic != b"glTF":
        raise ValueError("not a GLB file")
    json_len, _ = struct.unpack_from("<II", glb, 12)
    doc = json.loads(glb[20:20 + json_len])
    bin_start = 20 + json_len + 8
    views = doc.get("bufferViews", [])
    accessors = doc.get("accessors", [])

    def read(index: int) -> np.ndarray:
        acc = accessors[index]
        view = views[acc["bufferView"]]
        dtype = np.dtype(_GLTF_DTYPES[acc["componentType"]])
        width = _GLTF_WIDTHS[acc["type"]]
        start = bin_start + view.get("byteOffset", 0) + acc.get("byteOffset", 0)
        stride = view.get("byteStride") or dtype.itemsize * width
        raw = np.ndarray((acc["count"], width), dtype=dtype, buffer=glb,
                         offset=start, strides=(stride, dtype.itemsize))
        return np.array(raw)

    def colour(prim: dict) -> tuple[int, int, int]:
        mat = prim.get("material")
        if mat is None:
            return _DEFAULT_RGB
        factor = (doc["materials"][mat].get("pbrMetallicRoughness", {})
                  .get("baseColorFactor"))
        if not factor:
            return _DEFAULT_RGB
        # baseColorFactor is linear; the viewer's colours are sRGB.
        r, g, b = (int(round(255 * max(0.0, min(1.0, c)) ** (1 / 2.2)))
                   for c in factor[:3])
        return r, g, b

    parts: list[dict] = []

    def walk(node_index: int, parent: np.ndarray) -> None:
        node = doc["nodes"][node_index]
        world = parent @ _node_matrix(node)
        if "mesh" in node:
            rot = world[:3, :3]
            # Normals transform by the inverse transpose (handles scale).
            nrot = np.linalg.inv(rot).T
            for prim in doc["meshes"][node["mesh"]]["primitives"]:
                attrs = prim.get("attributes", {})
                if prim.get("mode", 4) != 4 or "POSITION" not in attrs:
                    continue
                pos = read(attrs["POSITION"]).astype(np.float64)
                pos = (pos @ rot.T + world[:3, 3]) * 1000.0
                idx = (read(prim["indices"]).ravel().astype(np.uint32)
                       if "indices" in prim
                       else np.arange(len(pos), dtype=np.uint32))
                idx = idx[:len(idx) // 3 * 3]
                if "NORMAL" in attrs:
                    nrm = read(attrs["NORMAL"]).astype(np.float64) @ nrot.T
                else:
                    nrm = _vertex_normals(pos, idx)
                parts.append({
                    "pos": pos.astype(np.float32),
                    "nrm": _unit(nrm).astype(np.float32),
                    "rgb": np.tile(np.asarray(colour(prim), np.uint8),
                                   (len(pos), 1)),
                    "idx": idx,
                })
        for child in node.get("children", []):
            walk(child, world)

    scenes = doc.get("scenes") or [{"nodes": list(range(len(doc.get("nodes", []))))}]
    for root in scenes[doc.get("scene", 0)].get("nodes", []):
        walk(root, np.eye(4))
    return merge_meshes(parts)


def _unit(v: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(v, axis=1, keepdims=True)
    n[n == 0.0] = 1.0
    return v / n


def _vertex_normals(pos: np.ndarray, idx: np.ndarray) -> np.ndarray:
    tri = idx.reshape(-1, 3)
    face = np.cross(pos[tri[:, 1]] - pos[tri[:, 0]],
                    pos[tri[:, 2]] - pos[tri[:, 0]])
    out = np.zeros_like(pos)
    for k in range(3):
        np.add.at(out, tri[:, k], face)
    return out


def step_key(step: bytes) -> str:
    """Content key of a STEP payload - the mesh-cache file name."""
    return hashlib.sha1(step).hexdigest()


def tessellate_step(step: bytes) -> dict:
    """Mesh of a STEP model, in the model's own frame (mm)."""
    import geometer
    return read_glb(geometer.step_to_glb(step))


def _cached_step_mesh(step: bytes, cache_dir: Path | None) -> dict | None:
    """``tessellate_step`` behind a per-model ``.npz`` in ``cache_dir``.
    ``None`` for a model geometer cannot read - the caller falls back to the
    body's extruded outline."""
    path = cache_dir / f"{step_key(step)}.npz" if cache_dir else None
    if path is not None and path.exists():
        try:
            with np.load(path) as z:
                return {k: z[k] for k in ("pos", "nrm", "rgb", "idx")}
        except Exception as e:  # noqa: BLE001 - a bad cache file is rebuilt
            log.debug("3D model cache %s unreadable: %s", path.name, e)
    try:
        mesh = tessellate_step(step)
    except Exception as e:  # noqa: BLE001 - one bad model must not stop a load
        log.warning("3D model could not be tessellated: %s", e)
        return None
    if path is not None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".{os.getpid()}.tmp.npz")
            np.savez(tmp, **mesh)
            os.replace(tmp, path)
        except OSError as e:
            log.debug("3D model cache %s not written: %s", path.name, e)
    return mesh


def tessellate_steps(steps: list[bytes],
                     cache_dir: Path | None = None) -> list[dict | None]:
    """Mesh for each STEP payload, in order; ``None`` where one failed.

    geometer runs as a child process per model, so threads give real
    parallelism here."""
    if not steps:
        return []
    with ThreadPoolExecutor(max_workers=min(len(steps),
                                            os.cpu_count() or 4)) as pool:
        return list(pool.map(lambda s: _cached_step_mesh(s, cache_dir), steps))


# --- simple bodies ---------------------------------------------------------------

def extrude_ring(ring, z0: float, z1: float, rgb=_DEFAULT_RGB) -> dict:
    """Prism over the closed polygon ``ring`` ((n, 2), mm) from ``z0`` to
    ``z1``. Caps are triangulated with ``triangle`` so concave outlines stay
    correct."""
    pts = np.asarray(ring, np.float64)
    if len(pts) >= 2 and np.allclose(pts[0], pts[-1]):
        pts = pts[:-1]
    n = len(pts)
    if n < 3 or z1 <= z0:
        return empty_mesh()
    # Counter-clockwise, so the side normals below point outward.
    x, y = pts[:, 0], pts[:, 1]
    if np.sum(x * np.roll(y, -1) - np.roll(x, -1) * y) < 0.0:
        pts = pts[::-1]
    import triangle
    try:
        tri = triangle.triangulate(
            {"vertices": pts,
             "segments": np.column_stack([np.arange(n),
                                          (np.arange(n) + 1) % n])}, "pQ")
        cap_xy = np.asarray(tri["vertices"], np.float64)
        cap = np.asarray(tri["triangles"], np.uint32)
    except Exception:  # noqa: BLE001 - self-intersecting outline: skip caps
        cap_xy, cap = pts, np.zeros((0, 3), np.uint32)
    m = len(cap_xy)
    nxt = np.roll(pts, -1, axis=0)
    edge = nxt - pts
    side_n = _unit(np.column_stack([edge[:, 1], -edge[:, 0], np.zeros(n)]))
    # Four own vertices per side wall, so each wall is flat-shaded.
    side_pos = np.concatenate([
        np.column_stack([pts, np.full(n, z0)]),
        np.column_stack([nxt, np.full(n, z0)]),
        np.column_stack([nxt, np.full(n, z1)]),
        np.column_stack([pts, np.full(n, z1)]),
    ])
    a = np.arange(n, dtype=np.uint32) + 2 * m
    side_idx = np.column_stack([a, a + n, a + 2 * n,
                                a, a + 2 * n, a + 3 * n]).ravel()
    pos = np.concatenate([
        np.column_stack([cap_xy, np.full(m, z1)]),
        np.column_stack([cap_xy, np.full(m, z0)]),
        side_pos,
    ])
    nrm = np.concatenate([
        np.tile([0.0, 0.0, 1.0], (m, 1)),
        np.tile([0.0, 0.0, -1.0], (m, 1)),
        np.tile(side_n, (4, 1)),
    ])
    idx = np.concatenate([cap.ravel(), (cap[:, ::-1] + m).ravel(), side_idx])
    return {"pos": pos.astype(np.float32), "nrm": nrm.astype(np.float32),
            "rgb": np.tile(np.asarray(rgb, np.uint8), (len(pos), 1)),
            "idx": idx.astype(np.uint32)}


def cylinder(cx: float, cy: float, radius: float, z0: float, z1: float,
             rgb=_DEFAULT_RGB, segments: int = 24) -> dict:
    ang = np.linspace(0.0, 2.0 * math.pi, segments, endpoint=False)
    ring = np.column_stack([cx + radius * np.cos(ang),
                            cy + radius * np.sin(ang)])
    return extrude_ring(ring, z0, z1, rgb)


# --- placement -------------------------------------------------------------------

def _rot(axis: int, degrees: float) -> np.ndarray:
    c, s = math.cos(math.radians(degrees)), math.sin(math.radians(degrees))
    i, j = [(1, 2), (2, 0), (0, 1)][axis]
    m = np.eye(3)
    m[i, i], m[i, j], m[j, i], m[j, j] = c, -s, s, c
    return m


def altium_model_matrix(rot_x: float, rot_y: float, rot_z: float,
                        x_mm: float, y_mm: float, dz_mm: float,
                        bottom: bool = False) -> np.ndarray:
    """4x4 from a STEP model's frame to the board frame, as Altium places it:
    rotate about X, then Y, then Z, then move to ``(x, y)`` and lift by
    ``dz``. The result's z is the height above the surface the part is
    mounted on, for either side. A bottom-side part is turned over about the
    X axis; with z kept as a height that shows here as a mirror in y, and
    becomes the proper flip once the viewer draws the height downward.
    (Checked against the body outlines and heights Altium stores.)"""
    m = np.eye(4)
    m[:3, :3] = _rot(2, rot_z) @ _rot(1, rot_y) @ _rot(0, rot_x)
    if bottom:
        m[:3, :3] = np.diag([1.0, -1.0, 1.0]) @ m[:3, :3]
    m[:3, 3] = (x_mm, y_mm, dz_mm)
    return m


def transformed(mesh: dict, matrix: np.ndarray) -> dict:
    """``mesh`` moved by the 4x4 ``matrix`` (rotation + translation)."""
    rot = np.asarray(matrix, np.float64)[:3, :3]
    return {
        "pos": (mesh["pos"] @ rot.T + matrix[:3, 3]).astype(np.float32),
        "nrm": (mesh["nrm"] @ rot.T).astype(np.float32),
        "rgb": mesh["rgb"], "idx": mesh["idx"],
    }
