"""
A level's placed objects as instanced kinds: each object type once, in every level of detail the game has for it,
and every placement of it as one instance (glTF `EXT_mesh_gpu_instancing`), so the 3DHeat viewer draws each
placement in the shape its distance asks for - the game's LOD0 close up ("Level detail: Full" draws it everywhere),
the game's coarser levels farther out, by the ranges the game itself switches at.

A kind is written as a node `props:<level> <type>` (buildings and other objects) or `plants:<level> <type>` (trees,
bushes): its mesh the finest shape, `extras.lods` the coarser ones, `extras.lodDistances` the distance up to which
each shape but the last is drawn (the game's LOD ranges, metres).

Frames: shapes are in the glb frame's mirror of the object's own frame (z negated, faces turned back), so a
placement in the glb frame is A = F M F with F = diag(1, 1, -1) and M the game's 3x3 (column vectors); its
translation F t. A placement the game mirrors (det M < 0) cannot be an instance of that shape with a positive
determinant: it goes to a kind of its own whose shapes are mirrored once more along x (G = diag(-1, 1, 1)),
placed by A G. Each placement's exact rows are written as `_ROW0`.. `_ROW2` where a rotation and a size along the
object's axes (glTF's translation, rotation, scale) do not say it exactly.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

F = np.array([1.0, 1.0, -1.0])
G = np.array([-1.0, 1.0, 1.0])


@dataclass
class Kind:
    """One object type's placements of one handedness, ready for `glb.write_glb(kinds=...)`."""

    name: str
    prefix: str  # "props" or "plants"
    family: str  # "buildings" or "trees"
    #: [(verts float32 (k, 3), faces uint32 (m, 3), colours float32 (k, 3) sRGB-encoded[, textures])], finest first;
    #: a textured shape's fourth item {"uv": (k, 2), "prims": [(first face, faces, image or None, cut-off, tiles)]}
    shapes: list
    labels: list  # what each shape is: "lod0", "lod1", ..., "glyph", "collision"
    lod_distances: list | None  # the distance up to which each shape but the last is drawn
    translation: np.ndarray  # (n, 3) float32, glb frame
    rotation: np.ndarray  # (n, 4) float32 quaternions x y z w
    scale: np.ndarray  # (n, 3) float32
    rows: np.ndarray | None  # (n, 3, 4) float32 exact affine rows, or None when TRS says every placement exactly
    height: float  # the tallest placement's top above its foot
    draw_as: str | None = None  # `extras.drawAs`: "structure" asks to be drawn with the level's structures

    @property
    def count(self) -> int:
        return len(self.translation)

    @property
    def triangles(self) -> list[int]:
        return [int(len(s[1])) for s in self.shapes]


def placements(m: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Game placements (n, 3, 4) in the glb frame: A (n, 3, 3) acting on the z-mirrored shape, translation (n, 3),
    which are mirrored (det < 0) and which are usable (finite, not flat)."""
    m = np.asarray(m, np.float64)
    a = m[:, :, :3] * F[None, :, None] * F[None, None, :]
    t = m[:, :, 3] * F
    with np.errstate(invalid="ignore", over="ignore"):
        det = np.linalg.det(a) if len(a) else np.zeros(0)
        scale = np.cbrt(np.abs(det))
        ok = np.isfinite(a).all((1, 2)) & np.isfinite(t).all(1) & np.isfinite(det)
        ok &= np.abs(det) > 1e-12 * np.maximum(np.abs(a).max((1, 2)) ** 3, 1e-30)
        ok &= scale > 1e-6
    return a, t, det < 0, ok


def shape_frame(v: np.ndarray, f: np.ndarray, mirrored: bool) -> tuple[np.ndarray, np.ndarray]:
    """An object's shape (game model frame) in the frame its kind is written in: z negated (and x too for a
    mirrored kind), faces turned back where one mirror turned them."""
    v = np.asarray(v, np.float64) * F
    f = np.asarray(f, np.int64)
    if mirrored:
        v = v * G
        return v.astype(np.float32), f.astype(np.uint32)
    return v.astype(np.float32), f[:, [0, 2, 1]].astype(np.uint32)


def quaternions(r: np.ndarray) -> np.ndarray:
    """Rotation matrices (n, 3, 3), column vectors, as unit quaternions x y z w (Shepperd's method)."""
    r = np.asarray(r, np.float64)
    n = len(r)
    q = np.zeros((n, 4))
    tr = r[:, 0, 0] + r[:, 1, 1] + r[:, 2, 2]
    d = np.stack([tr, r[:, 0, 0], r[:, 1, 1], r[:, 2, 2]], 1)
    case = d.argmax(1)
    for c in range(4):
        s = case == c
        if not s.any():
            continue
        x = r[s]
        if c == 0:
            k = np.sqrt(np.maximum(tr[s] + 1.0, 1e-12)) * 2
            q[s] = np.stack([(x[:, 2, 1] - x[:, 1, 2]) / k, (x[:, 0, 2] - x[:, 2, 0]) / k,
                             (x[:, 1, 0] - x[:, 0, 1]) / k, 0.25 * k], 1)
        elif c == 1:
            k = np.sqrt(np.maximum(1.0 + x[:, 0, 0] - x[:, 1, 1] - x[:, 2, 2], 1e-12)) * 2
            q[s] = np.stack([0.25 * k, (x[:, 0, 1] + x[:, 1, 0]) / k, (x[:, 0, 2] + x[:, 2, 0]) / k,
                             (x[:, 2, 1] - x[:, 1, 2]) / k], 1)
        elif c == 2:
            k = np.sqrt(np.maximum(1.0 + x[:, 1, 1] - x[:, 0, 0] - x[:, 2, 2], 1e-12)) * 2
            q[s] = np.stack([(x[:, 0, 1] + x[:, 1, 0]) / k, 0.25 * k, (x[:, 1, 2] + x[:, 2, 1]) / k,
                             (x[:, 0, 2] - x[:, 2, 0]) / k], 1)
        else:
            k = np.sqrt(np.maximum(1.0 + x[:, 2, 2] - x[:, 0, 0] - x[:, 1, 1], 1e-12)) * 2
            q[s] = np.stack([(x[:, 0, 2] + x[:, 2, 0]) / k, (x[:, 1, 2] + x[:, 2, 1]) / k, 0.25 * k,
                             (x[:, 1, 0] - x[:, 0, 1]) / k], 1)
    q /= np.maximum(np.linalg.norm(q, axis=1, keepdims=True), 1e-12)
    return q


def nearest_trs(a: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """For each A (n, 3, 3, det > 0): the nearest rotation (quaternion x y z w, its polar factor) and size along the
    object's axes, and whether rotation times size gives A exactly (to 1e-4 of its size)."""
    u, _s, vt = np.linalg.svd(a)
    r = u @ vt
    bad = np.linalg.det(r) < 0
    if bad.any():
        u[bad, :, -1] *= -1
        r = u @ vt
    s = np.einsum("nji,nji->ni", r, a)  # diag(R^T A)
    s = np.where(np.abs(s) > 1e-9, s, 1e-9)
    err = np.abs(r * s[:, None, :] - a).max((1, 2))
    exact = err <= 1e-4 * np.maximum(np.abs(a).max((1, 2)), 1e-9)
    return quaternions(r), s, exact


def make_kinds(name: str, prefix: str, family: str, m: np.ndarray, shapes: list, labels: list,
               lod_distances: list | None, draw_as: str | None = None) -> tuple[list[Kind], int]:
    """The kinds of one object type: its placements `m` (n, 3, 4, game) split by handedness, its shapes (game model
    frame: verts, faces wound as the game has them, sRGB colours) finest first. Returns the kinds and how many
    placements were left out (not finite, flat)."""
    a, t, mirrored, ok = placements(m)
    out: list[Kind] = []
    for flip in (False, True):
        sel = ok & (mirrored == flip)
        if not sel.any():
            continue
        aa = a[sel] * G[None, None, :] if flip else a[sel]
        q, s, exact = nearest_trs(aa)
        ks = []
        for v, f, c, *tex in shapes:
            sv, sf = shape_frame(v, f, flip)  # triangles keep their order, so a textured shape's runs still hold
            ks.append((sv, sf, np.asarray(c, np.float32), *tex))
        tt = t[sel]
        rows = None if exact.all() else np.concatenate([aa, tt[:, :, None]], 2).astype(np.float32)
        top = float(np.max(ks[0][0].astype(np.float64) @ aa[:, 1, :].T)) if len(ks[0][0]) else 0.0
        out.append(Kind(name + (" mirrored" if flip else ""), prefix, family, ks, list(labels),
                        list(lod_distances) if lod_distances else None, tt.astype(np.float32), q.astype(np.float32),
                        s.astype(np.float32), rows, max(top, 0.0), draw_as))
    return out, int((~ok).sum())


def chain(options: list, finest_cap: int | None) -> tuple[list, list]:
    """The levels a kind keeps from its options [(lod or stand-in, triangles, range)] finest first: from the finest
    within `finest_cap` triangles (None: the game's finest) on. Returns the options kept and the distances up to
    which each but the last is drawn (the game's ranges; one that is not finite or not past the one before it - a
    misread or an unset range - is put at twice the one before, so every shape keeps its place in the chain)."""
    if not options:
        return [], []
    first = 0
    if finest_cap is not None:
        first = next((k for k, o in enumerate(options) if o[1] <= finest_cap), len(options) - 1)
    kept = options[first:]
    dists: list[float] = []
    for o in kept[:-1]:
        d = float(o[2])
        prev = dists[-1] if dists else 0.0
        if not np.isfinite(d) or d <= prev:
            d = prev * 2 if prev > 0 else 50.0
        dists.append(round(d, 3))
    return kept, dists
