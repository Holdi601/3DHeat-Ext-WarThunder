"""Placed objects as instanced kinds in their whole LOD chain (`levelkinds`, `level._add_instanced`), on built data."""

from __future__ import annotations

import json
import struct

import numpy as np
import pytest

import levelsynth
from heat3d_ext_warthunder import level as lv
from heat3d_ext_warthunder.levelkinds import chain, make_kinds, nearest_trs, placements, quaternions, shape_frame
from heat3d_ext_warthunder.rendinst import RENDINST_CLASS

_CUBE_V = np.array([[-1, 0, -1], [1, 0, -1], [1, 0, 1], [-1, 0, 1], [-1, 2, -1], [1, 2, -1], [1, 2, 1], [-1, 2, 1]], float)
_CUBE_F = np.array([[0, 2, 1], [0, 3, 2], [4, 5, 6], [4, 6, 7], [0, 1, 5], [0, 5, 4],
                    [1, 2, 6], [1, 6, 5], [2, 3, 7], [2, 7, 6], [3, 0, 4], [3, 4, 7]])
_ROOF_V = np.array([[-1, 2, -1], [1, 2, -1], [0, 3, 0]], float)


def _rot(axis, angle):
    axis = np.asarray(axis, float) / np.linalg.norm(axis)
    k = np.array([[0, -axis[2], axis[1]], [axis[2], 0, -axis[0]], [-axis[1], axis[0], 0]])
    return np.eye(3) + np.sin(angle) * k + (1 - np.cos(angle)) * k @ k


def _baked(m, v, f):
    """What the baked path draws (level._place): vertices in the glb frame and faces wound for it."""
    w, ff = lv._place(m[None].astype(np.float32), np.asarray(v, np.float32), np.asarray(f))
    return w.astype(np.float64), ff


def _normals(v, f):
    return np.cross(v[f[:, 1]] - v[f[:, 0]], v[f[:, 2]] - v[f[:, 0]])


@pytest.mark.parametrize("mirror", [False, True])
def test_an_instance_lands_where_the_baked_triangles_did(mirror):
    rng = np.random.default_rng(3)
    for _ in range(20):
        r = _rot(rng.normal(size=3), rng.uniform(0, 6))
        s = np.diag(rng.uniform(0.5, 3, 3) * ([-1, 1, 1] if mirror else 1))
        m = np.c_[r @ s, rng.uniform(-500, 500, 3)]
        want_v, want_f = _baked(m, _CUBE_V, _CUBE_F)
        a, t, mirrored, ok = placements(m[None])
        assert ok[0] and mirrored[0] == mirror
        kinds, bad = make_kinds("hut", "props", "buildings", m[None], [(_CUBE_V, _CUBE_F, np.zeros((8, 3)))],
                                ["lod0"], None)
        assert bad == 0 and len(kinds) == 1 and kinds[0].name == ("hut mirrored" if mirror else "hut")
        k = kinds[0]
        sv, sf = k.shapes[0][0].astype(np.float64), k.shapes[0][1]
        # The exact rows when given, else T * R * S.
        if k.rows is not None:
            got = sv @ k.rows[0, :, :3].T.astype(np.float64) + k.rows[0, :, 3]
        else:
            x, y, z, w = k.rotation[0].astype(np.float64)
            rm = np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                           [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                           [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])
            got = (sv * k.scale[0]) @ rm.T + k.translation[0]
        assert got == pytest.approx(want_v, abs=1e-3)
        # Faces point the way the baked ones did (outward), mirrored placements too.
        n_got, n_want = _normals(got, sf.astype(np.int64)), _normals(want_v, want_f)
        assert (np.einsum("ij,ij->i", n_got, n_want) > 0).all()
        assert np.linalg.det(k.rows[0, :, :3] if k.rows is not None else np.diag(k.scale[0])) > 0


def test_a_sheared_placement_keeps_its_exact_rows():
    r = _rot([0, 1, 0], 0.7)
    sheared = np.array([[2.0, 0, 0], [0, 1, 0], [0, 0, 1]]) @ r  # stretched along the world's x after turning
    m = np.stack([np.c_[r * 1.5, [1, 2, 3]], np.c_[sheared, [4, 5, 6]]])
    _q, _s, exact = nearest_trs(placements(m)[0])
    assert exact.tolist() == [True, False]
    (k,), _bad = make_kinds("tile", "props", "buildings", m, [(_CUBE_V, _CUBE_F, np.zeros((8, 3)))], ["lod0"], None)
    assert k.rows is not None and k.rows.shape == (2, 3, 4)
    assert k.rows[1, :, 3] == pytest.approx([4, 5, -6])  # z mirrored
    # A uniform turn and size alone needs no rows.
    (k1,), _ = make_kinds("tile", "props", "buildings", m[:1], [(_CUBE_V, _CUBE_F, np.zeros((8, 3)))], ["lod0"], None)
    assert k1.rows is None and k1.scale[0] == pytest.approx([1.5, 1.5, 1.5])


def test_flat_and_broken_placements_are_left_out():
    good = np.c_[np.eye(3), [0, 0, 0]]
    flat = np.c_[np.diag([1.0, 0.0, 1.0]), [1, 0, 0]]
    nan = np.c_[np.eye(3), [np.nan, 0, 0]]
    kinds, bad = make_kinds("x", "props", "buildings", np.stack([good, flat, nan]),
                            [(_CUBE_V, _CUBE_F, np.zeros((8, 3)))], ["lod0"], None)
    assert bad == 2 and sum(k.count for k in kinds) == 1


def test_quaternions_round_trip():
    rng = np.random.default_rng(7)
    rs = np.stack([_rot(rng.normal(size=3), rng.uniform(0, 6)) for _ in range(200)])
    rs[0] = np.diag([1, -1, -1])  # a half turn: the trace is -1
    q = quaternions(rs)
    x, y, z, w = q.T
    back = np.stack([np.stack([1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)], 1),
                     np.stack([2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)], 1),
                     np.stack([2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)], 1)], 1)
    assert back == pytest.approx(rs, abs=1e-9)


def test_chain_keeps_the_game_finest_and_its_ranges():
    inf = float("inf")
    opts = [(0, 9000, 60.0), (1, 2000, 200.0), (2, 300, 900.0), (lv._GLYPH, 18, inf)]
    kept, d = chain(opts, None)
    assert [o[0] for o in kept] == [0, 1, 2, lv._GLYPH] and d == [60.0, 200.0, 900.0]
    kept, d = chain(opts, 2500)  # a cap: the finest within it on
    assert [o[0] for o in kept] == [1, 2, lv._GLYPH] and d == [200.0, 900.0]
    # A range not rising (or not set) is put past the one before, so no shape loses its place.
    kept, d = chain([(0, 900, 100.0), (1, 300, 0.0), (2, 30, inf)], None)
    assert d == [100.0, 200.0]
    assert chain([], None) == ([], [])


def test_shape_frame_mirrors_z_and_turns_faces_back():
    v, f = shape_frame(_CUBE_V, _CUBE_F, False)
    assert v[:, 2] == pytest.approx(-_CUBE_V[:, 2]) and (f == _CUBE_F[:, [0, 2, 1]]).all()
    v, f = shape_frame(_CUBE_V, _CUBE_F, True)
    assert v[:, 0] == pytest.approx(-_CUBE_V[:, 0]) and (f == _CUBE_F).all()


def _ri_desc() -> bytes:
    mats = [("mat", [("cls", "rendinst_simple"), ("t0", 0), ("t2", 1)], [])]
    hut = ("hut", [("lods", 2)], [("tex", [("tex", "hut_d*"), ("tex", "hut_n*")], []), ("mat", [], mats)])
    pine = ("pine_tree", [("lods", 1)], [("tex", [("tex", "hut_d*"), ("tex", "hut_n*")], []), ("mat", [], mats)])
    return levelsynth.blk(("", [], [hut, pine]))


def _level(tmp_path, objects, uv=False, image=None):
    units = np.full((32, 32), 1000, np.uint16)
    level = levelsynth.level(levelsynth.heightmap_block(units, 2.0, -10.0, 655.35, 0.0, 0.0),
                             levelsynth.rigen_block(64.0, objects))
    root = tmp_path / "War Thunder"
    (root / "levels").mkdir(parents=True)
    (root / "levels" / "lvl.bin").write_bytes(level)
    tree = ("", [("water_level", -50.0), ("tankMapCoord0", [0.0, 0.0]), ("tankMapCoord1", [62.0, 62.0])], [])
    (root / "aces.vromfs.bin").write_bytes(levelsynth.vromfs({"levels/lvl.blk": levelsynth.blk(tree)}))
    res = root / "content" / "base" / "res"
    res.mkdir(parents=True)
    box = ((-1.0, 0.0, -1.0), (1.0, 3.0, 1.0))
    # LOD0: walls and roof out to 80 m; LOD1: the walls alone out to 400 m.
    hut = levelsynth.rendinst_resource([(80.0, [(_CUBE_V, _CUBE_F, 0), (_ROOF_V, np.array([[0, 1, 2]]), 0)]),
                                        (400.0, [(_CUBE_V, _CUBE_F, 0)])], uv=uv, box=box)
    pine = levelsynth.rendinst_resource([(120.0, [(_CUBE_V, _CUBE_F, 0)])], uv=uv, box=box)
    (res / "a.grp").write_bytes(levelsynth.grp_pack({"hut": (RENDINST_CLASS, hut), "pine_tree": (RENDINST_CLASS, pine)}))
    (res / "riDesc.bin").write_bytes(_ri_desc())
    if image is not None:
        (res / "huts.dxp.bin").write_bytes(levelsynth.texture_pack("hut_d", image))
    return root


def _doc(path):
    raw = path.read_bytes()
    (n,) = struct.unpack_from("<I", raw, 12)
    return json.loads(raw[20: 20 + n]), raw[20 + n + 8:]


def _accessor(doc, body, i):
    acc = doc["accessors"][i]
    view = doc["bufferViews"][acc["bufferView"]]
    width = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4}[acc["type"]]
    dtype = {5126: "<f4", 5125: "<u4", 5123: "<u2", 5121: "u1", 5120: "i1"}[acc["componentType"]]
    item = np.dtype(dtype).itemsize
    stride = view.get("byteStride", width * item)
    raw = np.frombuffer(body, np.uint8, count=view["byteLength"], offset=view.get("byteOffset", 0))
    rows = np.stack([raw[i * stride: i * stride + width * item] for i in range(acc["count"])])
    return rows.view(dtype).reshape(acc["count"], width)


def test_build_writes_each_type_once_in_its_whole_lod_chain(tmp_path):
    turn = np.c_[_rot([0, 1, 0], 0.5) * 2.0, [30.0, 0.0, 30.0]]
    mirrored = np.c_[np.diag([-1.0, 1.0, 1.0]), [40.0, 0.0, 20.0]]
    root = _level(tmp_path, [("hut", 0, [np.c_[np.eye(3), [20.0, 0.0, 20.0]], turn, mirrored]),
                             ("pine_tree", 1, [(10.0, 0.0, 50.0, 1.5)])])
    rec = lv.build(lv.Game(root), root / "levels" / "lvl.bin", tmp_path / "out", log=lambda s: None,
                   objects_mode="instanced")
    assert rec["detail"] == "high" and rec["objectsMode"] == "instanced"
    obj = rec["parts"]["objects"]
    assert obj["mode"] == "instanced" and obj["instances"] == {"buildings": 3, "trees": 1}
    assert obj["kinds"] == 3 and obj["mirroredInstances"] == 1 and obj["unusablePlacements"] == 0
    assert obj["trianglesFinest"] == 3 * 13 + 12 and obj["trianglesCoarsest"] == 3 * 12 + 18
    assert obj["levelsKept"] == {"glyph": 1, "lod0": 3, "lod1": 2}
    # Nothing melted into structure parts.
    assert not any(k.startswith("structure:") for k in rec["triangles"])
    doc, body = _doc(tmp_path / "out" / "lvl.glb")
    assert "EXT_mesh_gpu_instancing" in doc["extensionsUsed"]
    nodes = {n["name"]: n for n in doc["nodes"] if "extensions" in n}
    assert set(nodes) == {"props:lvl hut", "props:lvl hut mirrored", "plants:lvl pine_tree"}
    hut = nodes["props:lvl hut"]
    assert hut["extras"]["kind"] == "hut" and hut["extras"]["levels"] == ["lod0", "lod1"]
    assert hut["extras"]["lodDistances"] == [80.0] and hut["extras"]["triangles"] == [13, 12]
    assert hut["extras"]["drawAs"] == "structure"  # a building asks for the structures' look
    assert len(hut["extras"]["lods"]) == 1 and hut["extras"]["count"] == 2
    attrs = hut["extensions"]["EXT_mesh_gpu_instancing"]["attributes"]
    t = _accessor(doc, body, attrs["TRANSLATION"])
    assert t.ravel() == pytest.approx(np.ravel([[20, 0, -20], [30, 0, -30]]), abs=0.01)
    assert _accessor(doc, body, attrs["SCALE"]).ravel() == pytest.approx(np.ravel([[1, 1, 1], [2, 2, 2]]), abs=0.01)
    assert "_ROW0" not in attrs  # turns and uniform sizes: TRS says them exactly
    # The finest shape is the game's LOD0 (walls and roof), z mirrored; its coarser shape the walls.
    near = doc["meshes"][hut["mesh"]]["primitives"][0]["attributes"]
    assert doc["accessors"][near["POSITION"]]["max"] == pytest.approx([1, 3, 1])
    assert {"POSITION", "NORMAL", "COLOR_0"} <= set(near)
    far = doc["meshes"][hut["extras"]["lods"][0]]
    assert doc["accessors"][far["primitives"][0]["attributes"]["POSITION"]]["max"][1] == pytest.approx(2)
    # A tree's last mesh level, then its crown glyph out past the game's range for it.
    pine = nodes["plants:lvl pine_tree"]
    assert pine["extras"]["levels"] == ["lod0", "glyph"] and pine["extras"]["lodDistances"] == [120.0]
    assert pine["extras"]["family"] == "trees" and "drawAs" not in pine["extras"]


def test_vertex_colours_follow_the_texture(tmp_path):
    img = np.zeros((64, 64, 3), np.uint8)
    img[:, :32] = (200, 30, 30)  # u < 0.5 red
    img[:, 32:] = (30, 30, 200)  # u >= 0.5 blue
    root = _level(tmp_path, [("hut", 0, [np.c_[np.eye(3), [20.0, 0.0, 20.0]]])], uv=True, image=img)
    lv.build(lv.Game(root), root / "levels" / "lvl.bin", tmp_path / "out", log=lambda s: None, objects_mode="instanced")
    doc, body = _doc(tmp_path / "out" / "lvl.glb")
    hut = next(n for n in doc["nodes"] if n["name"] == "props:lvl hut")
    attrs = doc["meshes"][hut["mesh"]]["primitives"][0]["attributes"]
    pos = _accessor(doc, body, attrs["POSITION"])
    col = _accessor(doc, body, attrs["COLOR_0"]).astype(int)
    # x = -1 lies at u = 0 (red), x = +1 at u = 1 (the image's last texel: blue); not one colour for the material.
    left, right = col[pos[:, 0] < -0.5], col[pos[:, 0] > 0.5]
    assert (left[:, 0] > left[:, 2]).all() and (right[:, 2] > right[:, 0]).all()
    # Without images the material's one colour.
    lv.build(lv.Game(root), root / "levels" / "lvl.bin", tmp_path / "out2", textures=False, log=lambda s: None,
             objects_mode="instanced")
    doc, body = _doc(tmp_path / "out2" / "lvl.glb")
    hut = next(n for n in doc["nodes"] if n["name"] == "props:lvl hut")
    col = _accessor(doc, body, doc["meshes"][hut["mesh"]]["primitives"][0]["attributes"]["COLOR_0"])
    assert len(np.unique(col, axis=0)) == 1


def test_lower_detail_starts_the_chain_further_down(tmp_path):
    root = _level(tmp_path, [("hut", 0, [np.c_[np.eye(3), [20.0, 0.0, 20.0]]])])
    saved = lv.DETAIL["low"]["finest"]
    try:
        lv.DETAIL["low"]["finest"] = 12  # the walls alone fit
        rec = lv.build(lv.Game(root), root / "levels" / "lvl.bin", tmp_path / "out", detail="low", log=lambda s: None,
                       objects_mode="instanced")
    finally:
        lv.DETAIL["low"]["finest"] = saved
    assert rec["parts"]["objects"]["levelsKept"] == {"lod1": 1}
    doc, _ = _doc(tmp_path / "out" / "lvl.glb")
    hut = next(n for n in doc["nodes"] if n["name"] == "props:lvl hut")
    assert hut["extras"]["lods"] == [] and "lodDistances" not in hut["extras"]


def test_mixed_by_default_trees_instanced_buildings_melted(tmp_path):
    root = _level(tmp_path, [("hut", 0, [np.c_[np.eye(3), [20.0, 0.0, 20.0]]]), ("pine_tree", 1, [(10.0, 0.0, 50.0, 1.5)])])
    rec = lv.build(lv.Game(root), root / "levels" / "lvl.bin", tmp_path / "out", log=lambda s: None)
    assert rec["objectsMode"] == "mixed"
    assert rec["parts"]["plants"]["mode"] == "instanced" and rec["parts"]["plants"]["instances"] == {"buildings": 0, "trees": 1}
    obj = rec["parts"]["objects"]
    assert obj["mode"] == "baked" and obj["instances"] == {"buildings": 1, "trees": 0} and obj["drawnAs"] == {"lod0": 1}
    assert rec["triangles"]["structure:lvl buildings"] == 13 and "structure:lvl trees" not in rec["triangles"]
    doc, _ = _doc(tmp_path / "out" / "lvl.glb")
    inst = [n["name"] for n in doc["nodes"] if "extensions" in n]
    assert inst == ["plants:lvl pine_tree"]


def test_kinds_are_drawn_in_their_own_pictures(tmp_path):
    img = np.zeros((64, 64, 3), np.uint8)
    img[:, :32] = (200, 30, 30)
    img[:, 32:] = (30, 30, 200)
    root = _level(tmp_path, [("hut", 0, [np.c_[np.eye(3), [20.0, 0.0, 20.0]]]), ("pine_tree", 1, [(10.0, 0.0, 50.0, 1.5)])],
                  uv=True, image=img)
    lv.build(lv.Game(root), root / "levels" / "lvl.bin", tmp_path / "out", log=lambda s: None, objects_mode="instanced")
    doc, body = _doc(tmp_path / "out" / "lvl.glb")
    nodes = {n["name"]: n for n in doc["nodes"] if "extensions" in n}
    for name in ("props:lvl hut", "plants:lvl pine_tree"):
        node = nodes[name]
        # Every mesh level of the chain textured; the tree's crown glyph after it stays in colours.
        mesh_levels = [lab for lab in node["extras"]["levels"] if lab.startswith("lod")]
        meshes = [node["mesh"], *node["extras"]["lods"]][: len(mesh_levels)]
        for m in meshes:
            prim = doc["meshes"][m]["primitives"][0]
            assert {"POSITION", "NORMAL", "COLOR_0", "TEXCOORD_0"} <= set(prim["attributes"])
            mat = doc["materials"][prim["material"]]
            tex = doc["textures"][mat["pbrMetallicRoughness"]["baseColorTexture"]["index"]]
            assert doc["images"][tex["source"]]["mimeType"] == "image/jpeg"
            uv = _accessor(doc, body, prim["attributes"]["TEXCOORD_0"])
            assert len(uv) == doc["accessors"][prim["attributes"]["POSITION"]]["count"] and np.isfinite(uv).all()
    glyph = doc["meshes"][nodes["plants:lvl pine_tree"]["extras"]["lods"][-1]]["primitives"][0]
    assert "TEXCOORD_0" not in glyph["attributes"]
    # One picture, written once for both kinds.
    assert len(doc["images"]) == 1


def test_a_kind_shape_writes_one_primitive_per_picture(tmp_path):
    from heat3d_ext_warthunder.glb import write_glb

    leaves = np.zeros((8, 8, 4), np.uint8)
    leaves[..., 1] = 160
    leaves[:4, :, 3] = 255  # top half kept, bottom half cut away
    bark = np.full((8, 8, 3), 90, np.uint8)
    v = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0], [1, 1, 0], [0, 2, 0], [1, 2, 0], [0, 3, 0]], np.float32)
    f = np.array([[0, 1, 2], [1, 3, 2], [2, 3, 4], [3, 5, 4], [4, 5, 6]], np.uint32)
    uv = np.array([[0, 0], [1, 0], [0, 1], [1, 1], [0, 2], [1, 2], [0, 0]], np.float32)
    tex = {"uv": uv, "prims": [(0, 2, leaves, 0.5, False), (2, 2, bark, None, True), (4, 1, None, None, False)]}
    kinds, _ = make_kinds("bush", "plants", "trees", np.c_[np.eye(3), [5.0, 0.0, 5.0]][None],
                          [(v, f, np.full((7, 3), 0.5, np.float32), tex)], ["lod0"], None)
    write_glb(tmp_path / "k.glb", np.zeros((3, 3), np.float32), np.array([[0, 1, 2]]), kinds=kinds)
    doc, body = _doc(tmp_path / "k.glb")
    node = next(n for n in doc["nodes"] if n["name"] == "plants:bush")
    prims = doc["meshes"][node["mesh"]]["primitives"]
    assert len(prims) == 3
    cut, wall, plain = (doc["materials"][p["material"]] for p in prims)
    assert cut["alphaMode"] == "MASK" and cut["alphaCutoff"] == 0.5 and cut["doubleSided"]
    assert "alphaMode" not in wall and "baseColorTexture" not in plain["pbrMetallicRoughness"]
    assert "TEXCOORD_0" not in prims[2]["attributes"]
    # Each run its own vertices: the leaves' card 4, the bark's 4 (two shared with the leaves), the last face 3.
    assert [doc["accessors"][p["attributes"]["POSITION"]]["count"] for p in prims] == [4, 4, 3]
    assert [doc["accessors"][p["indices"]]["count"] for p in prims] == [6, 6, 3]
    # The leaves keep their alpha (PNG), the bark is a JPEG that repeats.
    srcs = [doc["textures"][m["pbrMetallicRoughness"]["baseColorTexture"]["index"]] for m in (cut, wall)]
    assert [doc["images"][s["source"]]["mimeType"] for s in srcs] == ["image/png", "image/jpeg"]
    assert doc["samplers"][srcs[1]["sampler"]]["wrapS"] == 10497 and srcs[0]["sampler"] == 0
    wall_uv = _accessor(doc, body, prims[1]["attributes"]["TEXCOORD_0"])
    assert wall_uv[:, 1].max() == pytest.approx(2.0)
