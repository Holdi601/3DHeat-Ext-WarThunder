"""
`heat3d-wt-level list`, `heat3d-wt-level extract <level>... | --all -o <folder>` and
`heat3d-wt-level layouts <level>... | --all -o <folder>`

Reads War Thunder's level files from the user's own install and writes each
level as `<folder>/<level>/<level>.glb`, `.json` and the tactical map PNGs;
`layouts` writes each level's game-mode layouts from its missions as
`<folder>/<level>/<level>.layouts.json` (layouts.py).
Prints `ok <glb> <triangles>` or `failed <level>: <why>` per level; exits 1 when
any failed, 2 when the game was not found or nothing was asked for.
"""

from __future__ import annotations

import argparse
import fnmatch
import sys
import traceback
from pathlib import Path

from . import __version__
from .install import find_game
from .level import (DEFAULT_DETAIL, DEFAULT_MAX_GRID, DEFAULT_OBJECT_MODE, DETAIL, OBJECT_MODES, Game, build,
                    describe)


def _game(args) -> Game | None:
    root = find_game(args.game)
    if root is None:
        print("War Thunder not found: pass --game <folder> or set HEAT3D_WT_GAME", file=sys.stderr)
        return None
    from . import oodle

    oodle.load_oodle(root)
    return Game(root)


def main(argv: list[str] | None = None) -> int:
    try:
        from . import update

        update.startup("heat3d_ext_warthunder")
    except Exception:  # an update check never stops a conversion
        pass
    ap = argparse.ArgumentParser(prog="heat3d-wt-level", description="War Thunder levels into 3DHeat .glb levels")
    ap.add_argument("--version", action="version", version=f"heat3d-wt-level {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list", help="list the levels in the install")
    ls.add_argument("--game", help="War Thunder folder (default: found through Steam or the launcher)")
    ex = sub.add_parser("extract", help="extract levels")
    ex.add_argument("levels", nargs="*", help="level names (as `list` prints them; wildcards allowed)")
    ex.add_argument("--all", action="store_true", help="every level")
    ex.add_argument("-o", "--out", type=Path, required=True, help="output folder; each level goes in <out>/<level>/")
    ex.add_argument("--game", help="War Thunder folder")
    ex.add_argument("--max-grid", type=int, default=DEFAULT_MAX_GRID,
                    help=f"heightmap samples a side, per part (default {DEFAULT_MAX_GRID})")
    ex.add_argument("--no-objects", action="store_true", help="leave out buildings, trees and other placed objects")
    ex.add_argument("--detail", choices=list(DETAIL), default=DEFAULT_DETAIL,
                    help=f"ground sampling, ground colour and object budget over the tank map (default {DEFAULT_DETAIL}; "
                         + ", ".join(f"{k}: {v['objects']:,} object triangles" for k, v in DETAIL.items()) + ")")
    ex.add_argument("--objects-mode", choices=list(OBJECT_MODES), default=DEFAULT_OBJECT_MODE,
                    help="mixed (default): trees and bushes instanced, buildings and other objects baked; "
                         "instanced: every object type once in the game's whole LOD chain, every placement an "
                         "instance, the viewer picks the LOD by distance (Level detail: Full = the game's finest); "
                         "baked: one LOD per type within the object budget, melted into textured parts")
    ex.add_argument("--max-object-triangles", type=int, default=None,
                    help="budget for baked objects (default: the --detail's): over it, costly types step down a LOD, then to a crown or their collision shape, then are left out")
    ex.add_argument("--no-generated", action="store_true", help="leave out the objects the land classes generate (forests, towns)")
    ex.add_argument("--no-terrain-colour", action="store_true", help="texture the ground with the tactical map, not the land classes")
    ex.add_argument("--no-texture", action="store_true", help="no images: the ground without the tactical map, objects in their colours only")
    ex.add_argument("--skip-existing", action="store_true", help="leave levels whose .glb exists")
    lo = sub.add_parser("layouts", help="each level's game-mode layouts (capture zones, battle areas, spawns...)")
    lo.add_argument("levels", nargs="*", help="level names (wildcards allowed)")
    lo.add_argument("--all", action="store_true", help="every level with multiplayer missions")
    lo.add_argument("--extracted", action="store_true", help="only the levels already extracted into the output folder")
    lo.add_argument("-o", "--out", type=Path, required=True, help="output folder; each level goes in <out>/<level>/")
    lo.add_argument("--game", help="War Thunder folder")
    args = ap.parse_args(argv)
    if args.cmd == "layouts":
        return _layouts(args)

    try:
        game = _game(args)
    except Exception as e:
        print(f"failed: {e}", file=sys.stderr)
        return 2
    if game is None:
        return 2
    levels = game.levels()
    if args.cmd == "list":
        for p in levels:
            try:
                d = describe(game, p)
            except Exception as e:
                print(f"{p.stem}\tunreadable: {e}")
                continue
            terrain = []
            if "heightmap" in d:
                hm = d["heightmap"]
                terrain.append(f"heightmap {hm['samples'][0]}x{hm['samples'][1]} @ {hm['cell']:g} m")
            if d.get("landTracer"):
                terrain.append("land mesh")
            print(f"{p.stem}\t{', '.join(terrain) or 'no terrain'}\tmaps: {', '.join(d['maps']) or '-'}")
        print(f"{len(levels)} levels in {game.root}", file=sys.stderr)
        return 0

    wanted = [p for p in levels if args.all or any(fnmatch.fnmatch(p.stem, w) for w in args.levels)]
    if not wanted:
        print("no level matches (see `heat3d-wt-level list`)", file=sys.stderr)
        return 2
    failed = 0
    for p in wanted:
        dest = args.out / p.stem
        if args.skip_existing and (dest / f"{p.stem}.glb").exists():
            print(f"skip {dest / (p.stem + '.glb')}")
            continue
        lock = _lock(dest, p.stem)
        if lock is None:
            print(f"busy {p.stem}: another extraction is writing it", flush=True)
            continue
        try:
            rec = build(game, p, dest, max_grid=args.max_grid, textures=not args.no_texture, objects=not args.no_objects,
                        max_object_triangles=args.max_object_triangles, detail=args.detail,
                        generate=not args.no_generated, terrain=not args.no_terrain_colour,
                        log=lambda s: print(s, flush=True), objects_mode=args.objects_mode)
            print(f"ok {dest / (p.stem + '.glb')} {sum(rec['triangles'].values())} triangles {rec['seconds']} s", flush=True)
        except Exception as e:
            failed += 1
            print(f"failed {p.stem}: {type(e).__name__}: {e}", flush=True)
            if "HEAT3D_DEBUG" in __import__("os").environ:
                traceback.print_exc()
        finally:
            lock.close()
    return 1 if failed else 0


def _layouts(args) -> int:
    import json

    from . import layouts
    from .vromfs import Vromfs

    root = find_game(args.game)
    if root is None or not (root / "mis.vromfs.bin").is_file():
        print("War Thunder not found: pass --game <folder> or set HEAT3D_WT_GAME", file=sys.stderr)
        return 2
    arc = Vromfs(root / "mis.vromfs.bin")
    index = layouts.mission_index(arc)
    wanted = [lv for lv in sorted(index) if args.all or args.extracted
              or any(fnmatch.fnmatch(lv, w) for w in args.levels)]
    if args.extracted:
        wanted = [lv for lv in wanted if (args.out / lv / f"{lv}.glb").is_file()]
    if not wanted:
        print("no level with missions matches", file=sys.stderr)
        return 2
    failed = 0
    for lv in wanted:
        try:
            doc = layouts.level_layouts(arc, lv, index[lv], f"heat3d-wt-level {__version__}")
            dest = args.out / lv / f"{lv}.layouts.json"
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(".tmp")
            tmp.write_text(json.dumps(doc, separators=(",", ":")), encoding="utf-8")
            tmp.replace(dest)
            n, o, z, s = layouts.counts(doc)
            print(f"ok {dest} {n} layouts, {o} objectives, {z} zones, {s} spawns", flush=True)
        except Exception as e:
            failed += 1
            print(f"failed {lv}: {type(e).__name__}: {e}", flush=True)
    return 1 if failed else 0


def _lock(dest: Path, name: str):
    """An open lock file held while a level is written, or None when another process holds it.

    The operating system lets go of it when the process ends, so a crashed extraction leaves no stale lock."""
    dest.mkdir(parents=True, exist_ok=True)
    fh = open(dest / f".{name}.lock", "a+b")
    try:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


if __name__ == "__main__":
    raise SystemExit(main())
