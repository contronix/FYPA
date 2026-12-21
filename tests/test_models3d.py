"""Component 3D bodies: mesh building, Altium placement, extraction records,
viewer metadata and the "3D bodies" Board Features row."""

from __future__ import annotations

import json
import struct
import zlib
from types import SimpleNamespace

import numpy as np
import pytest

from fypa import models3d
from fypa.altium import extract as X
from fypa.altium.loader import _build_bodies3d
from fypa.altium_viewer import PdnViewer

MM = 10000.0 / 0.0254      # Altium internal units per mm


@pytest.fixture(scope="module")
def qapp():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


def _glb(doc: dict, blob: bytes) -> bytes:
    text = json.dumps(doc).encode()
    text += b" " * (-len(text) % 4)
    blob += b"\0" * (-len(blob) % 4)
    body = (struct.pack("<II", len(text), 0x4E4F534A) + text
            + struct.pack("<II", len(blob), 0x004E4942) + blob)
    return struct.pack("<4sII", b"glTF", 2, 12 + len(body)) + body


def _volume(mesh: dict) -> float:
    """Signed volume; positive only for a closed, outward-wound mesh."""
    a, b, c = (mesh["pos"][mesh["idx"].reshape(-1, 3)[:, k]].astype(float)
               for k in range(3))
    return float(np.einsum("ij,ij->i", a, np.cross(b, c)).sum() / 6.0)


def test_read_glb_bakes_node_transform_units_and_colour() -> None:
    pos = np.array([[0, 0, 0], [0.001, 0, 0], [0, 0.001, 0]], np.float32)
    idx = np.array([0, 1, 2], np.uint16)
    blob = pos.tobytes() + idx.tobytes()
    mesh = models3d.read_glb(_glb({
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0, "translation": [0, 0, 0.002]}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0},
                                    "indices": 1, "material": 0}]}],
        "materials": [{"pbrMetallicRoughness":
                       {"baseColorFactor": [1.0, 0.0, 0.0, 1.0]}}],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5123, "count": 3, "type": "SCALAR"}],
        "bufferViews": [{"byteOffset": 0, "byteLength": 36},
                        {"byteOffset": 36, "byteLength": 6}],
    }, blob))
    # Metres -> mm, lifted 2 mm by the node.
    assert mesh["pos"].tolist() == [[0, 0, 2], [1, 0, 2], [0, 1, 2]]
    assert mesh["idx"].tolist() == [0, 1, 2]
    assert mesh["rgb"][0].tolist() == [255, 0, 0]
    # No NORMAL attribute: computed from the face.
    assert np.allclose(mesh["nrm"], [0, 0, 1])


def test_extrude_ring_is_a_closed_prism_even_when_concave() -> None:
    # An L: area 3, wound clockwise on purpose.
    ring = [(0, 0), (0, 2), (1, 2), (1, 1), (2, 1), (2, 0)]
    mesh = models3d.extrude_ring(ring, 0.5, 2.5, (10, 20, 30))
    assert _volume(mesh) == pytest.approx(3.0 * 2.0)
    assert mesh["pos"][:, 2].min() == 0.5 and mesh["pos"][:, 2].max() == 2.5
    assert np.allclose(np.linalg.norm(mesh["nrm"], axis=1), 1.0)
    assert set(map(tuple, mesh["rgb"].tolist())) == {(10, 20, 30)}
    assert len(models3d.extrude_ring(ring, 1.0, 1.0)["idx"]) == 0


def test_altium_matrix_keeps_height_positive_on_both_sides() -> None:
    p = np.array([1.0, 2.0, 3.0, 1.0])          # model point, 3 mm tall
    top = models3d.altium_model_matrix(0, 0, 90, 10, 20, 0.5) @ p
    assert np.allclose(top[:3], [10 - 2, 20 + 1, 3.5])
    bot = models3d.altium_model_matrix(0, 0, 90, 10, 20, 0.5, bottom=True) @ p
    # Turned over about X: y mirrors, the height still counts away from the
    # board (the viewer draws it downward).
    assert np.allclose(bot[:3], [10 - 2, 20 - 1, 3.5])
    # X first, then Z: a model modelled Y-up stands up along z.
    up = models3d.altium_model_matrix(90, 0, 0, 0, 0, 0) @ [0, 1, 0, 1]
    assert np.allclose(up[:3], [0, 0, 1])


def test_unreadable_step_gives_none_not_an_error() -> None:
    assert models3d.tessellate_steps([b"not a step file"]) == [None]


# --- extraction ---------------------------------------------------------------

def _vertex(x_mm: float, y_mm: float):
    return SimpleNamespace(x=x_mm * MM, y=y_mm * MM, is_round=False, radius=0)


def _body(**kw):
    square = [_vertex(0, 0), _vertex(2, 0), _vertex(2, 1), _vertex(0, 1)]
    base = {"component_index": 0, "model_type": 0, "model_id": "",
            "outline": square, "standoff_height": 0.0,
            "overall_height": 1.5 * MM, "body_color_3d": 0x112233,
            "model_cylinder_radius": 0.0, "model_2d_x": 5 * MM,
            "model_2d_y": 6 * MM, "model_3d_rotx": 0.0, "model_3d_roty": 0.0,
            "model_3d_rotz": 0.0, "model_3d_dz": 0.0}
    return SimpleNamespace(**{**base, **kw})


_TRI = {"pos": np.array([[0, 0, 0], [1, 0, 0], [0, 1, 1]], np.float32),
        "nrm": np.tile(np.array([0, 0, 1], np.float32), (3, 1)),
        "rgb": np.full((3, 3), 200, np.uint8),
        "idx": np.arange(3, dtype=np.uint32)}


def _extract(bodies, models=(), monkeypatch=None, meshes=None):
    pcb = SimpleNamespace(
        component_bodies=bodies,
        components=[SimpleNamespace(designator="U1", layer="TOP"),
                    SimpleNamespace(designator="C7", layer="BOTTOM")],
        get_embedded_model_entries=lambda: list(models))
    if monkeypatch is not None:
        monkeypatch.setattr(models3d, "tessellate_steps",
                            lambda steps, cache_dir=None: list(meshes))
    return X._extract_bodies3d(pcb, 1.0, 2.0, None)


def test_extruded_body_becomes_an_origin_corrected_prism() -> None:
    out = _extract([_body(component_index=1)])
    (b,) = out["bodies3d"]
    assert (b.designator, b.bottom, b.mesh) == ("C7", True, -1)
    assert [(round(v.pos.x, 6), round(v.pos.y, 6)) for v in b.outline] == [
        (-1, -2), (1, -2), (1, -1), (-1, -1)]
    assert (b.z0_mm, round(b.z1_mm, 6)) == (0.0, 1.5)
    assert b.rgb == (0x33, 0x22, 0x11)          # stored as 0x00BBGGRR
    assert out["models3d"] == ()


def test_upright_cylinder_is_traced_as_a_circle() -> None:
    (b,) = _extract([_body(model_type=2, model_cylinder_radius=0.5 * MM)])[
        "bodies3d"]
    r = [np.hypot(v.pos.x - 4.0, v.pos.y - 4.0) for v in b.outline]
    assert len(r) == 24 and np.allclose(r, 0.5)


def test_step_body_places_its_shared_model(monkeypatch) -> None:
    step = b"ISO-10303-21;\nfake"
    entry = (SimpleNamespace(id="{A}"), zlib.compress(step))
    out = _extract(
        [_body(model_type=1, model_id="{A}", model_3d_rotz=90.0),
         _body(model_type=1, model_id="{A}", component_index=1),
         _body(model_type=1, model_id="{MISSING}")],
        models=[entry, entry], monkeypatch=monkeypatch, meshes=[_TRI])
    a, b, fallback = out["bodies3d"]
    assert len(out["models3d"]) == 1 and a.mesh == b.mesh == 0
    m = np.asarray(a.matrix).reshape(4, 4)
    assert np.allclose(m @ [1, 0, 0, 1], [4, 5, 0, 1])     # (5, 6) - origin
    assert b.bottom and not a.bottom
    # A model that is not embedded falls back to the body's outline.
    assert fallback.mesh == -1 and len(fallback.outline) == 4


def test_untessellatable_model_falls_back_to_the_outline(monkeypatch) -> None:
    entry = (SimpleNamespace(id="{A}"), zlib.compress(b"ISO-10303-21;x"))
    out = _extract([_body(model_type=1, model_id="{A}")], models=[entry],
                   monkeypatch=monkeypatch, meshes=[None])
    assert out["models3d"] == () and out["bodies3d"][0].mesh == -1


# --- viewer metadata ----------------------------------------------------------

def _proj(monkeypatch):
    step = b"ISO-10303-21;\nfake"
    entry = (SimpleNamespace(id="{A}"), zlib.compress(step))
    out = _extract(
        [_body(model_type=1, model_id="{A}"),
         _body(), _body(component_index=1), _body(component_index=1)],
        models=[entry], monkeypatch=monkeypatch, meshes=[_TRI])
    return SimpleNamespace(**out)


def test_metadata_merges_simple_bodies_per_side(monkeypatch) -> None:
    md = _build_bodies3d(_proj(monkeypatch), None)
    assert md is not None
    # The STEP instance, then one merged mesh per side.
    assert md["mesh"].tolist() == [0, 1, 2]
    assert md["bottom"].tolist() == [False, False, True]
    assert md["matrix"].shape == (3, 4, 4)
    box = 12                                     # triangles of one prism
    assert [len(m["idx"]) // 3 for m in md["meshes"]] == [1, box, 2 * box]


def test_metadata_leaves_out_not_fitted_parts(monkeypatch) -> None:
    md = _build_bodies3d(_proj(monkeypatch), {"u1"})
    assert md is not None
    assert md["bottom"].tolist() == [True]
    assert _build_bodies3d(_proj(monkeypatch), {"U1", "C7"}) is None
    assert _build_bodies3d(SimpleNamespace(bodies3d=(), models3d=()), None) is None


# --- the Board Features row ---------------------------------------------------

class _FakeGL:
    def __init__(self) -> None:
        self.pushed = []
        self.alpha = None

    def set_bodies3d(self, *args) -> None:
        self.pushed.append(args)

    def clear_bodies3d(self) -> None:
        self.pushed.append(None)

    def set_bodies3d_alpha(self, top, bottom) -> None:
        self.alpha = (top, bottom)


class _Box:
    def __init__(self) -> None:
        self.on = False

    def isChecked(self) -> bool:
        return self.on

    def setChecked(self, on: bool) -> None:
        self.on = on


class _RowStub:
    _init_overlay_state = PdnViewer._init_overlay_state
    _load_overlay_colors_from_project = PdnViewer._load_overlay_colors_from_project
    _load_overlay_visibility_from_project = (
        PdnViewer._load_overlay_visibility_from_project)
    _overlay_side_states = PdnViewer._overlay_side_states
    _overlay_side_alpha = PdnViewer._overlay_side_alpha
    _refresh_bodies3d = PdnViewer._refresh_bodies3d
    _on_overlay_changed = PdnViewer._on_overlay_changed
    _refresh_view_menu_labels = PdnViewer._refresh_view_menu_labels
    _bodies3d_shown = PdnViewer._bodies3d_shown
    _toggle_bodies3d = PdnViewer._toggle_bodies3d
    _build_overlay_list = lambda self: None     # noqa: E731 - no widgets here

    def __init__(self, bodies) -> None:
        self._project = None
        self.metadata = {"bodies3d": bodies}
        self._gl_viewer = _FakeGL()
        self._physicals = ["Top", "Bottom"]
        self._layer_z_for = {"Top": 0.0, "Bottom": -1.6}.__getitem__
        self.view_3d_box = _Box()
        PdnViewer._init_overlay_state(self)


def test_row_starts_hidden_and_drives_each_side(monkeypatch) -> None:
    bodies = _build_bodies3d(_proj(monkeypatch), None)
    v = _RowStub(bodies)
    v._on_overlay_changed("bodies3d")
    assert v._gl_viewer.alpha == (0.0, 0.0)
    assert v._gl_viewer.pushed[0][-2:] == (0.0, -1.6)

    st = v._overlay_state["bodies3d"]
    st["both"]["vis"] = "all"
    st["both"]["alpha_step"] = 4
    v._on_overlay_changed("bodies3d")
    assert v._gl_viewer.alpha == (0.5, 0.5)
    st["split"] = True
    st["top"]["vis"] = "all"
    v._on_overlay_changed("bodies3d")
    assert v._gl_viewer.alpha == (1.0, 0.0)
    # The geometry went to the GPU once, not on every row change.
    assert len(v._gl_viewer.pushed) == 1


def test_row_clears_bodies_of_a_design_without_them(monkeypatch) -> None:
    v = _RowStub(_build_bodies3d(_proj(monkeypatch), None))
    v._refresh_bodies3d()
    v.metadata = {}
    v._refresh_bodies3d()
    assert v._gl_viewer.pushed[-1] is None and v._gl_viewer.alpha == (0.0, 0.0)


def test_view_menu_switch_shows_both_sides_and_enters_3d(monkeypatch) -> None:
    v = _RowStub(_build_bodies3d(_proj(monkeypatch), None))
    v._overlay_state["bodies3d"]["split"] = True
    v._toggle_bodies3d()
    assert v._bodies3d_shown() and v._gl_viewer.alpha == (1.0, 1.0)
    assert v.view_3d_box.isChecked()
    v._toggle_bodies3d()
    assert not v._bodies3d_shown() and v._gl_viewer.alpha == (0.0, 0.0)
    assert v.view_3d_box.isChecked()             # hiding leaves the view alone


def test_view_menu_item_follows_the_row(qapp, monkeypatch) -> None:
    from PySide6.QtWidgets import QCheckBox, QComboBox, QMainWindow

    v = PdnViewer.__new__(PdnViewer)
    QMainWindow.__init__(v)
    for name in ("view_3d_box", "heatmap_vias_box", "colour_stubs_box",
                 "show_mesh_box"):
        setattr(v, name, QCheckBox())
    v.relief_combo = QComboBox()
    v.relief_combo.addItems(["off", "per layer", "ignoring layers"])
    v._project = None
    v.metadata = {}
    v._init_overlay_state()
    PdnViewer._build_view_menu(v)
    v._refresh_view_menu_labels()
    assert not v._act_bodies3d.isEnabled()       # a design without bodies
    assert v._act_bodies3d.text() == "3D bodies [hidden]"

    v.metadata = {"bodies3d": _build_bodies3d(_proj(monkeypatch), None)}
    v._overlay_state["bodies3d"]["both"]["vis"] = "all"
    v._refresh_view_menu_labels()
    assert v._act_bodies3d.isEnabled()
    assert v._act_bodies3d.text() == "3D bodies [shown]"
