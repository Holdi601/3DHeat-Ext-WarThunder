"""
What helped or hindered a vehicle's guns in a War Thunder replay: the side file `<match>.influences.parquet` (role
`influences` in the match's .3dheat, 3DHeat's docs/influences.md), never rows of the main table.

What the replay names, and so what becomes a row (from the parts' health, 0xF09A, the `module` rows):

- a crew member hurt or knocked out: the gunner, the loader, the commander, an aircraft's gunner;
- the gun hurt or knocked out (barrel, breech; an aircraft's guns);
- the turret drive (horizontal and vertical) hurt or knocked out;
- the optics hurt or knocked out.

Each from the moment the part lost health until it worked again (`repaired`: a part fixed, a crew member replaced by
another), or open (still so when the vehicle was lost or the file ended). Each life is its own vehicle: a respawn
starts with nothing.

Directions only where the game's makers state them: a knocked-out gunner or gun means the vehicle cannot fire until
replaced or repaired; a knocked-out loader slows the reload; a damaged turret drive turns the turret slower; damaged
optics see worse. No size: the replay and the unit files read here give none (`inflSizeSource` empty or `developer`).

Not in the replay (`selfCheck.influences.notRecorded`): crew skill and crew level, how much a hurt part changes the
aim or the reload, the spread while moving (the speed at each shot is in the main table; the game publishes no
spread for it), consumables and boosters, and the crew's own changes of seat.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from . import heat3d_influence as hi

EVENT = hi.EVENT
#: The parquet key the row format's version is written under, and the version (influence-rows draft 4).
FORMAT_KEY = b"heat3d.influences.version"
FORMAT = b"4"
#: What the game has but a replay does not hold.
NOT_RECORDED = ("crew-skill", "crew-level", "damage-size", "moving-spread", "consumables", "crew-seat-change")
#: The side file's key columns, as the main table has them: the same time base and unit keys.
KEYS = {"time": "d", "event": "s", "track": "s", "player": "s", "userId": "s", "team": "s", "life": "s",
        "uid": "l", "Vehicle": "s"}

#: Crew members whose loss changes the guns, by the start of their part's name: their word, and what being knocked
#: out changes (what the game's makers state), or '' where only that they are hurt is known.
CREW = {"gunner": ("Gunner", "noAttack"), "machine_gunner": ("Machine gunner", "noAttack"),
        "loader": ("Loader", "reload"), "commander": ("Commander", "")}
_ROLE = re.compile(r"^([a-z]+(?:_[a-z]+)*?)(?:_?\d+)?_dm$")
#: Part groups that change the guns: their word, what a hurt part changes, what a knocked-out one changes.
GROUPS = {"gun": ("Gun", "", "noAttack"), "turret_drive": ("Turret drive", "traverse", "traverse"),
          "optics": ("Optics", "sight", "sight")}


def _what(part: str, group: str) -> tuple[str, str, str] | None:
    """A part's word, what hurt changes, what knocked out changes; None for a part that does not change the guns."""
    p = part.lower()
    if group == "crew":
        m = _ROLE.match(p)
        if m and m.group(1) in CREW:
            word, out = CREW[m.group(1)]
            return word, "", out
        return None
    if group in GROUPS:
        return GROUPS[group]
    return None


def _number(part: str) -> str:
    """`loader_02_dm` -> ' 2', `gunner_dm` -> ''."""
    digits = "".join(c for c in part.split("_dm")[0] if c.isdigit())
    return f" {int(digits)}" if digits else ""


def rows(modules: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    The influence rows from the `module` rows (part damaged, knocked out, working again), in time order: one row per
    part and state, from its change to the next change of the same part of the same life, open at the end.
    """
    out: list[dict[str, Any]] = []
    open_: dict[tuple[Any, str], dict[str, Any]] = {}
    for m in sorted(modules, key=lambda r: float(r["time"])):
        part, group, state = str(m.get("partName") or ""), str(m.get("partGroup") or ""), str(m.get("moduleState") or "")
        known = _what(part, group)
        if known is None:
            continue
        key = (m.get("life"), part)
        t = float(m["time"])
        had = open_.pop(key, None)
        if had is not None:
            had["inflTo"] = t
        if state not in ("damaged", "out"):
            continue
        word, hurt, gone = known
        what = gone if state == "out" else hurt
        name = f"{word}{_number(part)} {'knocked out' if state == 'out' else 'damaged' if group != 'crew' else 'hurt'}"
        # A stated direction: the makers say what a knocked-out gunner, gun or loader does; damage never helps.
        size_source = "developer" if what else ""
        infl = hi.Influence(f"{part}:{state}", name, "crew" if group == "crew" else "damage", hi.HINDERS, what,
                            source="recorded", size_source=size_source)
        row = {k: m.get(k) for k in KEYS if k != "event"}
        row.update(time=t, event=EVENT, **hi.row(infl, hi.Span(t, None)))
        open_[key] = row
        out.append(row)
    return out


def table_of(rows_: list[dict[str, Any]]) -> Any:
    """The side file `<match>.influences.parquet`, with the row format's version in its metadata."""
    import pyarrow as pa

    kinds = {"s": pa.string(), "d": pa.float64(), "f": pa.float64(), "i": pa.int32(), "l": pa.int64()}
    cols = {**KEYS, **{k: ("d" if v == "f" else v) for k, v in hi.COLUMNS.items()}}

    def cell(v: Any, kind: str) -> Any:
        if v is None:
            return None
        if kind == "s":
            return str(v)
        return v

    t = pa.table({k: pa.array([cell(r.get(k), v) for r in rows_], kinds[v]) for k, v in cols.items()})
    return t.replace_schema_metadata({FORMAT_KEY: FORMAT})


def check(rows_: list[dict[str, Any]], sidecar: str) -> dict[str, Any]:
    """`selfCheck.influences`: rows per id kind, what the replay does not hold, the file and its format."""
    return {**hi.check(rows_, NOT_RECORDED), "sidecar": sidecar, "count": len(rows_), "format": FORMAT.decode()}
