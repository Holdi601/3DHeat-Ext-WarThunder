"""
The made-up example the packed program runs on a clean machine (tools/check_package.py): a battle becomes a match, and an
install of a few small archives the catalogue and the weapon reach.

A level's ground is left out: `extract <level>` asks for the Oodle library of an installed War Thunder before it opens
any level, also one that is not packed with it.
"""

from __future__ import annotations

from pathlib import Path

import levelsynth
from heat3d_ext_warthunder.vromfs import Blk, read_vromfs_bytes
from test_content import _game
from test_convert import battle
from test_ranges import archive

UNITS = '"<ID|readonly|noverify>";"<English>"\r\n"f_15a_0";"F-15A Eagle"\r\n"f_15a_1";"F-15A"\r\n'


def _tree(b: Blk) -> tuple:
    return b.name, b.params, [_tree(c) for c in b.blocks]


def make(folder: Path) -> dict:
    (folder / "battle.wrpl").write_bytes(battle())
    game = _game(folder)  # -> game/
    aces = read_vromfs_bytes((game / "aces.vromfs.bin").read_bytes())
    aces.update({name: levelsynth.blk(_tree(b)) for name, b in archive().blks.items()})
    (game / "aces.vromfs.bin").write_bytes(levelsynth.vromfs(aces))
    (game / "lang.vromfs.bin").write_bytes(levelsynth.vromfs({"lang/units.csv": UNITS.encode("utf-8")}))
    return {"games": {"warthunder": "game"},
            "run": [["info", "battle.wrpl", "--json"], ["convert", "battle.wrpl", "-o", "out"],
                    ["heat3d-wt-replay", "battle.wrpl", "-o", "loose", "--loose", "--game", "game"],
                    ["extract", "content:catalog", "content:ranges"]],
            "expect": ["out/*/*.3dheat", "loose/*/*.parquet", "loose/*/*.match.json", "levels/warthunder/catalog.json",
                       "levels/warthunder/ranges.json"]}
