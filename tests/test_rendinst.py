"""Render instances (LOD meshes, materials, colours) and how the level chooses their LODs, on built data."""

from __future__ import annotations

import json
import struct

import numpy as np
import pytest

import levelsynth
from heat3d_ext_warthunder import collision, level as lv
from heat3d_ext_warthunder.glb import Part, write_glb
from heat3d_ext_warthunder.rendinst import (
    RENDINST_CLASS, Descriptions, Material, RenderIndex, decode_index_sequence, read_resource, texture_plan,
)

_CUBE_V = np.array([[-1, 0, -1], [1, 0, -1], [1, 0, 1], [-1, 0, 1], [-1, 2, -1], [1, 2, -1], [1, 2, 1], [-1, 2, 1]], float)
_CUBE_F = np.array([[0, 2, 1], [0, 3, 2], [4, 5, 6], [4, 6, 7], [0, 1, 5], [0, 5, 4],
                    [1, 2, 6], [1, 6, 5], [2, 3, 7], [2, 7, 6], [3, 0, 4], [3, 4, 7]])
_ROOF_V = np.array([[-1, 2, -1], [1, 2, -1], [0, 3, 0]], float)


def _hut(packed=True) -> bytes:
    """Two LODs: the walls and a roof (two materials) out to 80 m, then the walls alone."""
    return levelsynth.rendinst_resource(
        [(80.0, [(_CUBE_V, _CUBE_F, 0), (_ROOF_V, np.array([[0, 1, 2]]), 1)]), (400.0, [(_CUBE_V, _CUBE_F, 0)])],
        packed=packed, box=((-1.0, 0.0, -1.0), (1.0, 3.0, 1.0)))


def _ri_desc() -> bytes:
    mats = [("mat", [("cls", "rendinst_simple"), ("t0", 0), ("t2", 1)], []),
            ("mat", [("cls", "rendinst_decal"), ("t0", 0)], [])]
    hut = ("hut", [("lods", 2)], [("tex", [("tex", "hut_d*"), ("tex", "hut_n*")], []), ("mat", [], mats)])
    return levelsynth.blk(("", [], [hut]))


def test_index_sequence_both_baselines():
    idx = [0, 1, 2, 2, 1, 3, 70000, 5, 4]
    assert decode_index_sequence(levelsynth.pack_index_sequence(idx), len(idx)).tolist() == idx
    # Two baselines: 5 against baseline 0 (from 0), then 7 against baseline 1 (from 0), then 6 against baseline 0.
    vals = [(5 << 2) | 0, (7 << 2) | 1, (1 << 2) | 0]
    buf = bytes([0xD1] + vals + [0, 0, 0, 0])
    assert decode_index_sequence(buf, 3).tolist() == [5, 7, 6]
    with pytest.raises(ValueError):
        decode_index_sequence(b"\x00" * 10, 3)


@pytest.mark.parametrize("packed", [True, False])
def test_resource_lods_and_elements(packed):
    res = read_resource(_hut(packed), "hut")
    assert [round(l.range) for l in res.lods] == [80, 400]
    assert res.box == ((-1.0, 0.0, -1.0), (1.0, 3.0, 1.0))
    v, f, m = res.lod_mesh(0)
    assert len(f) == 13 and sorted(set(m.tolist())) == [0, 1]
    assert v.max(0).tolist() == [1.0, 3.0, 1.0]  # the roof's apex
    # Every triangle keeps its corners (no index past its vertices, same geometry as built).
    assert np.allclose(np.sort(v[f[:12]].reshape(-1, 3), axis=0), np.sort(_CUBE_V[_CUBE_F].reshape(-1, 3), axis=0))
    v1, f1, _ = res.lod_mesh(1)
    assert len(f1) == 12 and res.faces(1) == 12
    v2, f2, m2 = res.lod_mesh(0, skip=lambda mat, trans: mat == 1)
    assert len(f2) == 12 and set(m2.tolist()) == {0}


def test_vertex_not_finite_drops_its_triangles():
    v = _CUBE_V.copy()
    v[6, 2] = np.nan  # one corner of the game's mesh is NaN
    res = read_resource(levelsynth.rendinst_resource([(80.0, [(v, _CUBE_F, 0)])], box=((-1.0, 0.0, -1.0), (1.0, 2.0, 1.0))), "t")
    vv, f, m = res.lod_mesh(0)
    assert np.isfinite(vv).all()
    assert len(f) == len(m) == 12 - int((_CUBE_F == 6).any(1).sum())


def test_leaves_in_another_layout_of_the_same_buffer():
    # The 2.61 builds' trees: one stride-24 buffer declared float3 + colour + float1 (the trunk) whose leaves'
    # element stores half4 positions. Read as declared, the leaves landed millions of kilometres out.
    leaves_v = np.array([[-2.5, 1.5, -2.0], [2.5, 1.5, -2.0], [0.0, 3.5, 2.25], [0.5, 2.75, 0.0]])
    leaves_f = np.array([[0, 1, 2], [0, 2, 3], [1, 3, 2]])
    box = ((-2.5, 0.0, -2.0), (2.5, 3.5, 2.25))
    blob = levelsynth.rendinst_resource([(80.0, [(_CUBE_V, _CUBE_F, 0), (leaves_v, leaves_f, 1)])], box=box, mixed=True)
    res = read_resource(blob, "tree")
    v, f, m = res.lod_mesh(0)
    assert len(f) == 15 and (m == 1).sum() == 3
    assert np.allclose(v[f[m == 0]].reshape(-1, 3).min(0), _CUBE_V.min(0))
    assert np.allclose(np.sort(v[f[m == 1]].reshape(-1, 3), 0), np.sort(leaves_v[leaves_f].reshape(-1, 3), 0))
    assert np.abs(v).max() <= 3.5


def test_vertex_far_outside_its_box_and_degenerate_triangles_dropped():
    v = _CUBE_V.copy()
    v[6] = (98_000_000.0, 1.0, 0.5)  # misread: thousands of kilometres from a 2 m object
    f = np.vstack([_CUBE_F, [[0, 1, 1]]])  # and a triangle with a corner twice
    res = read_resource(levelsynth.rendinst_resource([(80.0, [(v, f, 0)])], box=((-1.0, 0.0, -1.0), (1.0, 2.0, 1.0))), "t")
    vv, ff, m = res.lod_mesh(0)
    assert len(ff) == len(m) == 12 - int((_CUBE_F == 6).any(1).sum())
    assert np.abs(vv).max() <= 2.0


def test_level_geometry_drops_misread_vertices():
    geo = lv.Geometry()
    verts = np.array([[0, 0, 0], [10, 0, 0], [0, 0, 10], [98_000_000.0, 0, 0], [np.nan, 0, 0], [10, 0, 10]], np.float32)
    faces = np.array([[0, 1, 2], [0, 3, 2], [4, 1, 2], [1, 5, 2], [1, 1, 2]], np.uint32)
    geo.add("structure:t trees", verts, faces)
    assert len(geo.parts[0].faces) == 2 and geo.dropped == {"structure:t trees": 3}
    assert np.isfinite(geo.verts[0]).all() and np.abs(geo.verts[0]).max() == 10.0
    geo.add("structure:t nothing left", verts, np.array([[0, 3, 4]], np.uint32))
    assert len(geo.parts) == 1 and geo.dropped["structure:t nothing left"] == 1


def test_render_index_materials_and_look(tmp_path):
    res_dir = tmp_path / "res"
    res_dir.mkdir()
    (res_dir / "a.grp").write_bytes(levelsynth.grp_pack({"hut": (RENDINST_CLASS, _hut())}))
    (res_dir / "riDesc.bin").write_bytes(_ri_desc())
    index = collision.ResourceIndex(res_dir)
    ri = RenderIndex(index, textures=None, res_dirs=[res_dir])
    mats = ri.desc.materials("hut")
    assert [m.cls for m in mats] == ["rendinst_simple", "rendinst_decal"]
    assert mats[0].textures == ["hut_d", "", "hut_n"] and mats[0].diffuse() == "hut_d"
    # The decal element (the roof here) is left out of the look and of the LOD costs.
    assert ri.mesh_lods("hut") == [12, 12]
    assert ri.mesh_lods("hut", ranges=True) == [(12, 80.0), (12, 400.0)]
    look = ri.look("hut", 0)
    assert len(look.faces) == 12 and look.colours.shape == (len(look.verts), 3)
    assert ri.look("no such thing", 0) is None and ri.mesh_lods("no such thing") == []


def test_descriptions_read_a_form_one_blk(tmp_path):
    (tmp_path / "riDesc.bin").write_bytes(_ri_desc())
    d = Descriptions([tmp_path])
    assert "hut" in d.blocks and len(d.materials("hut")) == 2


def _type(name, n, options, tree=False, volume=1.0):
    return lv._Type(name, tree, np.zeros((n, 3, 4), np.float32), options, 0, volume)


def test_choose_takes_the_game_lods_for_one_distance():
    inf = float("inf")
    house = _type("house", 10, [(0, 1000, 100.0), (1, 200, 600.0), (2, 50, 2000.0)], volume=500.0)
    crate = _type("crate", 1000, [(0, 300, 20.0), (1, 30, 80.0)], volume=1.0)
    tree = _type("tree", 1000, [(0, 600, 60.0), (lv._GLYPH, 18, inf)], tree=True)
    # Everything fits: the finest LODs.
    dropped, d = lv._choose([house, crate, tree], 10**9)
    assert dropped == [] and (house.pick, crate.pick, tree.pick) == (0, 0, 0) and d == 0.0
    # A budget that forces a distance past the crate's and the tree's mesh LODs, not the house's last one.
    dropped, d = lv._choose([house, crate, tree], 10 * 1000 + 1000 * 30 + 1000 * 18)
    assert dropped == [] and crate.pick == 1 and tree.pick == 1 and house.pick == 0
    # Past every range a building keeps its coarsest LOD; below that, the smallest types are left out.
    dropped, d = lv._choose([house, crate, tree], 10 * 50 + 1000 * 18)
    assert house.pick == 2 and dropped == ["crate"]


def test_choose_never_spends_past_the_budget():
    rng = np.random.default_rng(1)
    types = []
    for i in range(40):
        lods = sorted(rng.integers(10, 5000, 3).tolist(), reverse=True)
        ranges = sorted(rng.uniform(10, 1500, 3).tolist())
        types.append(_type(f"t{i}", int(rng.integers(1, 300)), [(k, n, r) for k, (n, r) in enumerate(zip(lods, ranges))]))
    for budget in (10**4, 10**5, 10**6):
        dropped, _d = lv._choose(types, budget)
        assert sum(t.cost for t in types if t.name not in dropped) <= budget


def test_tree_glyph_parts():
    v, f, crown = lv._tree_glyph(((-2, 0, -2), (2, 10, 2)))
    assert len(f) == 18 and f.max() < len(v) and crown.sum() == len(v) - 6
    assert v[:, 1].max() == pytest.approx(10) and v[:, 1].min() == pytest.approx(0)


def test_build_draws_render_meshes_with_their_colours(tmp_path):
    units = np.full((32, 32), 1000, np.uint16)
    m = np.c_[np.eye(3), [20.0, 0.0, 20.0]]
    level = levelsynth.level(levelsynth.heightmap_block(units, 2.0, -10.0, 655.35, 0.0, 0.0),
                             levelsynth.rigen_block(64.0, [("hut", 0, [m])]))
    root = tmp_path / "War Thunder"
    (root / "levels").mkdir(parents=True)
    (root / "levels" / "lvl.bin").write_bytes(level)
    tree = ("", [("water_level", -50.0), ("tankMapCoord0", [0.0, 0.0]), ("tankMapCoord1", [62.0, 62.0])], [])
    (root / "aces.vromfs.bin").write_bytes(levelsynth.vromfs({"levels/lvl.blk": levelsynth.blk(tree)}))
    res = root / "content" / "base" / "res"
    res.mkdir(parents=True)
    (res / "a.grp").write_bytes(levelsynth.grp_pack({"hut": (RENDINST_CLASS, _hut())}))
    (res / "riDesc.bin").write_bytes(_ri_desc())
    rec = lv.build(lv.Game(root), root / "levels" / "lvl.bin", tmp_path / "out", detail="high", log=lambda s: None, objects_mode="baked")
    obj = rec["parts"]["objects"]
    assert obj["instances"] == {"buildings": 1, "trees": 0} and obj["drawnAs"] == {"lod0": 1}
    assert obj["triangles"] == 12 and rec["triangles"]["structure:lvl buildings"] == 12
    assert rec["detail"] == "high" and rec["trianglesTotal"] == sum(rec["triangles"].values())
    raw = (tmp_path / "out" / "lvl.glb").read_bytes()
    (n,) = struct.unpack_from("<I", raw, 12)
    doc = json.loads(raw[20 : 20 + n])
    mesh = next(mm for mm in doc["meshes"] if mm["name"] == "structure:lvl buildings")
    prim = mesh["primitives"][0]
    assert "COLOR_0" in prim["attributes"]
    acc = doc["accessors"][prim["attributes"]["POSITION"]]
    # The hut at game (20, 0, 20), its walls 2 m high (no roof: that element is a decal); glb z mirrored.
    assert acc["min"] == pytest.approx([19, 0, -21], abs=0.05) and acc["max"] == pytest.approx([21, 2, -19], abs=0.05)


def test_texture_plans():
    simple = Material("rendinst_simple", ["wall_d", "", "wall_n"])
    assert texture_plan(simple).texture == "wall_d" and texture_plan(simple).alpha is None
    layered = Material("rendinst_layered", ["town_overlay", "gypsum_m", "town_n", "brick_d", "brick_n"],
                       params={"detail1_tile_u": "0.6", "detail1_tile_v": "0.5"})
    p = texture_plan(layered)
    assert (p.texture, p.uv, p.scale, p.alpha) == ("brick_d", 2, (0.6, 0.5), None)
    leaves = Material("rendinst_tree_colored", ["birch_d", "birch_a", "birch_n"], alpha_test=True,
                      params={"atest": "64"})
    p = texture_plan(leaves)
    assert p.alpha == "birch_a" and p.cutoff == pytest.approx(64 / 255)
    fence = Material("rendinst_simple", ["fence_d", "", "fence_n"], alpha_test=True)
    assert texture_plan(fence).alpha == "" and texture_plan(fence).cutoff == pytest.approx(127 / 255)
    assert texture_plan(Material("rendinst_pbr_glass", ["glass_d"])) is None
    assert texture_plan(Material("rendinst_deferred_decal", ["dirt_d"])) is None


def test_texture_coordinates_of_a_lod():
    res = read_resource(levelsynth.rendinst_resource([(80.0, [(_CUBE_V, _CUBE_F, 0)])], uv=True,
                                                     box=((-1.0, 0.0, -1.0), (1.0, 2.0, 1.0))))
    v, f, m, uv = res.lod_mesh(0, uv=lambda k: (0, (2.0, 1.0)))
    # x, z of -1..1 stored as 0..4096 (1/4096 units), then tiled twice along u.
    assert uv[:, 0] == pytest.approx((v[:, 0] + 1.0) / 2.0 * 2.0, abs=1e-3)
    assert uv[:, 1] == pytest.approx((v[:, 2] + 1.0) / 2.0, abs=1e-3)
    _v, _f, _m, none = res.lod_mesh(0, uv=lambda k: None)
    assert np.isnan(none).all()


def test_build_draws_objects_with_their_textures(tmp_path):
    units = np.full((32, 32), 1000, np.uint16)
    m = np.c_[np.eye(3), [20.0, 0.0, 20.0]]
    level = levelsynth.level(levelsynth.heightmap_block(units, 2.0, -10.0, 655.35, 0.0, 0.0),
                             levelsynth.rigen_block(64.0, [("hut", 0, [m, np.c_[np.eye(3), [30.0, 0.0, 30.0]]])]))
    root = tmp_path / "War Thunder"
    (root / "levels").mkdir(parents=True)
    (root / "levels" / "lvl.bin").write_bytes(level)
    tree = ("", [("water_level", -50.0), ("tankMapCoord0", [0.0, 0.0]), ("tankMapCoord1", [62.0, 62.0])], [])
    (root / "aces.vromfs.bin").write_bytes(levelsynth.vromfs({"levels/lvl.blk": levelsynth.blk(tree)}))
    res = root / "content" / "base" / "res"
    res.mkdir(parents=True)
    hut = levelsynth.rendinst_resource([(80.0, [(_CUBE_V, _CUBE_F, 0)])], uv=True, box=((-1.0, 0.0, -1.0), (1.0, 2.0, 1.0)))
    (res / "a.grp").write_bytes(levelsynth.grp_pack({"hut": (RENDINST_CLASS, hut)}))
    (res / "riDesc.bin").write_bytes(_ri_desc())
    rgb = np.zeros((8, 8, 3), np.uint8)
    rgb[..., 0] = 180
    (res / "huts.dxp.bin").write_bytes(levelsynth.texture_pack("hut_d", rgb))
    rec = lv.build(lv.Game(root), root / "levels" / "lvl.bin", tmp_path / "out", detail="high", log=lambda s: None, objects_mode="baked")
    obj = rec["parts"]["objects"]
    assert obj["textured"]["parts"] == 1 and obj["textured"]["triangles"] == 24 and obj["triangles"] == 24
    assert rec["triangles"]["structure:lvl buildings hut_d"] == 24 and "structure:lvl buildings" not in rec["triangles"]
    raw = (tmp_path / "out" / "lvl.glb").read_bytes()
    (n,) = struct.unpack_from("<I", raw, 12)
    doc = json.loads(raw[20 : 20 + n])
    mesh = next(mm for mm in doc["meshes"] if mm["name"] == "structure:lvl buildings hut_d")
    prim = mesh["primitives"][0]
    assert "TEXCOORD_0" in prim["attributes"] and "COLOR_0" not in prim["attributes"]
    mat = doc["materials"][prim["material"]]
    assert "baseColorTexture" in mat["pbrMetallicRoughness"]
    # Without images the same objects keep their colours.
    rec = lv.build(lv.Game(root), root / "levels" / "lvl.bin", tmp_path / "out2", detail="high", textures=False, objects_mode="baked",
                   log=lambda s: None)
    assert rec["triangles"]["structure:lvl buildings"] == 24


def test_a_tiling_part_gets_float_uvs_and_a_repeating_sampler(tmp_path):
    pos = np.array([[0, 0, 0], [1, 0, 0], [0, 0, 1], [5, 0, 0], [6, 0, 0], [5, 0, 1]], np.float32)
    uvs = np.array([[0, 0], [3, 0], [0, 3], [0, 0], [1, 0], [0, 1]], np.float32)
    img = np.full((4, 4, 3), 90, np.uint8)
    out = write_glb(tmp_path / "t.glb", pos, uvs=uvs, parts=[
        Part("structure:a", np.array([[0, 1, 2]]), texture=img, repeat=True),
        Part("structure:b", np.array([[3, 4, 5]]), texture=img)])
    raw = out.read_bytes()
    (n,) = struct.unpack_from("<I", raw, 12)
    doc = json.loads(raw[20 : 20 + n])
    assert len(doc["images"]) == 1 and len(doc["samplers"]) == 2 and doc["samplers"][1]["wrapS"] == 10497
    tex = {m["name"]: doc["textures"][m["pbrMetallicRoughness"]["baseColorTexture"]["index"]] for m in doc["materials"]}
    assert tex["structure:a"]["sampler"] == 1 and tex["structure:b"]["sampler"] == 0
    a = doc["meshes"][0]["primitives"][0]["attributes"]["TEXCOORD_0"]
    assert doc["accessors"][a]["componentType"] == 5126
