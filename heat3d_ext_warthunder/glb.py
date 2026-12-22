"""
Writing a mesh out as GLB.

Deliberately small. The reconstruction exporter next door has a fuller writer,
and this is not a second copy of it: that one is coupled to a reconstruction's
output and to a package that pulls in torch and Qt, and this package exists to be
the light half that only reads game files.

What is here writes positions, normals, per-vertex colour, UVs, textures and any
number of named parts. Each of those earns its place against something an earlier
version of this file got wrong:

- **Normals**, because without them a viewer shades flat and a whole racetrack
  arrives as one featureless grey shell. Taken from the archive where the game
  stores them, and computed from the triangles where it does not.
- **Parts**, because the node name is where the viewer takes a surface's class
  from — it reads the *node*, not the mesh, and only when
  it matches ``^(ground|structure|water)\\s*[:|]``.
- **Colour**, because parts alone are a list in a panel.
- **Textures**, because colour per vertex is colour per metre on open ground, and
  a kerb, a verge or a line of trees is finer than that. A part may carry an
  image; its primitive then carries UVs and no vertex colour, since glTF
  multiplies the two and a surface would come out darkened twice.

Coordinates are left exactly as the game had them: Y up, metres, world origin.
That is the whole point of reading the archive rather than reconstructing — the
numbers mean something, and rescaling them here would throw that away.
"""

from __future__ import annotations

import io
import json
import struct
from dataclasses import dataclass
from pathlib import Path

import numpy as np

_FLOAT = 5126
_UNSIGNED_INT = 5125
_UNSIGNED_SHORT = 5123
_UNSIGNED_BYTE = 5121
_BYTE = 5120
_ARRAY_BUFFER = 34962
_ELEMENT_ARRAY_BUFFER = 34963
_LINEAR = 9729
_LINEAR_MIPMAP_LINEAR = 9987
_CLAMP_TO_EDGE = 33071
_REPEAT = 10497

_MAGIC = 0x46546C67
_JSON = 0x4E4F534A
_BIN = 0x004E4942

#: JPEG rather than PNG for the images. A 2048-pixel ground texture of grass and
#: tree crowns is noise to a lossless coder - several megabytes a tile as PNG,
#: under one as JPEG at a quality where the difference cannot be seen.
JPEG_QUALITY = 90


@dataclass
class Part:
    """One named run of triangles, sharing the file's vertices."""

    name: str
    faces: np.ndarray
    #: Linear RGB applied to every vertex this part uses. Parts may overlap in
    #: their vertices; the last one written wins, which is why the caller should
    #: pass them in order of increasing importance.
    colour: tuple[float, float, float] | None = None
    #: An 8-bit sRGB image, (height, width, 3). The part's primitive is drawn
    #: with it through the file's UVs instead of through vertex colour.
    texture: np.ndarray | None = None
    #: With a texture of four channels: its alpha cuts the surface out below
    #: this value (glTF `alphaMode` MASK), and the surface is drawn from both
    #: sides, as leaves on a card are.
    alpha_cutoff: float | None = None
    #: Written as the node's glTF `extras`.
    extras: dict | None = None
    #: The texture tiles (its UVs run past 0..1): float UVs and a repeating sampler for this part alone.
    repeat: bool = False


def compute_normals(positions: np.ndarray, faces: np.ndarray) -> np.ndarray:
    """
    Smooth normals, area-weighted by construction.

    The cross product of two triangle edges is twice the triangle's area, so
    accumulating it unnormalised weights each face by its size — which is what
    keeps a dense strip of road from being shouted down by the huge triangles of
    the field it runs through.
    """
    normals = np.zeros(positions.shape, dtype=np.float64)
    corners = positions[faces]
    face = np.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0])
    for column in range(3):
        np.add.at(normals, faces[:, column], face)
    length = np.linalg.norm(normals, axis=1, keepdims=True)
    # A vertex no triangle uses, or one whose triangles cancel out exactly.
    # Pointing it up is arbitrary but finite, which is what matters.
    flat = length[:, 0] < 1e-12
    normals[flat] = (0.0, 1.0, 0.0)
    length[flat] = 1.0
    return (normals / length).astype(np.float32)


def _jpeg(image: np.ndarray) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.fromarray(np.ascontiguousarray(image[:, :, :3], dtype=np.uint8)).save(
        out, format="JPEG", quality=JPEG_QUALITY, subsampling=0
    )
    return out.getvalue()


def _png(image: np.ndarray) -> bytes:
    """RGBA as PNG: JPEG has no alpha, and a cut-out mask must stay sharp."""
    from PIL import Image

    out = io.BytesIO()
    Image.fromarray(np.ascontiguousarray(image, dtype=np.uint8), "RGBA").save(out, format="PNG")
    return out.getvalue()


def _normals_bytes(normals: np.ndarray) -> bytes:
    """Unit normals as signed bytes, four to a vertex: x, y, z and padding."""
    out = np.zeros((len(normals), 4), dtype=np.int8)
    out[:, :3] = np.clip(np.round(normals * 127.0), -127, 127)
    return out.tobytes()


def _colours_bytes(colours: np.ndarray) -> bytes:
    """Colours 0..1 as unsigned bytes, four to a vertex: r, g, b and padding."""
    out = np.zeros((len(colours), 4), dtype=np.uint8)
    out[:, :3] = np.clip(np.round(colours * 255.0), 0, 255)
    return out.tobytes()


def _uv_bytes(uvs: np.ndarray) -> bytes:
    """UVs 0..1 as unsigned shorts: a step of 1/65535, a fifteenth of a texel of 4096."""
    return np.round(np.clip(uvs, 0.0, 1.0) * 65535.0).astype("<u2").tobytes()


def write_glb(
    path: str | Path,
    positions: np.ndarray,
    faces: np.ndarray | None = None,
    *,
    name: str = "ground:terrain",
    parts: list[Part] | None = None,
    colours: np.ndarray | None = None,
    normals: np.ndarray | None = None,
    uvs: np.ndarray | None = None,
    quantize: bool = True,
    repeat: bool = False,
    kinds: list | None = None,
    level: str = "",
) -> Path:
    """
    Write a mesh, as one part or as several, and any instanced kinds (`levelkinds.Kind`): each a node with
    `EXT_mesh_gpu_instancing` over its finest shape, its coarser shapes' meshes in `extras.lods`, the distance up to
    which each but the last is drawn in `extras.lodDistances`.

    With `quantize`, the default, normals are written as signed bytes
    (`KHR_mesh_quantization`), UVs as normalised shorts and colours as
    normalised bytes (both core glTF), and each part's indices as shorts where
    it has few enough vertices. Positions stay floats. A vertex goes from 32
    bytes, or 44 with colour, to 20 or 24: a city course with fifteen million
    placed triangles was a gigabyte, at the edge of what a browser tab will
    load. The normals lose under half a degree, the UVs a fifteenth of a texel.

    With `repeat`, textures tile: UVs are written as floats, unclamped, and the
    sampler repeats. Frostbite's materials tile across a wall; clamped, every
    texture past its first copy would smear its edge pixels.

    Raises rather than writing something a viewer would open and show wrongly:
    an index past the end of the vertex list renders as noise, a textured part
    with no UVs renders as one smeared pixel, and a file with no triangles
    renders as nothing at all.
    """
    path = Path(path)
    positions = np.ascontiguousarray(positions, dtype=np.float32)
    if positions.ndim != 2 or positions.shape[1] != 3:
        raise ValueError(f"positions must be N by 3, not {positions.shape}")
    if not np.isfinite(positions).all():
        raise ValueError("the mesh has vertices that are not finite")

    if parts is None:
        if faces is None:
            raise ValueError("give either faces or parts")
        parts = [Part(name=name, faces=faces)]
    if not parts:
        raise ValueError("nothing to write: no parts")

    checked: list[Part] = []
    for part in parts:
        block = np.ascontiguousarray(part.faces, dtype=np.uint32)
        if block.ndim != 2 or block.shape[1] != 3:
            raise ValueError(f"{part.name}: faces must be M by 3, not {block.shape}")
        if len(block) and block.max() >= len(positions):
            raise ValueError(
                f"{part.name}: an index reaches vertex {block.max()} of {len(positions)}"
            )
        if part.texture is not None and uvs is None:
            raise ValueError(f"{part.name} has a texture and the file has no UVs")
        if len(block):
            checked.append(
                Part(
                    name=part.name, faces=block, colour=part.colour, texture=part.texture,
                    alpha_cutoff=part.alpha_cutoff, extras=part.extras, repeat=part.repeat,
                )
            )
    if not checked:
        raise ValueError("nothing to write: the mesh has no triangles")

    every = np.concatenate([p.faces for p in checked])
    if normals is None:
        normals = compute_normals(positions.astype(np.float64), every.astype(np.int64))
    normals = np.ascontiguousarray(normals, dtype=np.float32)
    if normals.shape != positions.shape or not np.isfinite(normals).all():
        raise ValueError("one finite normal per vertex is needed")

    untextured = [p for p in checked if p.texture is None]
    if colours is None and any(p.colour is not None for p in untextured):
        colours = np.full(positions.shape, 0.5, dtype=np.float32)
        for part in untextured:
            if part.colour is not None:
                colours[np.unique(part.faces)] = part.colour
    if colours is not None:
        colours = np.ascontiguousarray(colours, dtype=np.float32)
        if colours.shape != positions.shape:
            raise ValueError("one colour per vertex is needed")
    if uvs is not None:
        uvs = np.ascontiguousarray(uvs, dtype=np.float32)
        if uvs.shape != (len(positions), 2) or not np.isfinite(uvs).all():
            raise ValueError("one finite UV pair per vertex is needed")

    binary = bytearray()
    views: list[dict] = []

    def add_view(data: bytes, target: int | None, stride: int | None = None) -> int:
        binary.extend(b"\x00" * ((-len(binary)) % 4))
        view = {"buffer": 0, "byteOffset": len(binary), "byteLength": len(data)}
        if target is not None:
            view["target"] = target
        if stride is not None:
            # Three bytes a vertex padded to four: vertex attributes have to be
            # four-byte aligned, and the stride is how a reader knows.
            view["byteStride"] = stride
        binary.extend(data)
        views.append(view)
        return len(views) - 1

    accessors: list[dict] = []

    def add_accessor(view: int, count: int, kind: str, component: int, **extra) -> int:
        accessors.append(
            {"bufferView": view, "componentType": component, "count": count, "type": kind, **extra}
        )
        return len(accessors) - 1

    # Each part gets its own compact vertex arrays: only the vertices it uses,
    # renumbered. Sharing one array across every part is legal glTF and is what
    # this wrote first - and a reader that expands each primitive's accessors,
    # which the viewer does, then holds every vertex once per part: a five-part
    # circuit arrived as 1.44 million vertices from 287 thousand.
    images: list[dict] = []
    textures: list[dict] = []
    materials: list[dict] = []
    meshes: list[dict] = []
    nodes: list[dict] = []
    image_of: dict[tuple, int] = {}
    image_index: dict[int, int] = {}
    for index, part in enumerate(checked):
        used, local = np.unique(part.faces, return_inverse=True)
        local = local.reshape(-1, 3).astype(np.uint32)
        points = positions[used]
        attributes = {
            "POSITION": add_accessor(
                add_view(points.tobytes(), _ARRAY_BUFFER),
                len(points),
                "VEC3",
                _FLOAT,
                min=points.min(axis=0).tolist(),
                max=points.max(axis=0).tolist(),
            ),
            "NORMAL": (
                add_accessor(
                    add_view(_normals_bytes(normals[used]), _ARRAY_BUFFER, stride=4),
                    len(used), "VEC3", _BYTE, normalized=True,
                )
                if quantize
                else add_accessor(
                    add_view(normals[used].tobytes(), _ARRAY_BUFFER), len(used), "VEC3", _FLOAT
                )
            ),
        }
        if part.texture is not None:
            if id(part.texture) not in image_index:
                masked = part.alpha_cutoff is not None and part.texture.shape[2] == 4
                images.append(
                    {"bufferView": add_view(_png(part.texture), None), "mimeType": "image/png"}
                    if masked
                    else {"bufferView": add_view(_jpeg(part.texture), None), "mimeType": "image/jpeg"}
                )
                image_index[id(part.texture)] = len(images) - 1
            key = (id(part.texture), part.repeat)
            if key not in image_of:
                textures.append({"source": image_index[id(part.texture)], "sampler": 1 if part.repeat else 0})
                image_of[key] = len(textures) - 1
            attributes["TEXCOORD_0"] = (
                add_accessor(
                    add_view(_uv_bytes(uvs[used]), _ARRAY_BUFFER),
                    len(used), "VEC2", _UNSIGNED_SHORT, normalized=True,
                )
                if quantize and not repeat and not part.repeat
                else add_accessor(
                    add_view(uvs[used].tobytes(), _ARRAY_BUFFER), len(used), "VEC2", _FLOAT
                )
            )
            material = {
                "name": part.name,
                "pbrMetallicRoughness": {
                    "baseColorTexture": {"index": image_of[key]},
                    "metallicFactor": 0.0,
                    "roughnessFactor": 1.0,
                },
            }
            if part.alpha_cutoff is not None and part.texture.shape[2] == 4:
                material.update(
                    alphaMode="MASK", alphaCutoff=float(part.alpha_cutoff), doubleSided=True
                )
        else:
            if colours is not None:
                attributes["COLOR_0"] = (
                    add_accessor(
                        add_view(_colours_bytes(colours[used]), _ARRAY_BUFFER, stride=4),
                        len(used), "VEC3", _UNSIGNED_BYTE, normalized=True,
                    )
                    if quantize
                    else add_accessor(
                        add_view(colours[used].tobytes(), _ARRAY_BUFFER), len(used), "VEC3", _FLOAT
                    )
                )
            material = {
                "name": part.name,
                "pbrMetallicRoughness": {
                    "baseColorFactor": [*(part.colour or (1.0, 1.0, 1.0)), 1.0]
                    if colours is None
                    else [1.0, 1.0, 1.0, 1.0],
                    "metallicFactor": 0.0,
                    "roughnessFactor": 1.0,
                },
            }
        materials.append(material)
        short = quantize and len(used) <= 65535
        indices_at = add_accessor(
            add_view(
                local.astype("<u2" if short else "<u4").tobytes(), _ELEMENT_ARRAY_BUFFER
            ),
            int(local.size),
            "SCALAR",
            _UNSIGNED_SHORT if short else _UNSIGNED_INT,
        )
        meshes.append(
            {
                "name": part.name,
                "primitives": [
                    {"attributes": attributes, "indices": indices_at, "material": index}
                ],
            }
        )
        node = {"name": part.name, "mesh": index}
        if part.extras:
            node["extras"] = part.extras
        nodes.append(node)

    plain = None

    kind_repeat = False

    def image_texture(img: np.ndarray, cutoff, tiles: bool) -> int:
        """The texture of an image (written once, shared with the parts that use it) and its sampler."""
        nonlocal kind_repeat
        if id(img) not in image_index:
            masked = cutoff is not None and img.shape[2] == 4
            images.append({"bufferView": add_view(_png(img), None), "mimeType": "image/png"} if masked
                          else {"bufferView": add_view(_jpeg(img[:, :, :3]), None), "mimeType": "image/jpeg"})
            image_index[id(img)] = len(images) - 1
        key = (id(img), bool(tiles))
        if key not in image_of:
            textures.append({"source": image_index[id(img)], "sampler": 1 if tiles else 0})
            image_of[key] = len(textures) - 1
        kind_repeat |= bool(tiles)
        return image_of[key]

    def shape_mesh(label: str, verts: np.ndarray, faces: np.ndarray, cols: np.ndarray, tex: dict | None = None) -> int:
        """A kind's shape as a mesh: one primitive in vertex colours, or with `tex` one primitive per image run
        (`levelkinds.Kind.shapes`), each with its texture (cut-outs masked, both sides) and the colours kept for a
        reader without textures."""
        nonlocal plain
        if plain is None:
            materials.append({"name": "instanced", "pbrMetallicRoughness": {
                "baseColorFactor": [1.0, 1.0, 1.0, 1.0], "metallicFactor": 0.0, "roughnessFactor": 1.0}})
            plain = len(materials) - 1
        verts = np.ascontiguousarray(verts, np.float32)
        faces = np.ascontiguousarray(faces, np.uint32)
        nrm = compute_normals(verts.astype(np.float64), faces.astype(np.int64))
        cols = np.asarray(cols, np.float32)
        runs = tex["prims"] if tex else [(0, len(faces), None, None, False)]
        uv_all = np.asarray(tex["uv"], np.float32) if tex else None
        prims = []
        for f0, nf, img, cutoff, tiles in runs:
            if not nf:
                continue
            sub = faces[f0: f0 + nf]
            # Each run its own vertices: a reader expands every primitive's accessors whole.
            used, local = (np.unique(sub, return_inverse=True) if len(runs) > 1
                           else (np.arange(len(verts)), sub.ravel()))
            local = local.reshape(-1, 3)
            pv = verts[used]
            attrs = {
                "POSITION": add_accessor(add_view(pv.tobytes(), _ARRAY_BUFFER), len(pv), "VEC3", _FLOAT,
                                         min=pv.min(axis=0).tolist(), max=pv.max(axis=0).tolist()),
                "NORMAL": (add_accessor(add_view(_normals_bytes(nrm[used]), _ARRAY_BUFFER, stride=4), len(pv), "VEC3",
                                        _BYTE, normalized=True) if quantize
                           else add_accessor(add_view(np.ascontiguousarray(nrm[used]).tobytes(), _ARRAY_BUFFER),
                                             len(pv), "VEC3", _FLOAT)),
                "COLOR_0": add_accessor(add_view(_colours_bytes(cols[used]), _ARRAY_BUFFER, stride=4),
                                        len(pv), "VEC3", _UNSIGNED_BYTE, normalized=True),
            }
            short = len(pv) <= 65535
            idx = add_accessor(add_view(local.astype("<u2" if short else "<u4").tobytes(), _ELEMENT_ARRAY_BUFFER),
                               int(local.size), "SCALAR", _UNSIGNED_SHORT if short else _UNSIGNED_INT)
            if img is None:
                prims.append({"attributes": attrs, "indices": idx, "material": plain})
                continue
            uv = np.ascontiguousarray(uv_all[used], np.float32)
            attrs["TEXCOORD_0"] = add_accessor(add_view(uv.tobytes(), _ARRAY_BUFFER), len(uv), "VEC2", _FLOAT)
            material = {"name": f"{label} {len(prims)}", "pbrMetallicRoughness": {
                "baseColorTexture": {"index": image_texture(img, cutoff, tiles)},
                "metallicFactor": 0.0, "roughnessFactor": 1.0}}
            if cutoff is not None and img.shape[2] == 4:
                material.update(alphaMode="MASK", alphaCutoff=float(cutoff), doubleSided=True)
            materials.append(material)
            prims.append({"attributes": attrs, "indices": idx, "material": len(materials) - 1})
        meshes.append({"name": label, "primitives": prims})
        return len(meshes) - 1

    def instance_accessor(data: np.ndarray, kind: str, **extra) -> int:
        data = np.ascontiguousarray(data, np.float32)
        return add_accessor(add_view(data.tobytes(), None), len(data), kind, _FLOAT, **extra)

    for k in kinds or []:
        if not k.count or not k.shapes or not len(k.shapes[0][1]):
            continue
        label = f"{k.prefix}:{level} {k.name}" if level else f"{k.prefix}:{k.name}"
        ids = [shape_mesh(label if i == 0 else f"{label} {k.labels[i] if i < len(k.labels) else f'lod{i}'}", *s)
               for i, s in enumerate(k.shapes)]
        t = np.asarray(k.translation, np.float32)
        attrs = {
            "TRANSLATION": instance_accessor(t, "VEC3", min=t.min(axis=0).tolist(), max=t.max(axis=0).tolist()),
            "ROTATION": instance_accessor(k.rotation, "VEC4"),
            "SCALE": instance_accessor(k.scale, "VEC3"),
        }
        if k.rows is not None:
            for r in range(3):
                attrs[f"_ROW{r}"] = instance_accessor(np.asarray(k.rows)[:, r, :], "VEC4")
        extras = {"kind": k.name, "family": k.family,
                  "lods": ids[1:], "levels": list(k.labels), "triangles": k.triangles, "count": int(k.count),
                  "height": round(float(k.height), 3)}
        if k.lod_distances:
            extras["lodDistances"] = [float(d) for d in k.lod_distances]
        if getattr(k, "draw_as", None):
            extras["drawAs"] = k.draw_as
        nodes.append({"name": label, "mesh": ids[0],
                      "extensions": {"EXT_mesh_gpu_instancing": {"attributes": attrs}}, "extras": extras})

    document = {
        "asset": {"version": "2.0", "generator": "heat3d_ext_warthunder"},
        "scene": 0,
        "scenes": [{"nodes": list(range(len(nodes)))}],
        "nodes": nodes,
        "meshes": meshes,
        "materials": materials,
        "accessors": accessors,
        "bufferViews": views,
        "buffers": [{"byteLength": len(binary)}],
    }
    if quantize:
        # Byte normals are the one thing core glTF does not allow; the extension
        # is what says a reader has to understand them.
        document["extensionsUsed"] = ["KHR_mesh_quantization"]
        document["extensionsRequired"] = ["KHR_mesh_quantization"]
    if any("extensions" in n for n in nodes):
        # Not required: a reader without it still shows each kind's finest shape once, at the origin.
        document["extensionsUsed"] = document.get("extensionsUsed", []) + ["EXT_mesh_gpu_instancing"]
    if images:
        document["images"] = images
        document["textures"] = textures
        document["samplers"] = [
            {
                "magFilter": _LINEAR,
                "minFilter": _LINEAR_MIPMAP_LINEAR,
                "wrapS": _REPEAT if repeat else _CLAMP_TO_EDGE,
                "wrapT": _REPEAT if repeat else _CLAMP_TO_EDGE,
            }
        ]
        if kind_repeat or any(p.repeat for p in checked if p.texture is not None):
            document["samplers"].append(
                {"magFilter": _LINEAR, "minFilter": _LINEAR_MIPMAP_LINEAR, "wrapS": _REPEAT, "wrapT": _REPEAT}
            )

    text = json.dumps(document, separators=(",", ":")).encode("utf-8")
    text += b" " * ((-len(text)) % 4)
    binary.extend(b"\x00" * ((-len(binary)) % 4))

    with path.open("wb") as fh:
        fh.write(struct.pack("<III", _MAGIC, 2, 12 + 8 + len(text) + 8 + len(binary)))
        fh.write(struct.pack("<II", len(text), _JSON))
        fh.write(text)
        fh.write(struct.pack("<II", len(binary), _BIN))
        fh.write(bytes(binary))
    return path
