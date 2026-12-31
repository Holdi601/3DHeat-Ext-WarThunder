"""
A replay as the 3DHeat viewer reads it: one Parquet table of every unit's
track, the weapons in flight and the kills, hits and launches where they
happened, and one match document with everything else the replay holds.

The table carries its reading instructions in the Parquet footer under
`heat3d` (see 3DHeat's docs/data-formats.md): positions in the game's metres,
x east, y up, z north - so Y is up and Z is mirrored, or north would be drawn
south - the time in seconds of the replay's clock, the player, the team, the
life (a unit's track from spawn to death), the look direction as a vector,
and `Vehicle`, the game's own vehicle id, which the viewer's figures match.

Who a track is comes from the replay's own records, never from a guess. The
entity stream (see ecs.py) creates every unit with its uid, vehicle, team and
player slot; a uid's samples belong to the unit last created with that uid.
Where a replay has no entity stream (older replays), kills and hits name the
uid, slot and vehicle of whoever dealt them, and the slots name the player.
"""

from __future__ import annotations

import bisect
import json
import math
import re
import struct
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import aiming, arsenal, damage_parts, ecs, economy, heat3d_check, install, mapside, names as vehicle_names, part_health, wrpl
from . import objectives as mission_objectives
from . import influence

#: Vehicle types in the results' crafts_info: which are aircraft, which helicopters, which boats.
AIR_TYPES = {"fighter", "assault", "bomber", "helicopter", "attack_helicopter", "utility_helicopter", "aircraft"}
HELI_TYPES = {"helicopter", "attack_helicopter", "utility_helicopter"}
BOAT_TYPES = {"boat", "gun_boat", "torpedo_boat", "torpedo_gun_boat", "submarine_chaser", "naval_ferry_barge", "minelayer"}
#: A track is also cut where its unit is not seen for this long (s).
GAP = {"air": 30.0, "ground": 60.0}
#: A track is cut where its unit moves further than this speed allows (m/s; a fighter's top speed is under 750
#: m/s, a fast boat's 30, a missile's under 1800) and further than the slack (m, the samples' own scatter): a respawn, a rearm, a
#: relocation, a client's correction.
TOP_SPEED = {"air": 750.0, "ground": 40.0, "weapon": 1800.0}
SLACK = {"air": 60.0, "ground": 8.0, "weapon": 40.0}
#: An aircraft's samples after its death are its wreck for at most this long (s), or until its entity is removed. A
#: ground unit's or ship's wreck lasts as long as the game keeps it: until its entity is removed or its samples end.
WRECK = 60.0
#: A life's end is put at its entity's removal when that comes at most this long (s) after its last sample (a distant
#: wreck is refreshed every 5.5 s).
REMOVED_NEAR = 6.0
#: A projectile's launcher: the nearest unit within this distance (m) and time (s) of its release.
LAUNCHER_M, LAUNCHER_S = 300.0, 1.5

#: How the viewer reads the table; see the module docstring.
HINTS = {
    "version": 1,
    "kind": "warthunder-replay",
    "game": "War Thunder",
    "axes": {"up": "y", "flipX": False, "flipY": False, "flipZ": True, "scale": 1},
    # No "entity" size: the viewer reads it as the width of a person (0.8 m) and would scale metres by it.
    "columns": {
        "x": "x",
        "y": "y",
        "z": "z",
        "time": "time",
        "timeUnit": "seconds",
        "personId": "track",
        "teamId": "team",
        # One match per file: keeps two loaded replays' tracks apart and lets the viewer pick a match.
        "sessionId": "match",
        "lookMode": "vector",
        "dirX": "dirX",
        "dirY": "dirY",
        "dirZ": "dirZ",
        "extra": ["event", "player", "userId", "life", "Vehicle", "VehicleName", "VehicleShortName", "VehicleNameKey",
                  "kind", "type", "uid", "ai", "isPlayer", "other", "weapon", "weaponName", "heading", "pitch", "roll", "speed", "alive",
                  "mission", "match", "extrapolated", "moved", "xRaw", "yRaw", "zRaw", "headingRaw", "pitchRaw",
                  "rollRaw", "targetX", "targetY", "targetZ", "otherVehicle", "otherLife", "hitLocalX", "hitLocalY",
                  "hitLocalZ", "hitDirX", "hitDirY", "hitDirZ", "hitPart", "hitFlag", "hitFlags", "hitOutcome",
                  "hitShell", "calibre", "ammoType", "ammoName", "ammoSlot", "fireId", "fireKind",
                  "fireLocalX", "fireLocalY", "fireLocalZ", "ammoSource", "ammoConfidence", "ammoSpeedError", "hitPartName", "hitKey", "shellSpeed", "shellValue", "shellPointX", "shellPointY", "shellPointZ", "shellDirX", "shellDirY", "shellDirZ", "shellLocalX", "shellLocalY", "shellLocalZ", "shellLocalDirX", "shellLocalDirY", "shellLocalDirZ", "afterHitMessage", "afterHitFlags", "afterHitValue", "afterHitCount", "damagedPartIds", "damagedParts", "damagedGroups", "crewDamaged", "ammoDamaged", "damagedFlags", "firePart", "fireNode", "partName", "partGroup", "hitPartNumber", "destroyedParts", "damagedFrom", "damagedHealth", "moduleState", "partHealth", "ammoBelt",
                  "rpm", "vx", "vy", "vz", "engine", "afterburner",
                  "engineCondition", "ammo", "throttle", "elevator", "aileron", "rudder", "ias", "vario", "fuel",
                  "manifoldPressure", "gear", "oilTemperature", "headTemperature", "turretYaw", "gunPitch",
                  "turrets", "turretYawRaw", "gunPitchRaw", "viewYaw", "viewPitch", "aimHeading", "aimPitch", "aimDistance", "zoom", "cameraMode",
                  "sensors", "sensorModes", "sensorContacts", "sensorLocks", "opticX", "opticY", "opticZ", "lockX", "lockY",
                  "lockZ", "sightX", "sightY", "sightZ", "difficulty",
                  "gameMode", "cost_fired_sl", "cost_lost_sl", "earn_sl", "earn_rp", "currency", "econ_basis",
                  "rewardType", "won", "matchWon", "round", "roundEndReason", "mapSide", "mapSideFrom"],
    },
    # Not mapping hints, a statement of the angles' sense for whoever draws attitudes.
    "conventions": {"heading": "compass degrees, clockwise from north", "pitch": "degrees, nose up positive",
                    "roll": "degrees, right wing down positive (aircraft; checked against turns; ground units "
                            "right side down, checked against their shots)",
                    "turretYaw": "degrees relative to the hull, clockwise seen from above positive, 0 straight ahead",
                    "gunPitch": "degrees relative to the hull, up positive",
                    "viewYaw": "where the player looks: compass degrees in the world, clockwise from north, as "
                               "aimHeading (not relative to the hull); a ground unit's aim, else (server replays) "
                               "its player's camera: a targeting camera's (a drone's, a pod's) own direction",
                    "viewPitch": "where the player looks: degrees up in the world, as aimPitch",
                    "camera": "kind 'camera' rows: the recording player's replay camera, its own track",
                    "zoom": "the camera's zoom: on 'camera' rows the recording player's; on a unit's rows (server "
                            "replays) its player's, with cameraMode; about 1 (a tank's third-person view 1.19) is "
                            "no sight",
                    "cameraMode": "server replays: the camera the unit's player uses (the game's number: a tank's "
                                  "third-person view 29, its gunner's sight 39; an aircraft's own view 0, its "
                                  "targeting camera 21)",
                    "sensors": "aircraft: each sensor the flight model sends, in order: d (detecting: radar, IRST, "
                               "warning receiver) or o (optical: targeting pod, sight), its slot in the aircraft's "
                               "own sensor list, + on (o: tracking a point) or - off; e.g. 'd0+ d1+ d2- o3-'",
                    "sensorModes": "aircraft: per detecting sensor that is on, its mode word in hex and mode byte "
                                   "as sent ('d0:9850/62'; not decoded: they change when the mode does)",
                    "sensorContacts": "aircraft: per detecting sensor, what it lists: units by uid, weapons in "
                                      "flight as their life ('w<eid hex>'), e.g. 'd0:161 168 w8001a2;d1:116'",
                    "sensorLocks": "aircraft: per detecting sensor that has picked a contact, the contact "
                                   "('d0:161'), same notation as sensorContacts",
                    "opticX": "aircraft: opticX/Y/Z the point an optical sensor (targeting pod, helicopter or "
                              "drone sight) tracks, the game's axes like x/y/z",
                    "lockX": "aircraft: lockX/Y/Z the point the aircraft's sensors track as their target (the "
                             "flight model's target with id (6, 0)), near the tracked aircraft",
                    "sightX": "aircraft: sightX/Y/Z where the sight, pod or drone camera looks (the flight "
                              "model's target with id (2, 7)): on the ground or on the unit it watches"},
}

COLUMNS = [
    ("time", "f64"),
    ("event", "str"),
    ("track", "str"),
    ("player", "str"),
    ("userId", "str"),
    ("team", "str"),
    ("life", "str"),
    ("uid", "i16"),
    ("kind", "str"),
    ("type", "str"),
    ("Vehicle", "str"),
    ("VehicleName", "str"),
    ("VehicleShortName", "str"),
    ("VehicleNameKey", "str"),
    ("ai", "bool"),
    ("isPlayer", "bool"),
    ("match", "str"),
    ("x", "f32"),
    ("y", "f32"),
    ("z", "f32"),
    ("dirX", "f32"),
    ("dirY", "f32"),
    ("dirZ", "f32"),
    ("heading", "f32"),
    ("pitch", "f32"),
    ("roll", "f32"),
    ("speed", "f32"),
    ("alive", "f32"),
    ("other", "str"),
    ("weapon", "str"),
    ("weaponName", "str"),
    ("mission", "str"),
    ("extrapolated", "bool"),
    ("moved", "f32"),
    ("xRaw", "f32"),
    ("yRaw", "f32"),
    ("zRaw", "f32"),
    ("headingRaw", "f32"),
    ("pitchRaw", "f32"),
    ("rollRaw", "f32"),
    ("targetX", "f32"),
    ("targetY", "f32"),
    ("targetZ", "f32"),
    ("otherVehicle", "str"),
    ("otherLife", "str"),
    ("hitLocalX", "f32"),
    ("hitLocalY", "f32"),
    ("hitLocalZ", "f32"),
    ("hitDirX", "f32"),
    ("hitDirY", "f32"),
    ("hitDirZ", "f32"),
    ("hitPart", "f32"),
    ("hitFlag", "f32"),
    ("hitFlags", "f32"),
    ("hitOutcome", "str"),
    ("hitShell", "str"),
    ("calibre", "f32"),
    ("ammoType", "str"),
    ("ammoName", "str"),
    ("ammoSlot", "str"),
    ("fireId", "str"),
    ("fireKind", "f32"),
    ("fireLocalX", "f32"),
    ("fireLocalY", "f32"),
    ("fireLocalZ", "f32"),
    ("ammoSource", "str"),
    ("ammoConfidence", "f32"),
    ("ammoSpeedError", "f32"),
    ("hitPartName", "str"),
    ("hitKey", "str"),
    ("shellSpeed", "f32"),
    ("shellValue", "f32"),
    ("shellPointX", "f32"),
    ("shellPointY", "f32"),
    ("shellPointZ", "f32"),
    ("shellDirX", "f32"),
    ("shellDirY", "f32"),
    ("shellDirZ", "f32"),
    ("shellLocalX", "f32"),
    ("shellLocalY", "f32"),
    ("shellLocalZ", "f32"),
    ("shellLocalDirX", "f32"),
    ("shellLocalDirY", "f32"),
    ("shellLocalDirZ", "f32"),
    ("afterHitMessage", "str"),
    ("afterHitFlags", "f32"),
    ("afterHitValue", "f32"),
    ("afterHitCount", "f32"),
    ("damagedPartIds", "str"),
    ("damagedParts", "str"),
    ("damagedGroups", "str"),
    ("crewDamaged", "f32"),
    ("ammoDamaged", "f32"),
    ("damagedFlags", "str"),
    ("firePart", "str"),
    ("fireNode", "str"),
    ("partName", "str"),
    ("partGroup", "str"),
    ("hitPartNumber", "f32"),
    ("destroyedParts", "str"),
    ("damagedFrom", "str"),
    ("ammoBelt", "str"),
    ("damagedHealth", "str"),
    ("moduleState", "str"),
    ("partHealth", "f32"),
    ("rpm", "f32"),
    ("vx", "f32"),
    ("vy", "f32"),
    ("vz", "f32"),
    ("engine", "str"),
    ("afterburner", "f32"),
    ("engineCondition", "f32"),
    ("ammo", "str"),
    ("throttle", "f32"),
    ("elevator", "f32"),
    ("aileron", "f32"),
    ("rudder", "f32"),
    ("ias", "f32"),
    ("vario", "f32"),
    ("fuel", "f32"),
    ("manifoldPressure", "f32"),
    ("gear", "f32"),
    ("oilTemperature", "f32"),
    ("headTemperature", "f32"),
    ("turretYaw", "f32"),
    ("gunPitch", "f32"),
    ("turrets", "str"),
    ("turretYawRaw", "f32"),
    ("gunPitchRaw", "f32"),
    ("viewYaw", "f32"),
    ("viewPitch", "f32"),
    ("aimHeading", "f32"),
    ("aimPitch", "f32"),
    ("aimDistance", "f32"),
    ("zoom", "f32"),
    ("cameraMode", "i16"),
    ("sensors", "str"),
    ("sensorModes", "str"),
    ("sensorContacts", "str"),
    ("sensorLocks", "str"),
    ("opticX", "f32"),
    ("opticY", "f32"),
    ("opticZ", "f32"),
    ("lockX", "f32"),
    ("lockY", "f32"),
    ("lockZ", "f32"),
    ("sightX", "f32"),
    ("sightY", "f32"),
    ("sightZ", "f32"),
    ("difficulty", "str"),
    ("gameMode", "str"),
    ("cost_fired_sl", "f32"),
    ("cost_lost_sl", "f32"),
    ("earn_sl", "f32"),
    ("earn_rp", "f32"),
    ("currency", "str"),
    ("econ_basis", "str"),
    ("rewardType", "str"),
    ("won", "i16"),
    ("matchWon", "i16"),
    ("round", "i16"),
    ("roundEndReason", "str"),
    ("mapSide", "i16"),
    ("mapSideFrom", "str"),
    ("effect", "str"),
]
# The aim and shells rows' own columns (aiming.py), after the rest.
COLUMNS += [c for c in aiming.AIM_COLUMNS if c[0] not in {n for n, _ in COLUMNS}]


@dataclass
class Sample:
    t: float
    x: float
    y: float
    z: float
    attitude: int | None = None
    #: Ground units: compass heading, pitch, roll in degrees (None when the state does not say).
    angles: tuple[float | None, float | None, float | None] | None = None
    #: Ground units: the position came packed in 64 bits (its height may need the replay's offset).
    packed: bool = False
    #: The flight-model entry's uid (while frames are re-timed).
    uid: int = -1
    #: Given the time it stands for, not its packet's (see `_retime`).
    retimed: bool = False
    #: Its unit's own speed limit (m/s; see `_own_limit`).
    limit: float = 0.0
    #: The client's dead reckoning, not a state it received (see `_dead_reckoned`).
    extrapolated: bool = False
    #: Before `_smooth` moved it: the position, and the attitude as (heading, pitch, roll) degrees.
    raw: tuple[float, float, float] | None = None
    raw_angles: tuple[float, float, float] | None = None
    #: The attitude `_smooth` gave it, (heading, pitch, roll) degrees in the table's conventions.
    smooth_angles: tuple[float, float, float] | None = None
    #: How far `_smooth` moved it (m).
    moved: float = 0.0
    #: Aircraft: its flight-model entry, an index into `Replay.flight_raw` (-1: none).
    entry: int = -1
    #: Tanks: per turret (yaw relative to the hull, clockwise positive; gun pitch), degrees (see wrpl._ground_turrets).
    turrets: list[tuple[float, float]] | None = None
    #: The recording player's own tank: its aim as sent (world angle anticlockwise from east, pitch, distance, distance).
    aim: tuple[float, float, float, float] | None = None
    #: Tanks: the main turret's (yaw, pitch) held to its drive's speed (see `limit_turrets`).
    turret: tuple[float, float] | None = None


@dataclass
class Unit:
    """One unit entity of the entity stream."""

    entity: ecs.Entity
    uid: int
    domain: str  # "air" or "ground": the channel its positions come in
    vehicle: str
    kind: str
    type: str
    team: str
    pid: int | None
    mission: str

    @property
    def placeholder(self) -> bool:
        return self.vehicle == "dummy_plane"


@dataclass
class Life:
    uid: int
    kind: str
    n: int
    samples: list[Sample]
    pid: int | None = None
    vehicle: str = ""
    player: str = ""
    user_id: str = ""
    team: str = ""
    unit: Unit | None = None
    #: When it was killed (replay seconds); the samples after it, for a while, are its wreck.
    died: float | None = None
    #: The figure kind and the game's type ("fighter", "destroyer").
    figure: str = ""
    type: str = ""
    #: The fastest step this life can take (m/s; see `_own_limit`).
    limit: float = 0.0
    #: The vehicle's names in the game's own localisation (see names.py): full, short, the key.
    vehicle_name: str = ""
    vehicle_short: str = ""
    vehicle_key: str = ""

    @property
    def id(self) -> str:
        return f"{self.uid}#{self.n}"

    @property
    def is_player(self) -> bool:
        """Driven by a player: a slot with a Gaijin account id. Everything else (mission units, AI aircraft,
        ground targets, ships, AA guns, placeholders) is AI."""
        return bool(self.user_id)

    @property
    def display(self) -> str:
        """The vehicle as a person reads it: the game's English name, else its id."""
        return self.vehicle_name or (self.vehicle if self.vehicle != "dummy_plane" else "")

    @property
    def start(self) -> float:
        return self.samples[0].t

    @property
    def end(self) -> float:
        return self.samples[-1].t

    def wreck_until(self) -> float | None:
        """Until when its samples after `died` are its wreck (alive 0): an aircraft's for at most WRECK seconds (a
        few AI aircraft fly on after a kill names them), a ground unit's or ship's to its end."""
        if self.died is None:
            return None
        end = self.died + WRECK if self.kind == "air" else math.inf
        gone = self.unit.entity.destroyed if self.unit else None
        return min(end, gone) if gone is not None and gone > self.died else end

    def gone(self, replay_end: float) -> float | None:
        """When the unit of this life is gone (the time of its `despawn` row): its entity's removal when that comes
        within REMOVED_NEAR seconds of its last sample, else its last sample. None when its samples run to the end
        of the replay (it is there at the end)."""
        e = self.unit.entity if self.unit else None
        if e is not None and e.destroyed is not None and self.end <= e.destroyed <= self.end + REMOVED_NEAR:
            return e.destroyed if e.destroyed < replay_end - 1.0 else None
        return self.end if self.end < replay_end - 1.0 else None


@dataclass
class Replay:
    """What was read from one battle's replay file(s)."""

    files: list[str]
    header: dict[str, Any]
    results: dict[str, Any]
    slots: dict[int, dict[str, Any]]
    tracks: dict[tuple[str, int], list[Sample]]
    kills: list[dict[str, Any]]
    hits: list[dict[str, Any]]
    chat: list[dict[str, Any]]
    end_ms: int
    layout: str
    problems: Counter = field(default_factory=Counter)
    packets: Counter = field(default_factory=Counter)
    settings: dict[str, Any] = field(default_factory=dict)
    stream: ecs.Stream = field(default_factory=ecs.Stream)
    #: eid index -> (t, x, y, z, group, guided) of a weapon in flight.
    shells: dict[int, list[tuple]] = field(default_factory=dict)
    explosions: list[dict[str, Any]] = field(default_factory=list)
    flak: list[dict[str, Any]] = field(default_factory=list)
    awards: list[dict[str, Any]] = field(default_factory=list)
    part_kills: list[dict[str, Any]] = field(default_factory=list)
    detections: list[dict[str, Any]] = field(default_factory=list)
    unit_states: list[dict[str, Any]] = field(default_factory=list)
    weather: list[dict[str, Any]] = field(default_factory=list)
    objects: dict[str, dict[str, Any]] = field(default_factory=dict)
    cockpit: list[tuple[float, dict[int, float]]] = field(default_factory=list)
    triggers: list[dict[str, Any]] = field(default_factory=list)
    hints: list[dict[str, Any]] = field(default_factory=list)
    progress: list[dict[str, Any]] = field(default_factory=list)
    camera: list[dict[str, Any]] = field(default_factory=list)
    #: Single aircraft samples ahead of their time, re-timed (see `_relead`).
    releaded: int = 0
    #: Where a track was cut because its unit moved faster than it can (see `lives`).
    breaks: list[dict[str, Any]] = field(default_factory=list)
    #: Flight-model packets whose aircraft were all ahead of the packet's time (see `_retime`).
    retimed: list[dict[str, Any]] = field(default_factory=list)
    #: The packed ground heights' offset measured on this replay (see `_packed_height`).
    packed_height: dict[str, Any] = field(default_factory=dict)
    #: Samples left out of the table, by why.
    dropped: Counter = field(default_factory=Counter)
    #: Every message id seen, by "type" or "type/0xid" ("4/unit/0xid" for messages to a unit), for the record.
    seen_ids: Counter = field(default_factory=Counter)
    #: Messages to units (see wrpl.read_mpi): (t, ext UID, message id, payload), resolved by `unit_messages`.
    unit_msgs: list[tuple[float, int, int, bytes]] = field(default_factory=list)
    #: Replicated objects (0xF02D, 0xF0AA): (t, message id, object id, ext UID or None, its fields, its body).
    reflection: list[tuple[float, int, int, int | None, dict[int, bytes], bytes]] = field(default_factory=list)
    #: Packets no reader here takes, kept whole for the messages sidecar: (t, packet type, message id or None, payload).
    raw: list[tuple[float, int, int | None, bytes]] = field(default_factory=list)
    #: Every flight-model entry whole: (t, uid, bit count, bits, the bit it started at in its first byte), for the flight sidecar (see `flight_table`).
    flight_raw: list[tuple[float, int, int, bytes, int]] = field(default_factory=list)
    #: `flight_raw` decoded (wrpl.flight_extras; None where an entry does not read), made by `flight_entries`.
    flight_x: list[dict[str, Any] | None] | None = None


def _decompress():
    try:
        import zstandard
    except ImportError:
        return None
    return lambda b: zstandard.ZstdDecompressor().stream_reader(b).read()


#: Readers of further game messages: id -> (reader, the Replay list it goes to).
_MORE = {
    wrpl.EXPLOSION: (wrpl.read_explosion, "explosions"),
    wrpl.FLAK: (wrpl.read_flak, "flak"),
    wrpl.STREAK: (wrpl.read_streak, "awards"),
    wrpl.PART_KILL: (wrpl.read_part_kill, "part_kills"),
    wrpl.DETECTED: (wrpl.read_detected, "detections"),
    wrpl.UNIT_STATE: (wrpl.read_unit_state, "unit_states"),
    wrpl.WEATHER: (wrpl.read_weather, "weather"),
    wrpl.TRIGGER: (wrpl.read_trigger, "triggers"),
    wrpl.HINT: (wrpl.read_trigger, "hints"),
    wrpl.PROGRESS[0]: (wrpl.read_fields_hex, "progress"),
    wrpl.PROGRESS[1]: (wrpl.read_fields_hex, "progress"),
    wrpl.CAMERA: (wrpl.read_camera, "camera"),
}


def _id_key(pk: wrpl.Packet) -> str:
    p = pk.payload
    if pk.type == 4 and pk.message is not None:
        return f"4/{pk.message:#06x}"
    if pk.type == 4 and len(p) >= 5 and p[0] == 0xFF:
        # Messages to a unit: the object id, the unit's entity (LEB128), the message id (see wrpl.read_mpi).
        try:
            return f"4/unit/{wrpl.read_mpi(p)[2]:#06x}"
        except (wrpl.FormatError, IndexError):
            return "4/unit/?"
    if pk.type == 6 and p:
        return f"6/{p[0]:#04x}"
    return str(pk.type)


def read(paths: list[Path], game: str | Path | None = None, level_heights_: bool = True) -> Replay:
    """
    One battle from its file or, for a server replay, its parts (every file
    must be of the same session; they are read in part order). `game`: the War Thunder folder whose level
    heightmap places the packed ground heights (found by itself when not given; `level_heights_` False: not used).
    """
    parts = []
    for p in paths:
        buf = Path(p).read_bytes()
        parts.append((wrpl.read_header(buf), buf, str(p)))
    sessions = {(h["sessionId"], h["server"]) for h, _, _ in parts}
    if len(sessions) > 1:
        raise wrpl.FormatError(f"files of {len(sessions)} different battles; give one battle's files at a time")
    parts.sort(key=lambda t: t[0]["part"])
    header = dict(parts[0][0])
    r = Replay([p for _, _, p in parts], header, {}, {}, {}, [], [], [], 0, "")
    tracks: dict[tuple[str, int], list[Sample]] = defaultdict(list)
    frames: list[tuple[float, list[Sample]]] = []
    shells: dict[int, list[tuple]] = defaultdict(list)
    problems, seen = r.problems, r.packets
    last_burst: tuple[int, int, bytes] | None = None
    ground = wrpl.GroundReader(int(header.get("version") or 0))
    unzstd = _decompress()
    if header.get("settingsSize"):
        try:
            r.settings = wrpl.read_settings(parts[0][1])
        except (wrpl.FormatError, IndexError, ValueError, struct.error):
            problems["settings"] += 1
    for h, buf, _ in parts:
        if 0 < h["resultsOffset"] < len(buf):
            try:
                r.results = wrpl.read_blk(buf[h["resultsOffset"] :]) or r.results
            except (wrpl.FormatError, IndexError, ValueError):
                problems["results"] += 1
        stream = list(wrpl.packets(wrpl.packet_stream(buf, h)))
        if not r.layout:
            flight = [p.payload for p in stream if p.type == 2][:80]
            r.layout = wrpl.flight_layout(flight) if flight else ""
        for pk in stream:
            r.end_ms = max(r.end_ms, pk.ms)
            r.seen_ids[_id_key(pk)] += 1
            t = pk.ms / 1000.0
            if pk.type == 2:
                seen["flight"] += 1
                whole: list = []
                entries, err = wrpl.read_flight(pk.payload, r.layout or "2026", whole)
                if err:
                    # A list that does not parse to its end is not trusted at all; it is kept whole.
                    problems["flight"] += 1
                    entries = []
                    r.raw.append((t, 2, None, pk.payload))
                else:
                    base = len(r.flight_raw)
                    r.flight_raw += [(t, *w) for w in whole]
                frames.append((t, [Sample(t, x, y, z, att, uid=uid, entry=base + i if not err else -1)
                                   for i, (uid, x, y, z, att) in enumerate(entries) if _plausible(x, y, z)]))
            elif pk.type == 3:
                try:
                    r.chat.append({"t": t, **wrpl.read_chat(pk.payload)})
                except wrpl.FormatError:
                    problems["chat"] += 1
                    r.raw.append((t, 3, None, pk.payload))
            elif pk.type == 6:
                seen["entity"] += 1
                r.stream.feed(pk.payload, t)
                if pk.payload and pk.payload[0] not in (0x20, 0x21, 0x22, 0x23, 0x24, 0x25, 0x26):
                    r.raw.append((t, 6, pk.payload[0], pk.payload))
            elif pk.type == 4 and pk.payload[:1] == b"\xff":
                try:
                    _, ext, mid, at = wrpl.read_mpi(pk.payload)
                    seen["unit"] += 1
                    r.unit_msgs.append((t, ext, mid, pk.payload[at:]))
                except (wrpl.FormatError, IndexError):
                    problems["unit"] += 1
                    r.raw.append((t, 4, None, pk.payload))
            elif pk.type == 4:
                m = pk.message
                name = "hit"
                try:
                    if m == wrpl.KILL:
                        name = "kill"
                        seen["kill"] += 1
                        r.kills.append({"t": t, **wrpl.read_kill(pk.payload)})
                    elif m in (wrpl.CRITICAL, wrpl.SEVERE):
                        seen["hit"] += 1
                        r.hits.append({"t": t, "severity": "critical" if m == wrpl.CRITICAL else "severe",
                                       **wrpl.read_damage(pk.payload)})
                    elif m == wrpl.SLOTS:
                        name = "slots"
                        seen["slots"] += 1
                        for k, v in wrpl.read_slots(pk.payload, unzstd).items():
                            r.slots.setdefault(k, {}).update(v)
                        for oid, ext, body in wrpl.reflection_objects(pk.payload, unzstd):
                            r.reflection.append((t, m, oid, ext, wrpl.reflection_fields(body), body))
                    elif m == wrpl.REDUNDANT_SLOTS:
                        name = "redundant reflection"
                        seen["redundantReflection"] += 1
                        for oid, ext, body in wrpl.reflection_objects(pk.payload, unzstd, flagged=False):
                            r.reflection.append((t, m, oid, ext, wrpl.reflection_fields(body), body))
                    elif m in (wrpl.GROUND_CLIENT, wrpl.GROUND_SERVER):
                        name = "ground"
                        seen["ground"] += 1
                        for uid, x, y, z, hd, pt, rl, packed, turrets, aim in ground.read(pk.payload):
                            if _plausible(x, y, z):
                                tracks[("ground", uid)].append(Sample(t, x, y, z, None, (hd, pt, rl), packed,
                                                                      turrets=turrets or None, aim=aim))
                    elif m in wrpl.SHELLS:
                        name = "shells"
                        seen["shells"] += 1
                        for group, idx, x, y, z, guided in wrpl.read_shells(pk.payload):
                            shells[idx].append((t, x, y, z, group, guided))
                    elif m == wrpl.COCKPIT:
                        name = "cockpit"
                        seen["cockpit"] += 1
                        r.cockpit.append((t, wrpl.read_cockpit(pk.payload)))
                    elif m == wrpl.OBJECTS:
                        name = "objects"
                        seen["objects"] += 1
                        for o in wrpl.read_objects(pk.payload):
                            r.objects.setdefault(o["name"], {"t": round(t, 3), **o})
                    elif m in _MORE:
                        reader, where = _MORE[m]
                        name = where
                        seen[where] += 1
                        # A server's stream holds nearly every other burst twice, the same bytes one after the other.
                        if m in (wrpl.EXPLOSION, wrpl.FLAK):
                            if last_burst == (m, pk.ms, pk.payload):
                                seen[f"{where} sent twice"] += 1
                                continue
                            last_burst = (m, pk.ms, pk.payload)
                        v = reader(pk.payload)
                        if v is not None:
                            getattr(r, where).append({"t": round(t, 3), **v})
                        if m == wrpl.CAMERA:
                            r.raw.append((t, 4, m, pk.payload))  # the table thins the camera; the sidecar keeps all
                    else:
                        r.raw.append((t, 4, m, pk.payload))
                except (wrpl.FormatError, EOFError, IndexError, ValueError, struct.error):
                    problems[name] += 1
                    r.raw.append((t, 4, m, pk.payload))
            elif pk.type not in (0, 1):
                r.raw.append((t, pk.type, None, pk.payload))
    r.retimed = _retime(frames)
    for _, samples in frames:
        for smp in samples:
            tracks[("air", smp.uid)].append(smp)
    r.tracks = dict(tracks)
    r.shells = dict(shells)
    r.packed_height = _packed_height(r, level_heights(header.get("level") or "", game) if level_heights_ else None)
    for k, v in r.stream.problems.items():
        problems[f"entity {k}"] += v
    return r


#: A flight-model packet is re-timed when at least this many moving aircraft are in it, ...
RETIME_MIN_AIRCRAFT = 5
#: ... their median lead over the packet's time is at least this (s), ...
RETIME_MIN_SHIFT = 0.3
#: ... and this share of them agree on it within 0.25 s.
RETIME_AGREE = 0.7


def _retime(frames: list[tuple[float, list[Sample]]]) -> list[dict[str, Any]]:
    """
    Now and then a client replay's flight-model packet holds every aircraft
    where it will be about 0.75 s later - all of them, by the same lead -
    and the next packet is back on time: the client wrote its extrapolated
    state after a network hitch. Read at the packet's time, each aircraft
    jumps forward and back (several thousand km/h). The lead is measured per
    packet: each aircraft's step from its last two on-time samples, along its
    velocity, against the time elapsed; when most moving aircraft agree, each
    aircraft that leads by that much is given the time it stands for (the
    recording player's own aircraft does not lead and keeps its time). The packet's own
    bytes do not say it (its entries and its tail are as usual); see the
    README. Returns the packets re-timed.
    """
    last: dict[int, list[Sample]] = {}
    out = []
    for t, samples in frames:
        leads: dict[int, float] = {}
        for smp in samples:
            hist = last.get(smp.uid)
            if not hist or len(hist) < 2:
                continue
            a, b = hist[-2], hist[-1]
            dt = b.t - a.t
            if not 0 < dt <= 1.5 or not 0 < t - b.t <= 1.5:
                continue
            v = ((b.x - a.x) / dt, (b.y - a.y) / dt, (b.z - a.z) / dt)
            vv = v[0] * v[0] + v[1] * v[1] + v[2] * v[2]
            if vv < 80.0 ** 2:
                continue
            step = (smp.x - b.x) * v[0] + (smp.y - b.y) * v[1] + (smp.z - b.z) * v[2]
            leads[id(smp)] = step / vv - (t - b.t)
        mid = 0.0
        if len(leads) >= RETIME_MIN_AIRCRAFT:
            ordered = sorted(leads.values())
            mid = ordered[len(ordered) // 2]
            agree = sum(1 for x in ordered if abs(x - mid) <= 0.25) / len(ordered)
            if mid >= RETIME_MIN_SHIFT and agree >= RETIME_AGREE:
                moved = 0
                for smp in samples:
                    # The recording player's own aircraft is not extrapolated: only those that lead are moved.
                    lead = leads.get(id(smp))
                    if lead is not None and abs(lead - mid) <= 0.25:
                        smp.t = t + lead
                        smp.retimed = True
                        moved += 1
                out.append({"time": round(t, 3), "lead": round(mid, 3), "aircraft": len(leads),
                            "agree": round(agree, 2), "moved": moved})
            else:
                mid = 0.0
        for smp in samples:
            if smp.t != t:
                continue
            # Only on-time samples are the reference for the next packets.
            hist = last.setdefault(smp.uid, [])
            hist.append(smp)
            if len(hist) > 2:
                del hist[0]
    return out


#: The packed heights' offset from pairs (below) is taken only from this many pairs on, ...
PACKED_PAIRS_MIN = 5
#: ... when they agree within this (m, 10th to 90th percentile) ...
PACKED_SPREAD_MAX = 2.0
#: ... and the offset is larger than this (m).
PACKED_OFFSET_MIN = 5.0
#: Against the level's heightmap: at least this many packed samples over the heightmap, ...
HEIGHTMAP_SAMPLES_MIN = 50
#: ... of which at least this share lies within HEIGHTMAP_NEAR m of the median offset (on the ground, not on a
#: bridge, a roof or in water) ...
HEIGHTMAP_AGREE = 0.5
HEIGHTMAP_NEAR = 1.0
#: ... and an offset is applied when it is larger than this (m). Checked on 15 server battles of 9 levels: the
#: packed heights lie on the heightmap plus a level's own offset within 0.1 m (10th to 90th percentile; 0, 7, -10,
#: -12, 25, -100 and -1,493 m).
HEIGHTMAP_OFFSET_MIN = 0.5


def heights_cache() -> Path:
    """Where decoded level heightmaps are kept (`level_heights`): `HEAT3D_WT_HEIGHTS`, else ~/.cache/heat3d-wt/heights."""
    import os

    return Path(os.environ.get("HEAT3D_WT_HEIGHTS") or Path.home() / ".cache" / "heat3d-wt" / "heights")


def _read_heightmap(path: Path):
    """(heights float32 rows = z, cols = x; cell; origin x; origin z) of a level file, decoded once and then kept in
    `heights_cache` (16-bit steps over the level's height range, named by the level and its file size); None when
    the level has no heightmap or it cannot be decoded (no Oodle library, for one)."""
    import os

    import numpy as np

    from . import dagorlevel

    cache = heights_cache() / f"{path.stem}-{path.stat().st_size}.npz"
    try:
        with np.load(cache) as z:
            lo, hi = float(z["lo"]), float(z["hi"])
            heights = (lo + z["q"].astype(np.float32) * np.float32((hi - lo) / 65535)).astype(np.float32)
            return heights, float(z["cell"]), float(z["ox"]), float(z["oz"])
    except (OSError, KeyError, ValueError):
        pass
    table, _ = dagorlevel.scan(path)
    if "HM2" not in table:
        return None
    b = table["HM2"][0]
    with path.open("rb") as fh:
        fh.seek(b.start)
        data = fh.read(b.end - b.start)
    hm = dagorlevel.read_heightmap(data, dagorlevel.Block("HM2", 0, len(data)))
    try:
        lo, hi = float(hm.heights.min()), float(hm.heights.max())
        q = np.round((hm.heights - lo) / max(hi - lo, 1e-6) * 65535).astype(np.uint16)
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_name(f"{cache.stem}.{os.getpid()}.tmp.npz")
        np.savez_compressed(tmp, q=q, lo=lo, hi=hi, cell=hm.cell, ox=hm.origin_x, oz=hm.origin_z)
        os.replace(tmp, cache)
    except OSError:
        pass  # no cache: decoded again next time
    return hm.heights, hm.cell, hm.origin_x, hm.origin_z


def level_heights(level: str, game: str | Path | None = None):
    """
    The ground height at game (x, z) arrays from the level's heightmap (HM2) in the install, bilinear, NaN outside
    it; None without an install, a heightmap or the means to decode it (any failure: the offset then comes from the
    replay alone). Only the heightmap's block is read from the level file, and its decoding is kept
    (`heights_cache`).
    """
    import numpy as np

    from . import install

    try:
        root = install.find_game(game)
        path = Path(root) / level if root and level else None
        if path is None or not path.is_file():
            return None
        got = _read_heightmap(path)
    except Exception:  # noqa: BLE001 - a level that cannot be read never stops a conversion
        return None
    if got is None:
        return None
    hh, cell, ox, oz = got
    rows, cols = hh.shape

    def height(x, z):
        fx = (np.asarray(x, np.float64) - ox) / cell
        fz = (np.asarray(z, np.float64) - oz) / cell
        inside = (fx >= 0) & (fx < cols - 1) & (fz >= 0) & (fz < rows - 1)
        fx, fz = np.clip(fx, 0, cols - 1.001), np.clip(fz, 0, rows - 1.001)
        c, r = np.floor(fx).astype(np.int64), np.floor(fz).astype(np.int64)
        tx, tz = fx - c, fz - r
        a = hh[r, c] * (1 - tx) + hh[r, c + 1] * tx
        b = hh[r + 1, c] * (1 - tx) + hh[r + 1, c + 1] * tx
        return np.where(inside, a * (1 - tz) + b * tz, np.nan)

    return height


def _height_offset(r: Replay, heights) -> dict[str, Any] | None:
    """The packed heights' offset against the level's heightmap (`_packed_height`), or None when unsure."""
    import numpy as np

    pts = [(s.x, s.y, s.z) for (kind, _), samples in r.tracks.items() if kind == "ground" for s in samples if s.packed]
    if len(pts) > 20000:  # an even subsample is plenty for a median
        pts = pts[:: len(pts) // 20000 + 1]
    if not pts:
        return None
    a = np.array(pts, np.float64)
    d = heights(a[:, 0], a[:, 2]) - a[:, 1]
    d = d[np.isfinite(d)]
    if len(d) < HEIGHTMAP_SAMPLES_MIN:
        return None
    mid = float(np.median(d))
    agree = float(np.mean(np.abs(d - mid) <= HEIGHTMAP_NEAR))
    out = {"samples": int(len(d)), "median": round(mid, 2), "agree": round(agree, 3), "sure": agree >= HEIGHTMAP_AGREE}
    if out["sure"]:
        out["offset"] = round(mid, 2) if abs(mid) > HEIGHTMAP_OFFSET_MIN else 0.0
    return out


def _packed_height(r: Replay, heights=None) -> dict[str, Any]:
    """
    Ground positions come as floats or packed in 64 bits; the packed height
    counts from -100 m on most levels but from higher up on a level whose
    ground lies high (by its water level, which can be more than a kilometre).

    The offset is measured against the level's heightmap when the install has the level (`heights`, see
    `level_heights`): the median of the ground height minus the packed height over the packed ground samples, taken
    when at least half of them agree with it within 1 m (`method` "heightmap"; 0.5 m or less is none).

    Without a heightmap (or when it is unsure) the offset comes from the replay's own data - a unit's float sample
    and its packed one under 12 s apart, and a unit's creation point (entity stream) against its first packed
    sample within 15 s - when at least five pairs agree within 2 m (10th to 90th percentile) on more than 5 m (their
    median; `method` "pairs"). Otherwise none is applied (`method` "none").
    """
    deltas: list[float] = []
    for (kind, uid), samples in r.tracks.items():
        if kind != "ground":
            continue
        for a, b in zip(samples, samples[1:]):
            if a.packed != b.packed and abs(b.t - a.t) < 12:
                f, p = (a, b) if b.packed else (b, a)
                if math.hypot(f.x - p.x, f.z - p.z) < 300:
                    deltas.append(f.y - p.y)
    for e in r.stream.entities:
        tm = e.comps.get("transform")
        if e.uid is None or not isinstance(tm, dict) or e.template.startswith(("aircraft", "sync")):
            continue
        for s in r.tracks.get(("ground", e.uid), []):
            if s.t >= e.t - 0.1:
                if s.packed and s.t - e.t < 15 and math.hypot(tm["pos"][0] - s.x, tm["pos"][2] - s.z) < 300:
                    deltas.append(tm["pos"][1] - s.y)
                break
    out: dict[str, Any] = {"pairs": len(deltas), "applied": 0.0, "method": "none"}
    offset = 0.0
    if len(deltas) >= 3:
        deltas.sort()
        mid = deltas[len(deltas) // 2]
        out["median"] = round(mid, 2)
        out["spread"] = round(deltas[int(len(deltas) * 0.9)] - deltas[int(len(deltas) * 0.1)], 2)
        if len(deltas) >= PACKED_PAIRS_MIN and out["spread"] < PACKED_SPREAD_MAX and abs(mid) > PACKED_OFFSET_MIN:
            offset, out["method"] = mid, "pairs"
    hm = _height_offset(r, heights) if heights is not None else None
    if hm is not None:
        out["heightmap"] = hm
        if hm["sure"]:
            offset, out["method"] = hm["offset"], "heightmap"
    if offset:
        out["applied"] = round(offset, 2)
        for (kind, _), samples in r.tracks.items():
            if kind == "ground":
                for s in samples:
                    if s.packed:
                        s.y += offset
    return out


def _plausible(x: float, y: float, z: float) -> bool:
    return all(math.isfinite(v) for v in (x, y, z)) and abs(x) < 200_000 and abs(z) < 200_000 and -1000 < y < 40_000


# ---------------------------------------------------------------- units: what each uid was


def craft_types(r: Replay) -> dict[str, str]:
    """Every vehicle in any player's line-up, with the game's type for it (fighter, destroyer, gun_boat...)."""
    ui = (r.results.get("uiScriptsData") or {}).get("playersInfo") or {}
    out: dict[str, str] = {}
    if not isinstance(ui, dict):
        return out
    for p in ui.values():
        if not isinstance(p, dict):
            continue
        crafts = p.get("crafts") if isinstance(p.get("crafts"), dict) else {}
        info = p.get("crafts_info") if isinstance(p.get("crafts_info"), dict) else {}
        for v in info.values():
            if isinstance(v, dict):
                name = v.get("name") or crafts.get(str(v.get("slot")))
                if name and v.get("type"):
                    out[str(name)] = str(v["type"])
    return out


_AA = ("flak", "zsu", "spaa", "gepard", "_aa", "aa_", "tunguska", "pantsir", "shilka", "strela", "m163", "m247",
       "m42", "m16_", "chaparral", "roland", "crotale", "ito_", "vulcan", "bofors", "tor_m", "osa", "zu_23",
       "skyguard", "stormer", "adats", "type_87", "type_81", "lvkv", "wirbelwind", "ostwind", "kugelblitz",
       "sidam", "otomatic", "falcon", "pvkv", "_sam", "sam_", "gun_25mm", "ystervark")
_BOATS = ("boat", "_pr_", "mtb", "_pt_", "pt_", "s_boot", "schnellboot", "lcs", "barge", "_mpk", "mkl_", "bmo",
          "vlt", "rboot", "fahrprahm", "lcm", "mgb", "mas_", "tka_", "_tk_")
_HELIS = ("ah_", "uh_", "mi_", "ka_", "sa_341", "sa_342", "bo_105", "tiger", "mangusta", "rooivalk", "lynx",
          "wz_", "z_9", "z_10", "z_19", "oh_", "ah1", "ah64", "heli")


def classify(template: str, class_name: str, types: dict[str, str]) -> tuple[str, str, str, str]:
    """(domain, kind, type, vehicle): the channel its positions come in, the figure kind, the game's type, the id."""
    path, _, vehicle = class_name.rpartition("/")
    path = path.lower()
    low = vehicle.lower()
    t = types.get(vehicle, "")
    base = template.split("+", 1)[0]
    if base == "aircraft" or base == "helicopter":
        if t in HELI_TYPES or base == "helicopter" or (not t and low.startswith(_HELIS)):
            return "air", "helicopter", t or "helicopter", vehicle
        return "air", "aircraft", t or "aircraft", vehicle
    if base == "ship" or path == "ships":
        boat = t in BOAT_TYPES or (not t and any(k in low for k in _BOATS))
        return "ground", "boat" if boat else "ship", t or ("boat" if boat else "ship"), vehicle
    if path == "structures" and "radar" in low:
        return "ground", "structure", "radar", vehicle
    if path == "air_defence" or t == "spaa" or (not t and any(k in low for k in _AA)):
        return "ground", "spaa", t or "spaa", vehicle
    if base in ("tank", "light_vehicle") or path == "tankmodels":
        if "truck" in low or "jeep" in low or "car_" in low:
            return "ground", "truck", t or "truck", vehicle
        if not t and ("_apc" in low or "btr_" in low or "m113" in low):
            return "ground", "apc", "apc", vehicle
        return "ground", "tank", t or ("tank" if base == "tank" else "vehicle"), vehicle
    if base == "fortification" or path == "structures":
        return "ground", "structure", "structure", vehicle
    return "ground", "ground", t or base, vehicle


def units(r: Replay) -> list[Unit]:
    """Every unit entity with a uid, in creation order."""
    types = craft_types(r)
    out = []
    for e in r.stream.entities:
        uid = e.uid
        if uid is None or e.template.startswith("sync_player"):
            continue
        domain, kind, typ, vehicle = classify(e.template, e.class_name, types)
        team = e.comps.get("team")
        pid = e.comps.get("unit__playerId")
        out.append(Unit(e, uid, domain, vehicle, kind, typ, str(team) if isinstance(team, int) and team > 0 else "",
                        pid if isinstance(pid, int) and 0 <= pid < 0x7FF else None, e.comps.get("unit__missionName") or ""))
    return out


# ---------------------------------------------------------------- lives and who


def unit_deaths(r: Replay, all_units: list[Unit]) -> dict[int, float]:
    """
    Each unit entity's death (eid -> replay seconds): the first kill record naming its uid as the victim while the
    entity is that uid's (from its creation to its removal or the next entity with the uid), or the first OnUnitDead
    (0xF04B) sent to the entity, whichever comes first.
    """
    out: dict[int, float] = {}
    by_uid: dict[int, list[Unit]] = defaultdict(list)
    for u in all_units:
        by_uid[u.uid].append(u)
    for k in r.kills:
        cands = by_uid.get(k.get("victimUid", wrpl.NO_UID), [])
        for i, u in enumerate(cands):
            e = u.entity
            end = min(e.destroyed if e.destroyed is not None else math.inf,
                      cands[i + 1].entity.t if i + 1 < len(cands) else math.inf)
            if e.t - 1.0 <= k["t"] <= end + 1.0:
                out[e.eid] = min(out.get(e.eid, math.inf), k["t"])
                break
    eids = {(u.entity.eid & 0x3FFFFF, u.entity.eid >> 22): u.entity for u in all_units}
    for t, ext, mid, _ in r.unit_msgs:
        if mid == 0xF04B:
            e = eids.get(wrpl.entity_of(ext))
            if e is not None and e.t - 1.0 <= t:
                out[e.eid] = min(out.get(e.eid, math.inf), t)
    return out


def lives(r: Replay, all_units: list[Unit] | None = None) -> list[Life]:
    """
    Every uid's samples, given to the unit entity last created with that uid
    before them (when the replay has an entity stream), and cut into lives
    where the unit changes, jumps further than it could move (a respawn) or is
    not seen for long. A kill does not cut: the game goes on sending the wreck
    as it falls or sinks, and those samples stay in the life, after `died`. A
    ground unit's or ship's wreck stays one life however long it is not seen
    (the game sends a distant one every 5.5 s, or not at all for minutes,
    until it removes it); before, a wreck seen again after a minute became a
    new life that read as alive. A life of one sample - a unit seen once where
    it spawned, then moved - is dropped.
    """
    if all_units is None:
        all_units = units(r)
    dead_at = unit_deaths(r, all_units)
    by_uid: dict[tuple[str, int], list[Unit]] = defaultdict(list)
    for u in all_units:
        by_uid[(u.domain, u.uid)].append(u)
    deaths: dict[int, list[float]] = defaultdict(list)
    for k in r.kills:
        if k.get("victimUid", wrpl.NO_UID) != wrpl.NO_UID:
            deaths[k["victimUid"]].append(k["t"])
    # When a uid deals a kill or a hit after it died, it is a new unit by then.
    acts: dict[int, list[float]] = defaultdict(list)
    for k in r.kills:
        acts[k.get("killerUid", wrpl.NO_UID)].append(k["t"])
    for h in r.hits:
        acts[h.get("uid", wrpl.NO_UID)].append(h["t"])
    out: list[Life] = []
    numbered: dict[int, int] = {}
    for (kind, uid), samples in sorted(r.tracks.items()):
        samples = sorted(samples, key=lambda s: s.t)
        cands = by_uid.get((kind, uid), [])
        starts = [u.entity.t for u in cands]

        def owner(t: float) -> Unit | None:
            i = bisect.bisect_right(starts, t + 0.5)
            for j in range(i - 1, -1, -1):
                if not cands[j].placeholder:
                    return cands[j]
            return cands[i - 1] if i else None

        if kind == "air":
            samples = _relead(samples, r)
            # A step out of the client's dead reckoning is measured from the last state it received (see `_from`).
            for q, e in zip(samples, _dead_reckoned(samples)):
                q.extrapolated = e
        runs: list[tuple[Unit | None, list[Sample]]] = []
        for s in samples:
            u = owner(s.t)
            if runs and runs[-1][0] is u:
                p = _from(runs[-1][1], s)
                dt = s.t - p.t
                d = math.dist((p.x, p.y, p.z), (s.x, s.y, s.z))
                # A wreck on the ground is not cut by a gap: it is the same wreck, where it was.
                wreck = kind == "ground" and u is not None and dead_at.get(u.entity.eid, math.inf) < p.t
                if (dt <= GAP[kind] or wreck) and d <= max(SLACK[kind], TOP_SPEED[kind] * dt):
                    runs[-1][1].append(s)
                    continue
                if dt <= GAP[kind]:
                    r.breaks.append({"uid": uid, "kind": kind, "time": round(s.t, 3), "from": [round(p.x), round(p.y), round(p.z)],
                                     "to": [round(s.x), round(s.y), round(s.z)], "distance": round(d),
                                     "seconds": round(dt, 3)})
            runs.append((u, [s]))
        # A slow unit is held to its own pace: a piston fighter's client correction is no faster than a jet. The
        # pace is the unit's (all its samples under one entity), so every piece of it is held to the same.
        pace: dict[int, float] = {}
        for u, run in runs:
            pace.setdefault(id(u), 0.0)
        for key in pace:
            pace[key] = _own_limit([q for u, run in runs if id(u) == key for q in run], kind)
        runs = [(u, piece) for u, run in runs for piece in _split_own(run, kind, uid, r, pace[id(u)])]
        # Lives are numbered per uid across both channels: a uid can come as an aircraft and as a ground unit.
        n = numbered.get(uid, 0)
        while runs:
            u, run = runs.pop(0)
            if len(run) < 2:
                continue
            # Killed while this run was seen, or within a moment of its last sample; a ground unit or ship whose entity
            # died before this run is its wreck from the start.
            died = min((t for t in deaths.get(uid, []) if run[0].t <= t <= run[-1].t + 1.0), default=None)
            if u is not None and u.entity.eid in dead_at:
                d_at = dead_at[u.entity.eid]
                if d_at <= run[-1].t + 1.0 and (kind == "ground" or run[0].t <= d_at):
                    died = d_at
                elif kind == "ground":
                    died = None
            # Without an entity stream a uid acting after its death is a new unit by then. With one, the entity
            # says who it is, and an act after a death is a weapon that was already on its way (a missile
            # launched before the pilot was shot down still scores).
            if u is None and died is not None and any(died + 1.0 < t <= run[-1].t + 2.0 for t in acts.get(uid, [])):
                runs.insert(0, (u, [q for q in run if q.t > died]))
                run = [q for q in run if q.t <= died]
                if len(run) < 2:
                    continue
            n += 1
            # A sunk ship or a burnt-out tank is sent on until the game removes it (a ship sinking 90 m): its wreck
            # is kept whole (alive 0), and its life ends where its samples end or its entity is removed.
            life = Life(uid, kind, n, run, unit=u)
            life.died = died
            life.limit = run[0].limit or TOP_SPEED[kind]
            out.append(life)
        numbered[uid] = n
    return out


#: A life's own speed limit: this many times its own 95th-percentile step speed, ...
OWN_FACTOR = 1.6
#: ... within these bounds (m/s; a piston fighter's dive is under 250 m/s, a jet's top speed under 750).
OWN_BOUNDS = {"air": (250.0, 750.0), "ground": (15.0, 40.0)}


def _step_list(samples: list[Sample]) -> list[float]:
    """Speeds of the steps 0.2 to 5 s long (shorter ones are timing jitter, longer ones gaps)."""
    out = []
    for a, b in zip(samples, samples[1:]):
        dt = b.t - a.t
        if 0.2 <= dt <= 5.0:
            out.append(math.dist((a.x, a.y, a.z), (b.x, b.y, b.z)) / dt)
    return out


def _own_limit(samples: list[Sample], kind: str) -> float:
    """
    How fast this unit can go: 1.6 times its own 95th-percentile step speed,
    no less than a piston fighter's dive (250 m/s) or a tank's 15 m/s, no
    more than the kind's top speed. Checked on the recording player's own
    aircraft, which the client does not extrapolate: this limit cuts it
    nowhere in the four replays (see the README).
    """
    lo, hi = OWN_BOUNDS[kind]
    v = sorted(_step_list(samples))
    if len(v) < 20:
        return hi
    return max(lo, min(hi, OWN_FACTOR * v[int(len(v) * 0.95)]))


def _from(run: list[Sample], s: Sample) -> Sample:
    """
    The sample a step to `s` is measured from: the run's last sample, or, when
    that is the client's dead reckoning and `s` is not, the last state the
    client received before it. A distant aircraft flown on straight for a
    while and then snapped to its next update has not moved faster than it
    can: received state to received state, its pace is its own (on the air
    arcade battle this keeps hundreds of players' tracks whole that were cut
    at each correction).
    """
    p = run[-1]
    if not p.extrapolated or s.extrapolated or len(run) < 2:
        return p
    # Only a correction: s is no further than DR_SNAP from where the dead reckoning would have had it.
    o = run[-2]
    f = (s.t - p.t) / (p.t - o.t) if p.t > o.t else 0.0
    ahead = (p.x + (p.x - o.x) * f, p.y + (p.y - o.y) * f, p.z + (p.z - o.z) * f)
    if math.dist(ahead, (s.x, s.y, s.z)) > DR_SNAP:
        return p
    for q in reversed(run):
        if not q.extrapolated:
            return q
    return p


#: The largest correction of a dead-reckoned aircraft taken as one (m): on the air arcade battle the client's snaps
#: are 6 m at the median, 40 m at the 90th and 75 m at the 99th percentile; a respawn moves kilometres.
DR_SNAP = 300.0


def _split_own(run: list[Sample], kind: str, uid: int, r: Replay, limit: float) -> list[list[Sample]]:
    """A run cut again where it steps faster than its unit's own limit (`_own_limit`); the cuts go to `r.breaks`."""
    if len(run) < 2:
        return [run]
    for s in run:
        s.limit = limit
    pieces: list[list[Sample]] = [[run[0]]]
    for s in run[1:]:
        p = _from(pieces[-1], s)
        dt = s.t - p.t
        d = math.dist((p.x, p.y, p.z), (s.x, s.y, s.z))
        if d > max(SLACK[kind], limit * dt):
            r.breaks.append({"uid": uid, "kind": kind, "time": round(s.t, 3), "from": [round(p.x), round(p.y), round(p.z)],
                             "to": [round(s.x), round(s.y), round(s.z)], "distance": round(d), "seconds": round(dt, 3),
                             "limit": round(limit)})
            pieces.append([])
        pieces[-1].append(s)
    return pieces


def _relead(samples: list[Sample], r: Replay) -> list[Sample]:
    """
    One aircraft's sample now and then leads its track like a whole packet
    does (see `_retime`), or lags it (a state that came late: on the air
    arcade battle single samples 0.4 s behind, 30 m back along the path): it
    lies ahead or behind along the flight path by 0.3 s or more, and the next
    sample carries on from the one before it. Such a
    sample is given the time it stands for, as `_retime` does for packets.
    """
    out = list(samples)
    for i in range(2, len(out) - 1):
        a, b, c, nxt = out[i - 2], out[i - 1], out[i], out[i + 1]
        dt = b.t - a.t
        if not 0 < dt <= 1.5 or not 0 < c.t - b.t <= 1.5:
            continue
        v = ((b.x - a.x) / dt, (b.y - a.y) / dt, (b.z - a.z) / dt)
        vv = v[0] * v[0] + v[1] * v[1] + v[2] * v[2]
        if vv < 80.0 ** 2:
            continue
        step = (c.x - b.x, c.y - b.y, c.z - b.z)
        lead = (step[0] * v[0] + step[1] * v[1] + step[2] * v[2]) / vv - (c.t - b.t)
        if abs(lead) < RETIME_MIN_SHIFT:
            continue  # on time (a lag of 0.3 s or more is a late state, re-timed the same way)
        along = [v[k] * (c.t - b.t + lead) for k in range(3)]
        off = math.dist(step, along)
        # The next sample carries on from b (where b would be by then), not from c.
        span = nxt.t - b.t
        ahead = (b.x + v[0] * span, b.y + v[1] * span, b.z + v[2] * span)
        on_from_b = math.dist(ahead, (nxt.x, nxt.y, nxt.z)) <= 30.0 + 0.3 * math.sqrt(vv) * span
        if off <= 150 and on_from_b:
            c.t += lead
            c.retimed = True
            r.releaded += 1
    return _no_twins(out, r)


def _no_twins(samples: list[Sample], r: Replay) -> list[Sample]:
    """
    A sample given its own time (see `_retime`, `_relead`) can land within a
    moment of the sample the game sent for that time: the same moment twice,
    a few metres apart, reads as a burst of speed. The re-timed one is left out.
    """
    samples.sort(key=lambda q: q.t)
    out: list[Sample] = []
    for smp in samples:
        if out and smp.t - out[-1].t < 0.2 and (smp.retimed or out[-1].retimed):
            if out[-1].retimed and not smp.retimed:
                out[-1] = smp
            r.dropped["re-timed sample within 0.2 s of another"] += 1
            continue
        out.append(smp)
    return out


# ---------------------------------------------------------------- dead reckoning and the smoother

#: A flight sample is the client's dead reckoning when it continues the straight line of the two samples before it,
#: at their pace, to within this (m): float32 positions of a map's size are exact to a few millimetres. The recording
#: player's own aircraft, which the client does not extrapolate, comes this close in 0.2 to 4 % of its samples (steady
#: straight flight, where moving them would change nothing); other aircraft in up to 55 %.
DR_TOLERANCE = 0.03
#: Between two received samples at most this far apart (s), the samples in between are put on a cubic through both
#: (positions and velocities); further apart, the extrapolated line is only bent over towards the next received one.
DR_CUBIC = 3.0
#: The smoother: a quadratic in time fitted over this many samples each side of a received sample ...
SMOOTH_HALF = 2
#: ... moves it to the fit, but by no more than max(SMOOTH_MIN m, SMOOTH_SECONDS * its speed) - about the scatter of
#: the received samples (along the track 2.8 m, across 4.5 m at the 90th percentile in the air arcade battle).
SMOOTH_MIN, SMOOTH_SECONDS = 2.0, 0.04


def _dead_reckoned(samples: list[Sample]) -> list[bool]:
    """
    Which samples of one track are the client's dead reckoning rather than a
    state it received. A client replay records every aircraft at the client's
    0.25 s ticks; between the updates it gets for a distant aircraft, the
    client moves it on along its last velocity and turns it on at its last
    rates (an aircraft rolling at 128 deg/s keeps rolling for as long as no
    update comes) and, when the next update comes, snaps it there. Such a
    sample lies on the straight line of the two before it, at their pace,
    exactly: c = b + (b - a) * dt_bc / dt_ab within `DR_TOLERANCE`. Both b
    and c of such a triple are dead reckoning; a, where the run starts, is the
    received state. Nothing in the flight entry marks it (every field and bit
    of the entries was tested against this), so it is found this way.
    """
    out = [False] * len(samples)
    for i in range(2, len(samples)):
        a, b, c = samples[i - 2], samples[i - 1], samples[i]
        d1, d2 = b.t - a.t, c.t - b.t
        if d1 <= 0 or not 0 < d2 <= 1.5:
            continue
        if math.dist((b.x, b.y, b.z), (c.x, c.y, c.z)) < 0.5:
            continue  # standing still is no evidence
        f = d2 / d1
        timed = math.dist((b.x + (b.x - a.x) * f, b.y + (b.y - a.y) * f, b.z + (b.z - a.z) * f), (c.x, c.y, c.z))
        even = math.dist((2 * b.x - a.x, 2 * b.y - a.y, 2 * b.z - a.z), (c.x, c.y, c.z))
        if min(timed, even) < DR_TOLERANCE:
            out[i] = out[i - 1] = True
    return out


def _quat(h: float, p: float, r: float) -> tuple[float, float, float, float]:
    """(heading, pitch, roll) degrees in the table's conventions as a quaternion (w, x, y, z) in east-north-up axes."""

    def axis(ax: int, ang: float) -> tuple[float, float, float, float]:
        s, c = math.sin(ang / 2), math.cos(ang / 2)
        return c, s if ax == 0 else 0.0, s if ax == 1 else 0.0, s if ax == 2 else 0.0

    return _qmul(_qmul(axis(2, -math.radians(h)), axis(0, math.radians(p))), axis(1, math.radians(r)))


def _qmul(a: tuple, b: tuple) -> tuple[float, float, float, float]:
    aw, ax, ay, az = a
    bw, bx, by, bz = b
    return (aw * bw - ax * bx - ay * by - az * bz, aw * bx + ax * bw + ay * bz - az * by,
            aw * by - ax * bz + ay * bw + az * bx, aw * bz + ax * by - ay * bx + az * bw)


def _from_quat(q: tuple) -> tuple[float, float, float]:
    """A quaternion of `_quat` back to (heading, pitch, roll) degrees."""
    w, x, y, z = q
    # The turned body axes: forward (+y before turning), and the up components of right (+x) and up (+z).
    fx, fy, fz = 2 * (x * y - w * z), 1 - 2 * (x * x + z * z), 2 * (y * z + w * x)
    rz = 2 * (x * z - w * y)
    uz = 1 - 2 * (x * x + y * y)
    return (math.degrees(math.atan2(fx, fy)) % 360, math.degrees(math.asin(max(-1.0, min(1.0, fz)))),
            math.degrees(math.atan2(-rz, uz)))


def _slerp(a: tuple, b: tuple, f: float) -> tuple:
    dot = sum(x * y for x, y in zip(a, b))
    if dot < 0:
        b, dot = tuple(-x for x in b), -dot
    if dot > 0.9995:
        q = tuple(x + (y - x) * f for x, y in zip(a, b))
    else:
        th = math.acos(dot)
        sa, sb = math.sin((1 - f) * th) / math.sin(th), math.sin(f * th) / math.sin(th)
        q = tuple(x * sa + y * sb for x, y in zip(a, b))
    n = math.sqrt(sum(x * x for x in q))
    return tuple(x / n for x in q)


def _hermite(p0: tuple, v0: tuple, p1: tuple, v1: tuple, t0: float, t1: float, t: float) -> tuple:
    h = t1 - t0
    s = (t - t0) / h
    a, b, c, d = 2 * s ** 3 - 3 * s ** 2 + 1, s ** 3 - 2 * s ** 2 + s, -2 * s ** 3 + 3 * s ** 2, s ** 3 - s ** 2
    return tuple(a * p0[k] + b * h * v0[k] + c * p1[k] + d * h * v1[k] for k in range(3))


def _smooth(life: Life, move: bool) -> None:
    """
    Marks the dead-reckoned samples of an aircraft's track (`_dead_reckoned`)
    and, with `move`, puts the track where the received states say it was:

    * a dead-reckoned sample between two received ones goes on a cubic through
      both, with each one's own velocity (a received state's velocity is the
      pace of the dead reckoning that follows it; else that of the received
      samples around it). Over more than `DR_CUBIC` seconds the extrapolated
      line is bent over to the next received sample instead, by the snap the
      client made there, so no sample moves further than that snap. Its
      attitude is turned evenly (slerp) from the one received attitude to the
      next, instead of the client's constant-rate spin; after the last
      received sample of the track the attitude is held.
    * a received sample is moved to a quadratic in time fitted over
      `SMOOTH_HALF` samples each side, by at most `SMOOTH_MIN` m or
      `SMOOTH_SECONDS` of its speed: received states come with a few metres of
      scatter (along the track: the time the client got them, not when they
      were true). A quadratic keeps a steady turn or pull-up as it is.

    The samples keep what the replay said in `raw` / `raw_angles`; `moved` is
    how far each went.
    """
    ss = life.samples
    n = len(ss)
    ext = _dead_reckoned(ss)
    for s, e in zip(ss, ext):
        s.extrapolated = e
    if not move:
        return
    pos = [(s.x, s.y, s.z) for s in ss]
    ang = [_angles(s) for s in ss]
    rec = [i for i in range(n) if not ext[i]]

    def velocity(j: int) -> tuple | None:
        i = rec[j]
        if i + 1 < n and ext[i + 1] and ss[i + 1].t > ss[i].t:
            dt = ss[i + 1].t - ss[i].t
            return tuple((pos[i + 1][k] - pos[i][k]) / dt for k in range(3))
        a = rec[j - 1] if j > 0 else i
        b = rec[j + 1] if j + 1 < len(rec) else i
        dt = ss[b].t - ss[a].t
        return tuple((pos[b][k] - pos[a][k]) / dt for k in range(3)) if 0 < dt <= DR_CUBIC else None

    new = list(pos)
    att: list[tuple | None] = [None] * n
    for j, a in enumerate(rec):
        b = rec[j + 1] if j + 1 < len(rec) else n
        if b - a < 2:
            continue
        inside = range(a + 1, b)
        if b == n:
            # Dead reckoning to the track's end: nothing received to go to; only the spin is stopped.
            for i in inside:
                att[i] = ang[a]
            continue
        t0, t1 = ss[a].t, ss[b].t
        va, vb = velocity(j), velocity(j + 1)
        if va is not None and vb is not None and t1 - t0 <= DR_CUBIC:
            for i in inside:
                new[i] = _hermite(pos[a], va, pos[b], vb, t0, t1, ss[i].t)
        elif va is not None:
            snap = tuple(pos[b][k] - (pos[a][k] + va[k] * (t1 - t0)) for k in range(3))
            for i in inside:
                f = (ss[i].t - t0) / (t1 - t0)
                f = f * f * (3 - 2 * f)
                new[i] = tuple(pos[a][k] + va[k] * (ss[i].t - t0) + snap[k] * f for k in range(3))
        if ang[a] is not None and ang[b] is not None:
            qa, qb = _quat(*ang[a]), _quat(*ang[b])
            for i in inside:
                att[i] = _from_quat(_slerp(qa, qb, (ss[i].t - t0) / (t1 - t0)))
    for i, s in enumerate(ss):
        if new[i] != pos[i] or att[i] is not None:
            s.raw, s.raw_angles = pos[i], ang[i]
            s.x, s.y, s.z = new[i]
            s.moved = math.dist(pos[i], new[i])
            s.smooth_angles = att[i]
    _fit_received(ss, ext)


def _fit_received(ss: list[Sample], ext: list[bool]) -> None:
    """The second step of `_smooth`: each received sample to a local quadratic, within its scatter."""
    n = len(ss)
    pos = [(s.x, s.y, s.z) for s in ss]
    reach = 0.3 * SMOOTH_HALF + 0.05
    for i in range(n):
        if ext[i]:
            continue
        t = ss[i].t
        idx = [j for j in range(max(0, i - SMOOTH_HALF), min(n, i + SMOOTH_HALF + 1)) if abs(ss[j].t - t) <= reach]
        if len(idx) < 4:
            continue
        # Least squares of p = c0 + c1 dt + c2 dt^2 by the normal equations; c0 is the fit at the sample, c1 its velocity.
        m = [[0.0] * 3 for _ in range(3)]
        rhs = [[0.0] * 3 for _ in range(3)]
        for j in idx:
            d = ss[j].t - t
            pw = (1.0, d, d * d)
            for r_ in range(3):
                for c_ in range(3):
                    m[r_][c_] += pw[r_] * pw[c_]
                for k in range(3):
                    rhs[r_][k] += pw[r_] * pos[j][k]
        sol = _solve3(m, rhs)
        if sol is None:
            continue
        fit, vel = sol[0], sol[1]
        limit = max(SMOOTH_MIN, SMOOTH_SECONDS * math.sqrt(sum(v * v for v in vel)))
        d = [fit[k] - pos[i][k] for k in range(3)]
        dn = math.sqrt(sum(x * x for x in d))
        if dn < 1e-6:
            continue
        if dn > limit:
            d = [x * limit / dn for x in d]
        s = ss[i]
        if s.raw is None:
            s.raw, s.raw_angles = pos[i], _angles(s)
        s.x, s.y, s.z = pos[i][0] + d[0], pos[i][1] + d[1], pos[i][2] + d[2]
        s.moved = math.dist(s.raw, (s.x, s.y, s.z))


def _solve3(m: list[list[float]], rhs: list[list[float]]) -> list[list[float]] | None:
    """m X = rhs for a 3x3 m and three right-hand sides (Gauss-Jordan); X's rows are c0, c1, c2."""
    a = [m[r][:] + rhs[r][:] for r in range(3)]
    for c in range(3):
        piv = max(range(c, 3), key=lambda r: abs(a[r][c]))
        if abs(a[piv][c]) < 1e-12:
            return None
        a[c], a[piv] = a[piv], a[c]
        for r in range(3):
            if r != c:
                f = a[r][c] / a[c][c]
                a[r] = [x - f * y for x, y in zip(a[r], a[c])]
    return [[a[r][3 + k] / a[r][r] for k in range(3)] for r in range(3)]


def smooth(all_lives: list[Life], author: str, on: bool = True) -> dict[str, Any]:
    """
    `_smooth` on every aircraft track: marks dead reckoning everywhere, and
    with `on` moves the tracks of all units but the recording player's own
    (whose aircraft the client does not extrapolate). Returns the check: per
    group the share of dead-reckoned samples, the acceleration between
    consecutive 0.25 s samples (g) as the replay has them and as the table
    has them, and how far samples moved.
    """
    out: dict[str, Any] = {"on": on}
    groups: dict[str, dict[str, list]] = {"own": defaultdict(list), "remote": defaultdict(list)}
    for life in all_lives:
        if life.kind != "air":
            continue
        own = bool(author) and life.user_id == author
        g = groups["own" if own else "remote"]
        g["before"] += _accelerations(life.samples)
        _smooth(life, on and not own)
        g["after"] += _accelerations(life.samples)
        g["samples"].append(len(life.samples))
        g["extrapolated"].append(sum(s.extrapolated for s in life.samples))
        g["moved"] += [s.moved for s in life.samples if s.moved > 0]

    def q(v: list[float]) -> dict[str, Any]:
        v = sorted(v)
        if not v:
            return {}
        return {"p50": round(v[len(v) // 2], 2), "p90": round(v[int(len(v) * 0.9)], 2),
                "p99": round(v[int(len(v) * 0.99)], 2), "over15g": round(sum(x > 15 for x in v) / len(v), 4)}

    for name, g in groups.items():
        total = sum(g["samples"])
        if not total:
            continue
        mv = sorted(g["moved"])
        out[name] = {"samples": total, "extrapolated": sum(g["extrapolated"]),
                     "extrapolatedShare": round(sum(g["extrapolated"]) / total, 4),
                     "accelerationG": {"replay": q(g["before"]), "table": q(g["after"])},
                     "movedMetres": {"samples": len(mv), "p50": round(mv[len(mv) // 2], 2) if mv else 0,
                                     "p90": round(mv[int(len(mv) * 0.9)], 2) if mv else 0,
                                     "max": round(mv[-1], 2) if mv else 0}}
    return out


def _accelerations(ss: list[Sample]) -> list[float]:
    """|second difference| / 9.81 over consecutive samples 0.15-0.35 s apart (g)."""
    out = []
    for a, b, c in zip(ss, ss[1:], ss[2:]):
        d1, d2 = b.t - a.t, c.t - b.t
        if 0.15 < d1 < 0.35 and 0.15 < d2 < 0.35:
            acc = [((cc - bb) / d2 - (bb - aa) / d1) / ((d1 + d2) / 2)
                   for aa, bb, cc in ((a.x, b.x, c.x), (a.y, b.y, c.y), (a.z, b.z, c.z))]
            out.append(math.sqrt(sum(x * x for x in acc)) / 9.81)
    return out


def identify(r: Replay, all_lives: list[Life], table: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """
    Gives each life its pid, vehicle, player and team: from its unit entity
    where the replay has one, else from the kill and hit records (who dealt a
    kill or a hit names their uid, pid and vehicle).
    Returns how well this agrees with the replay's own other records (a self-check).
    """
    types = craft_types(r)
    seen: dict[int, list[tuple[float, int | None, str]]] = defaultdict(list)
    for k in r.kills:
        if k.get("killerUid", wrpl.NO_UID) != wrpl.NO_UID:
            seen[k["killerUid"]].append((k["t"], _pid(k.get("killerPid")), k.get("killerVehicle") or ""))
        # The kill's field 0xB ("victim pid" in community notes) is not the victim's slot: on a 2026 air battle it
        # named the victim's own slot in 2 of 66 kills, where the entity stream names it; it is not used.
    for h in r.hits:
        if h.get("uid", wrpl.NO_UID) != wrpl.NO_UID:
            seen[h["uid"]].append((h["t"], _pid(h.get("pid")), h.get("vehicle") or ""))
    by_uid: dict[int, list[Life]] = defaultdict(list)
    for life in all_lives:
        by_uid[life.uid].append(life)
        u = life.unit
        if u is not None:
            life.vehicle, life.pid, life.team = u.vehicle, u.pid, u.team
            life.figure, life.type = u.kind, u.type
    check = Counter()
    for uid, marks in seen.items():
        for t, pid, vehicle in marks:
            life = _life_at(by_uid.get(uid, []), t)
            if life is None:
                continue
            if life.unit is not None:
                # The entity stream already said; the kill and hit records check it.
                if vehicle:
                    check["recordVehicleMatchesEntity" if vehicle == life.vehicle else "recordVehicleDiffersFromEntity"] += 1
                if pid is not None and life.pid is not None:
                    check["recordPidMatchesEntity" if pid == life.pid else "recordPidDiffersFromEntity"] += 1
                continue
            if pid is not None and life.pid is None:
                life.pid = pid
            if vehicle and not life.vehicle:
                life.vehicle = vehicle
    agree = disagree = 0
    for life in all_lives:
        if not life.figure:
            life.figure = "aircraft" if life.kind == "air" else "ground"
            t = types.get(life.vehicle, "")
            if t:
                life.type = t
                if t in HELI_TYPES:
                    life.figure = "helicopter"
        if life.pid is None:
            continue
        slot = r.slots.get(life.pid, {})
        life.player = slot.get("name", "")
        life.user_id = slot.get("userId", "")
        p = table.get(life.user_id, {})
        life.player = life.player or p.get("name", "")
        if not life.team:
            team = slot.get("team", p.get("team"))
            life.team = str(team) if team is not None else ""
        if life.vehicle and p:
            if life.vehicle in p.get("vehicles", []):
                agree += 1
            else:
                disagree += 1
        if not life.vehicle and p:
            mine = [v for v, k in p.get("vehicleKinds", {}).items() if k == life.kind]
            if len(mine) == 1:
                life.vehicle = mine[0]
    return {"lifeVehicleInPlayersCrafts": agree, "lifeVehicleNotInPlayersCrafts": disagree, **dict(check)}


def end_abandoned(all_lives: list[Life]) -> dict[str, Any]:
    """
    A player drives one vehicle at a time: where a player's unit is still alive (not killed) when the same player's
    next unit (another entity, created no earlier, first seen later) appears, the first is cut there (its samples
    after that are left out, counted) - a vehicle left for another one, which the game may go on sending where it
    stands until the end. A killstreak aircraft (`*_killstreak`, an AI bomber called in by the player) flies beside
    the player's vehicle and is left out of this. Returns the counts, and what is left: `twoLiveVehicles`, pairs of
    one player's lives of different units both alive at the same moment for over a second (must be 0).
    """
    by: dict[str, list[Life]] = defaultdict(list)
    for life in all_lives:
        if life.user_id and life.unit is not None and "killstreak" not in life.vehicle:
            by[life.user_id].append(life)
    cut = dropped = 0
    for mine in by.values():
        mine.sort(key=lambda l: l.start)
        for a in mine:
            alive_to = a.died if a.died is not None else a.end
            later = [b.start for b in mine if b.unit is not a.unit and b.unit.entity.t >= a.unit.entity.t
                     and a.start + 1.0 < b.start < alive_to - 1.0]
            if later:
                keep = [q for q in a.samples if q.t <= later[0]]
                if len(keep) >= 2:
                    dropped += len(a.samples) - len(keep)
                    a.samples = keep
                    if a.died is not None and a.died > a.end:
                        a.died = None
                    cut += 1
    two = 0
    for mine in by.values():
        for i, a in enumerate(mine):
            for b in mine[i + 1:]:
                if a.unit is b.unit:
                    continue
                ea = a.died if a.died is not None else a.end
                eb = b.died if b.died is not None else b.end
                two += min(ea, eb) - max(a.start, b.start) > 1.0
    return {"livesCut": cut, "samplesLeftOut": dropped, "twoLiveVehicles": two}


def players(r: Replay) -> dict[str, dict[str, Any]]:
    """
    The results' player table by user id, with each player's vehicles and their kinds.
    A server replay's results name every player but leave their user ids empty: they
    are found by name in the slots, and the vehicles (no kinds) are the line-ups of
    the results' matchingInfo.
    """
    ui = (r.results.get("uiScriptsData") or {}).get("playersInfo") or {}
    info = {str(v.get("id")): v for v in ui.values() if isinstance(v, dict)} if isinstance(ui, dict) else {}
    matching = r.results.get("matchingInfo")
    matching = matching if isinstance(matching, dict) else {}
    by_name = {s.get("name"): str(s.get("userId", "")) for s in r.slots.values() if s.get("name") and s.get("userId")}
    rows = r.results.get("player") or []
    rows = rows if isinstance(rows, list) else [rows]
    out: dict[str, dict[str, Any]] = {}
    for p in rows:
        if not isinstance(p, dict):
            continue
        uid = str(p.get("userId") or by_name.get(p.get("name")) or "")
        if not uid:
            uid = f"name:{p.get('name', '')}" if p.get("name") else ""
        p = {**p, "userId": uid} if uid and not uid.startswith("name:") else p
        i = info.get(uid, {})
        crafts = i.get("crafts") if isinstance(i.get("crafts"), dict) else {}
        if not crafts:
            m = matching.get(uid) if isinstance(matching.get(uid), dict) else {}
            arr = m.get("crafts_info") if isinstance(m.get("crafts_info"), dict) else {}
            line = [v.get("name") for k, v in arr.items() if k.startswith("array") and isinstance(v, dict)]
            crafts = {f"{n:02d}": v for n, v in enumerate(line) if v}
        kinds = {}
        ci = i.get("crafts_info") if isinstance(i.get("crafts_info"), dict) else {}
        for v in ci.values():
            if isinstance(v, dict) and str(v.get("slot")) in crafts:
                kinds[crafts[str(v.get("slot"))]] = "air" if v.get("type") in AIR_TYPES else "ground"
        out[uid] = {**p, "vehicles": [crafts[k] for k in sorted(crafts)], "vehicleKinds": kinds,
                    "country": i.get("country"), "name": p.get("name") or i.get("name") or ""}
    for uid, i in info.items():
        if uid not in out:
            out[uid] = {"userId": uid, "name": i.get("name", ""), "team": i.get("team"), "vehicles": [],
                        "vehicleKinds": {}}
    for s in r.slots.values():  # in the battle (a slot) but not in the results
        uid = str(s.get("userId", ""))
        if uid and uid not in out:
            out[uid] = {"userId": uid, "name": s.get("name", ""), "team": s.get("team"), "vehicles": [],
                        "vehicleKinds": {}, "notInResults": True}
    return out


def _pid(v: Any) -> int | None:
    return v if isinstance(v, int) and 0 <= v < 0x7FF else None


def _life_at(candidates: list[Life], t: float) -> Life | None:
    best, gap = None, math.inf
    for life in candidates:
        if life.start - 2 <= t <= life.end + 2:
            d = 0.0 if life.start <= t <= life.end else min(abs(t - life.start), abs(t - life.end))
            if d < gap:
                best, gap = life, d
    return best


def _label(life: Life) -> str:
    """
    A player's name; an AI unit by its vehicle's name and uid ("La-7 #212"; the
    viewer shows "#<n>" as an id, not in the name), the vehicle id where the
    game's localisation is not at hand.
    """
    if life.player:
        return life.player
    if life.display:
        return f"{life.display} #{life.uid}"
    return f"uid {life.uid}"


def _at_time(life: Life | None, t: float, near: float = 0.3) -> Sample | None:
    """Like `_where`, but only between two samples of the life or within `near` seconds of one."""
    s = _where(life, t)
    if s is None or life is None:
        return None
    if s.t == t and life.samples[0].t <= t <= life.samples[-1].t:
        return s
    return s if abs(s.t - t) <= near else None


def _sample_t(s: Sample) -> float:
    return s.t


def _where(life: Life | None, t: float) -> Sample | None:
    """
    Where the life was at t: between its samples, on the line between them
    (an event row at its last sample's place would read, to the viewer, as a
    leap to the next one); after its last, that sample, if near enough.
    """
    if life is None:
        return None
    # bisect on the samples themselves: building a list of their times was O(n) for each of ~40,000 calls
    i = bisect.bisect_right(life.samples, t, key=_sample_t) - 1
    if i < 0:
        first = life.samples[0]
        return first if first.t - t <= 0.05 else None
    a = life.samples[i]
    if t - a.t > wrpl.NEAR[life.kind]:
        return None
    if i + 1 < len(life.samples) and a.t < t:
        b = life.samples[i + 1]
        f = (t - a.t) / (b.t - a.t) if b.t > a.t else 0.0
        f = max(0.0, min(1.0, f))
        return Sample(t, a.x + (b.x - a.x) * f, a.y + (b.y - a.y) * f, a.z + (b.z - a.z) * f, a.attitude, a.angles,
                      smooth_angles=a.smooth_angles)
    return a


# ---------------------------------------------------------------- the table


def _angles(s: Sample) -> tuple[float, float, float] | None:
    """
    The attitude as the replay sends it, in the table's conventions: compass
    heading, pitch (nose up positive) and roll (right wing down positive), in
    degrees. The flight model's packed heading is counted from east: compass =
    heading + 90 deg (checked against the direction of travel); its roll is
    positive with the LEFT wing down - on the recording player's own aircraft,
    which the client does not extrapolate, the packed roll is positive in left
    turns in 235 of 237 samples of a clear turn (air arcade battle) - so its
    sign is turned. A ground state's angles are already compass, pitch, roll
    (its roll's sense is not checked).
    """
    if s.attitude is not None:
        h, p, roll = wrpl._euler(s.attitude)
        return (math.degrees(h) + 90.0) % 360, math.degrees(p), -math.degrees(roll)
    if s.angles is not None and s.angles[0] is not None:
        return s.angles[0] % 360, s.angles[1] or 0.0, s.angles[2] or 0.0
    return None


def _attitude(s: Sample) -> tuple[float, ...] | None:
    """The look vector in the game's axes, then compass heading, pitch and roll (degrees; see `_angles`): the
    smoothed attitude where `_smooth` gave one."""
    a = s.smooth_angles or _angles(s)
    if a is None:
        return None
    compass, p = math.radians(a[0]), math.radians(a[1])
    cp = math.cos(p)
    return math.sin(compass) * cp, math.sin(p), math.cos(compass) * cp, a[0], a[1], a[2]


def _speeds(samples: list[Sample]) -> list[float | None]:
    """Metres per second over about two seconds around each sample (the positions' own steps are noisy)."""
    ts = [s.t for s in samples]
    out: list[float | None] = []
    for i, s in enumerate(samples):
        a = bisect.bisect_left(ts, s.t - 1.0)
        b = bisect.bisect_right(ts, s.t + 1.0) - 1
        if b <= a:
            a, b = max(0, i - 1), min(len(samples) - 1, i + 1)
        p, q = samples[a], samples[b]
        dt = q.t - p.t
        out.append(math.dist((p.x, p.y, p.z), (q.x, q.y, q.z)) / dt if 0 < dt < 30 else None)
    return out


def _track(life: Life) -> str:
    """
    One thing the viewer draws: a life. Named for its player or unit; the
    "#<hex>" suffix keeps lives apart and is not shown as part of the name.
    """
    base = life.player or life.display or f"uid {life.uid}"
    return f"{base} #{life.uid * 4096 + min(life.n, 4095):x}"


def _row(life: Life, s: Sample, event: str) -> dict[str, Any]:
    """A row of the life at sample s, with the unit's attitude there: an event row keeps the heading of the unit it
    happens to, so a track's latest row (a ship's gunfire, say) still says where the unit points."""
    row = {"time": s.t, "event": event, "track": _track(life), "player": _label(life), "userId": life.user_id,
           "team": life.team, "life": life.id, "uid": life.uid, "kind": life.figure, "type": life.type,
           "Vehicle": life.vehicle, "VehicleName": life.display, "VehicleShortName": life.vehicle_short or life.display,
           "VehicleNameKey": life.vehicle_key, "ai": not life.is_player, "isPlayer": life.is_player,
           "x": s.x, "y": s.y, "z": s.z, "mission": life.unit.mission if life.unit else ""}
    a = _attitude(s)
    if a:
        row.update(dirX=a[0], dirY=a[1], dirZ=a[2], heading=a[3], pitch=a[4], roll=a[5])
    return row


@dataclass
class Weapon:
    """A rocket, missile, bomb, torpedo or dropped load: its entity, release, launcher and flight."""

    entity: ecs.Entity
    kind: str
    release: dict[str, Any] | None
    launcher: Life | None = None
    distance: float | None = None
    track: list[tuple] = field(default_factory=list)
    #: The flight worked out from the release and the removal (`ballistic_fall`): no record of it in the replay.
    ballistic: bool = False


#: A falling bomb's drag, 1/m (acceleration -k |v| v): a terminal speed near 500 m/s. With it the bombs of the
#: naval replay dropped from the air, released over the sea, end 6 m below to 14 m above it where the replay removes them.
BOMB_DRAG = 4e-5
#: Seconds between the samples of a worked-out fall, and the longest fall worked out.
BOMB_STEP = 0.1
BOMB_LONGEST = 90.0


def ballistic_fall(rel: dict[str, Any] | None, t0: float, t1: float | None) -> list[tuple]:
    """
    A bomb's fall from its release (position and velocity) to its removal at `t1`, where the replay records
    no flight (arcade battles send no weapons-in-flight messages, and the simulator ones none for some bombs):
    gravity and drag, integrated in steps of 10 ms. Samples as the flight records' (t, x, y, z, group 1, not
    guided). None where it cannot be a free fall: no velocity or removal, longer than `BOMB_LONGEST`, or
    ending more than 150 m below the sea (a glide bomb's minutes, which the release alone does not tell).
    """
    if not rel or "vel" not in rel or t1 is None or not 0 < t1 - t0 <= BOMB_LONGEST:
        return []
    (x, y, z), (vx, vy, vz) = rel["pos"], rel["vel"]
    out = [(t0, x, y, z, 1, False)]
    h = 0.01
    n = max(1, round((t1 - t0) / h))
    h = (t1 - t0) / n
    every = max(1, round(BOMB_STEP / h))
    for i in range(1, n + 1):
        v = math.sqrt(vx * vx + vy * vy + vz * vz)
        vx -= BOMB_DRAG * v * vx * h
        vy -= (9.81 + BOMB_DRAG * v * vy) * h
        vz -= BOMB_DRAG * v * vz * h
        x, y, z = x + vx * h, y + vy * h, z + vz * h
        if i % every == 0 or i == n:
            out.append((t0 + i * h, x, y, z, 1, False))
    return out if out[-1][2] > -150 else []


def weapons(r: Replay, all_lives: list[Life]) -> list[Weapon]:
    """
    Every projectile entity, with where it was released (its component), the
    unit that released it (the nearest unit within 300 m and 1.5 s: the
    replay does not name the launcher) and its flight (the weapons-in-flight
    messages name the entity).
    """
    buckets: dict[int, list[tuple[Life, Sample]]] = defaultdict(list)
    for life in all_lives:
        for s in life.samples:
            buckets[int(s.t)].append((life, s))
    created: dict[int, list[float]] = defaultdict(list)
    for e in r.stream.entities:
        if e.template in ecs.PROJECTILES:
            created[e.eid & 0x3FFFFF].append(e.t)
    out = []
    for e in r.stream.entities:
        if e.template not in ecs.PROJECTILES:
            continue
        rel = ecs.release(e)
        idx = e.eid & 0x3FFFFF
        # The flight records name the entity's index; an index is given to the next weapon once this one is
        # gone, so its flight ends at its removal or the next creation with that index, whichever comes first.
        later = [c for c in created.get(idx, []) if c > e.t]
        end = min(e.destroyed if e.destroyed is not None else 1e12, later[0] if later else 1e12)
        track = [p for p in r.shells.get(idx, []) if e.t - 1 <= p[0] <= end + (1 if not later or end < later[0] else 0)]
        # A flight is one continuous run: a pause of more than 5 s is another weapon's records.
        for i in range(1, len(track)):
            if track[i][0] - track[i - 1][0] > 5.0:
                track = track[:i]
                break
        guided = any(p[5] for p in track)
        kind = {"rocket+arh_shell": "missile", "bomb": "bomb", "torpedo": "torpedo", "payload": "payload",
                "jettisoned": "jettisoned"}.get(e.template, "missile" if guided else "rocket")
        w = Weapon(e, kind, rel, track=track)
        if kind == "bomb" and len(track) < 2:
            fall = ballistic_fall(rel, e.t, e.destroyed)
            if fall:
                w.track, w.ballistic = fall, True
        if rel is not None:
            best = None
            for b in range(int(e.t) - 2, int(e.t) + 3):
                for life, s in buckets.get(b, ()):
                    if abs(s.t - e.t) > LAUNCHER_S:
                        continue
                    d = math.dist(rel["pos"], (s.x, s.y, s.z))
                    if d <= LAUNCHER_M and (best is None or d < best[0]):
                        best = (d, life)
            if best:
                w.distance, w.launcher = round(best[0], 1), best[1]
        out.append(w)
    return out


def rows(r: Replay, all_lives: list[Life], all_weapons: list[Weapon] | None = None,
         rpm: dict[int, tuple] | None = None, extra: list[dict[str, Any]] | None = None,
         views: dict[int, tuple[list[float], list[tuple]]] | None = None,
         parts: "damage_parts.PartOrder | None" = None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = list(extra or [])
    by_uid: dict[int, list[Life]] = defaultdict(list)
    rpm = rpm or {}
    views = views or {}
    entries = flight_entries(r)
    author = str(r.results.get("authorUserId") or "")
    cockpit = _cockpit_states(r)
    end = r.end_ms / 1000.0
    for life in all_lives:
        by_uid[life.uid].append(life)
        until = life.wreck_until()
        series = rpm.get(life.uid) if life.kind == "air" else None
        own = bool(author) and life.user_id == author
        view = views.get(life.uid)
        for s, v in zip(life.samples, _speeds(life.samples)):
            row = _row(life, s, "position")
            row["speed"] = v
            if series:
                row["rpm"] = _rpm_at(series, s.t)
            if view:
                row.update(_view_at(view, s.t))
            if 0 <= s.entry < len(entries) and entries[s.entry] is not None:
                row.update(_flight_columns(entries[s.entry], own))
            if own and life.kind == "air":
                row.update(_cockpit_columns(cockpit, s.t))
            row["alive"] = 0.0 if until is not None and life.died < s.t <= until else 1.0
            a = _attitude(s)
            if a:
                row.update(dirX=a[0], dirY=a[1], dirZ=a[2], heading=a[3], pitch=a[4], roll=a[5])
            raw = s.raw or (s.x, s.y, s.z)
            row.update(xRaw=raw[0], yRaw=raw[1], zRaw=raw[2], extrapolated=s.extrapolated, moved=s.moved)
            ra = s.raw_angles or (a[3:6] if a else None)
            if ra:
                row.update(headingRaw=ra[0], pitchRaw=ra[1], rollRaw=ra[2])
            # Ships' states have another layout after the position (their turrets are not read).
            if s.turrets and life.figure not in NO_TURRETS:
                main = s.turret or s.turrets[0]
                row.update(turretYaw=main[0], gunPitch=main[1], turretYawRaw=s.turrets[0][0],
                           gunPitchRaw=s.turrets[0][1], turrets=";".join(f"{y:.2f} {q:.2f}" for y, q in s.turrets))
            if s.aim is not None and all(math.isfinite(v) for v in s.aim[:3]):
                row.update(aimHeading=(90.0 - s.aim[0]) % 360, aimPitch=s.aim[1], aimDistance=s.aim[2])
                # Where the player looks, as a world compass heading and pitch like aimHeading / aimPitch; all four
                # floats 0: the player aims nowhere (not yet in the vehicle), no view then.
                if life.figure not in NO_TURRETS and s.aim[2] > 0:
                    row.update(viewYaw=row["aimHeading"], viewPitch=s.aim[1])
            out.append(row)
        gone = life.gone(end)
        if gone is not None:
            # The unit is gone (removed by the game, or its samples end): the viewer stops drawing it here.
            last = out[-1]
            out.append({**last, "time": gone, "event": "despawn", "speed": None})

    def at(uid: int | None, t: float) -> tuple[Life | None, Sample | None]:
        if uid is None or uid == wrpl.NO_UID:
            return None, None
        life = _life_at(by_uid.get(uid, []), t)
        return life, _at_time(life, t)

    def who(uid: Any, pid: Any, t: float) -> str:
        return _who(r, by_uid, uid, pid, t)

    for k in r.kills:
        killer, ks = at(k.get("killerUid"), k["t"])
        victim, vs = at(k.get("victimUid"), k["t"])
        names = (who(k.get("killerUid"), k.get("killerPid"), k["t"]), who(k.get("victimUid"), None, k["t"]))
        for event, life, s, other in (("kill", killer, ks, names[1]), ("death", victim, vs, names[0])):
            if s is None or life is None:
                continue
            out.append({**_row(life, s, event), "time": k["t"], "other": other, "weapon": k.get("weapon", "")})
    # Who last damaged a unit: a destroyed module names only the unit and the part.
    damage: dict[int, list[tuple[float, str, str]]] = defaultdict(list)
    for h in r.hits:
        victim, vs = at(h.get("victimUid"), h["t"])
        attacker = who(h.get("uid"), h.get("pid"), h["t"])
        if h.get("victimUid") not in (None, wrpl.NO_UID) and attacker:
            damage[h["victimUid"]].append((h["t"], attacker, h.get("vehicle", "")))
        if vs is None or victim is None:
            continue
        out.append({**_row(victim, vs, f"hit_{h['severity']}"), "time": h["t"], "other": attacker,
                    "weapon": h.get("vehicle", "")})
    for marks in damage.values():
        marks.sort()
    for m in r.part_kills:
        victim, vs = at(m.get("uid"), m["t"])
        if vs is None or victim is None:
            continue
        last = [d for d in damage.get(m.get("uid"), []) if m["t"] - PART_BY_HIT <= d[0] <= m["t"] + 0.5]
        extra = {}
        if parts and m.get("part") is not None:
            # The game's own numbering (as `hitPart`), not the vehicle's: aircraft modules read `fin`, `stab1`.
            name = parts.global_name(m["part"])
            if name:
                extra["partName"] = name
                extra["partGroup"] = damage_parts.part_group(name + "_dm")
        out.append({**_row(victim, vs, "module_destroyed"), "time": m["t"], "other": last[-1][1] if last else "",
                    "weapon": f"part {m.get('part')}", **extra})
    for w in all_weapons or []:
        name = w.kind
        s = _at_time(w.launcher, w.entity.t) if w.launcher is not None else None
        if s is not None:
            out.append({**_row(w.launcher, s, "launch"), "time": w.entity.t, "weapon": name})
        if len(w.track) < 2:
            continue
        owner = _label(w.launcher) if w.launcher else "unknown launcher"
        # The whole eid (index and generation): an index is given to one weapon after another.
        eid = w.entity.eid
        segments: list[list[Sample]] = [[]]
        for q in w.track:
            p = Sample(q[0], q[1], q[2], q[3])
            if segments[-1]:
                a = segments[-1][-1]
                d = math.dist((a.x, a.y, a.z), (p.x, p.y, p.z))
                if d > max(SLACK["weapon"], TOP_SPEED["weapon"] * (p.t - a.t)):
                    r.breaks.append({"uid": None, "eid": eid, "kind": "weapon", "time": round(p.t, 3),
                                     "from": [round(a.x), round(a.y), round(a.z)], "to": [round(p.x), round(p.y), round(p.z)],
                                     "distance": round(d), "seconds": round(p.t - a.t, 3)})
                    segments.append([])
            segments[-1].append(p)
        gone = w.entity.destroyed
        for k, pts in enumerate(segments):
            if len(pts) < 2:
                continue
            label = f"{owner} {name} #{eid * 16 + min(k, 15):x}"
            sp = _speeds(pts)
            for i, (p, v) in enumerate(zip(pts, sp)):
                last = k == len(segments) - 1 and i == len(pts) - 1
                event = "impact" if last and gone is not None and gone - p.t <= 3.0 else "position"
                row = {"time": p.t, "event": event, "track": label, "player": owner, "userId": "",
                       "team": w.launcher.team if w.launcher else "", "life": f"w{eid:x}" + (f"#{k + 1}" if k else ""),
                       "uid": None, "kind": name, "type": w.entity.template, "Vehicle": "", "x": p.x, "y": p.y,
                       "z": p.z, "xRaw": p.x, "yRaw": p.y, "zRaw": p.z, "speed": v, "alive": 1.0, "other": owner,
                       "ai": (not w.launcher.is_player) if w.launcher else None,
                       "isPlayer": w.launcher.is_player if w.launcher else None}
                if w.ballistic:
                    row["extrapolated"] = True
                nxt = pts[i + 1] if i + 1 < len(pts) else pts[i - 1]
                d = (nxt.x - p.x, nxt.y - p.y, nxt.z - p.z) if i + 1 < len(pts) else (p.x - nxt.x, p.y - nxt.y, p.z - nxt.z)
                n = math.sqrt(sum(c * c for c in d))
                if n > 0:
                    row.update(dirX=d[0] / n, dirY=d[1] / n, dirZ=d[2] / n,
                               heading=math.degrees(math.atan2(d[0], d[2])) % 360,
                               pitch=math.degrees(math.asin(max(-1.0, min(1.0, d[1] / n)))))
                out.append(row)
    out += _effects(r)
    match = match_name(r.header)
    diff = difficulty(r.header)
    game = battle_mode(r)["gameMode"]
    for row in out:
        row["match"] = match
        row["difficulty"] = diff
        row["gameMode"] = game
    out.sort(key=lambda row: row["time"])
    return out


#: A destroyed module is put down to the last hit on its unit no more than this long (s) before it.
PART_BY_HIT = 5.0


def _flight_columns(x: tuple, own: bool) -> dict[str, Any]:
    """
    An aircraft sample's columns from its flight entry (see `flight_entries`):
    the velocity it was sent with and its engines; on the recording player's
    own aircraft also its controls, throttle and rounds left. For other
    aircraft the entry's control bytes and rounds are refreshed only now and
    then (a median of 4 and 1 changes an aircraft in an hour's battle; their
    rounds fall within 3 s of 41 of 134 hits they score) and stay in the flight
    sidecar; their engine fields change with the engine (start, afterburner,
    loss) and are used. The sensor columns (`_sensor_columns`) are every
    aircraft's own, sent with each entry.
    """
    v, nib, eng, ammo = x[0], x[1], x[2], x[3]
    state, burn, cond = _engine(eng)
    out = {"vx": v[0], "vy": v[1], "vz": v[2], "engine": state, "afterburner": burn, "engineCondition": cond}
    if len(x) > 6 and x[6]:
        out.update(x[6])
    if own and nib:
        out.update(elevator=(nib[1] - 8) / 7, aileron=(nib[2] - 8) / 7, rudder=(nib[3] - 8) / 7, throttle=nib[11] / 15,
                   ammo=" ".join(map(str, ammo)))
    return out


#: Instruments the recording player's rows take from the cockpit (0xD04A), besides `AUTHOR_COLUMNS`: the throttle
#: of its first engine (1.1 is war emergency power or afterburner, which the flight entry's fifteenths do not show).
_COCKPIT_THROTTLE = 240


def _cockpit_states(r: Replay) -> tuple[list[float], list[dict[int, float]]]:
    """The recording player's instruments as they stood after each 0xD04A message (a simulator cockpit sends only
    the values that changed), for the instruments the table takes."""
    keep = set(AUTHOR_COLUMNS.values()) | {_COCKPIT_THROTTLE}
    times: list[float] = []
    states: list[dict[int, float]] = []
    now: dict[int, float] = {}
    for t, d in r.cockpit:
        changed = {k: v for k, v in d.items() if k in keep}
        if changed or not states:
            now = {**now, **changed}
            times.append(t)
            states.append(now)
    return times, states


def _cockpit_columns(cockpit: tuple[list[float], list[dict[int, float]]], t: float) -> dict[str, Any]:
    """The recording player's instruments at t: the last message at most 0.2 s after it (a tick's message comes
    about 0.1 s before its flight packet)."""
    times, states = cockpit
    i = bisect.bisect_right(times, t + 0.2) - 1
    if i < 0:
        return {}
    d = states[i]
    out = {col: d.get(k) for col, k in AUTHOR_COLUMNS.items() if k in d}
    if _COCKPIT_THROTTLE in d:
        out["throttle"] = d[_COCKPIT_THROTTLE]
    return out


def _who(r: Replay, by_uid: dict[int, list[Life]], uid: Any, pid: Any, t: float) -> str:
    """Who a record names: the life of its uid at that moment, else the player of its slot, else 'uid <n>'."""
    life = _life_at(by_uid.get(uid, []), t) if uid not in (None, wrpl.NO_UID) else None
    if life:
        return _label(life)
    pid = _pid(pid)
    # 0 is also what units no player drives get; only another pid names someone.
    if pid and r.slots.get(pid, {}).get("name"):
        return r.slots[pid]["name"]
    return _uid_label(uid)


#: A burst whose shell came down steeper than this (its direction's height) is an artillery battery's.
_STEEP = -0.55


def burst_effect(kind: str, down: float | None) -> str:
    """
    What burst (column `effect`), from an explosion's effect number (`type`, four bytes, the lowest first) and how
    its shell came down (its direction's height): `autocannon` a 12.7 to 40 mm round, `shell` a high-explosive shell,
    `heat` a shaped charge, `artillery` a battery's shell, `artillery_ranging` one of the four smoke shells five
    seconds apart that open its fire; '' a number not known.

    The game numbers its effects anew now and then (by one from one version to the next): measured on 43 battles of
    November and December 2026 by following each burst's direction back to the unit that stood on that line and the
    guns that unit has (see docs/table.md).
    """
    try:
        n = int.from_bytes(bytes.fromhex(kind), "little")
    except ValueError:
        return ""
    steep = down is not None and down < _STEEP
    if 550 <= n <= 552:
        return "autocannon"
    if 395 <= n <= 397:
        return "artillery" if steep else "autocannon"
    if n == 8:
        return "artillery_ranging" if steep else "autocannon"
    if n == 9:
        return "shell"
    return "heat" if 813 <= n <= 816 else ""


#: How far off a shell's line (radians) the unit that fired it may stand.
_LINE = 0.02


def burst_calibres(data: list[dict[str, Any]], arms: "arsenal.Arsenal | None") -> dict[str, int]:
    """
    The calibre of what burst (`calibre` on `explosion` rows): the unit that stood on the shell's line when it was
    fired, where only one calibre of its guns can burst that way. No unit on the line, or more calibres: left empty.
    """
    import numpy as np

    done = {"bursts": 0, "onALine": 0, "calibre": 0}
    bursts = [x for x in data if x.get("event") == "explosion" and x.get("effect") in ("autocannon", "shell", "heat")
              and x.get("dirX") is not None]
    done["bursts"] = len(bursts)
    if not bursts or not arms:
        return done
    lives: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for x in data:
        if x.get("event") == "position" and x.get("Vehicle") and x.get("life"):
            lives[str(x["life"])].append(x)
    tracks = [(np.array([x["time"] for x in v], float), np.array([[x["x"], x["y"], x["z"]] for x in v], float),
               str(v[0]["Vehicle"])) for v in lives.values() if len(v) > 1]

    def calibres(vehicle: str, effect: str) -> set[float]:
        out = set()
        for g in arms.guns(vehicle):
            if g.kind != "gun":
                continue
            for kind, mm in g.shells.values():
                mm = mm or g.calibre
                heat = "heat" in kind.lower()
                if mm and kind in arsenal.EXPLOSIVE and heat == (effect == "heat") and (mm <= 40) == (effect == "autocannon"):
                    out.add(mm)
        return out

    known: dict[tuple[str, str], set[float]] = {}
    for b in bursts:
        p = np.array([b["x"], b["y"], b["z"]], float)
        way = np.array([b["dirX"], b["dirY"], b["dirZ"]], float)
        t = b["time"] - 0.3  # the shell's flight, about
        best, vehicle = _LINE, ""
        for times, at, name in tracks:
            if times[0] - 1 > t or times[-1] + 3 < t:
                continue
            i = min(max(int(np.searchsorted(times, t)), 1), len(times) - 1)
            f = min(1.0, max(0.0, (t - times[i - 1]) / max(1e-6, times[i] - times[i - 1])))
            q = at[i - 1] + (at[i] - at[i - 1]) * f
            q[1] += 1.5
            line = p - q
            far = float(np.linalg.norm(line))
            if far < 4:
                continue
            off = math.acos(max(-1.0, min(1.0, float(line @ way) / far)))
            if off < best:
                best, vehicle = off, name
        if not vehicle:
            continue
        done["onALine"] += 1
        key = (vehicle, b["effect"])
        if key not in known:
            known[key] = calibres(*key)
        if len(known[key]) == 1:
            b["calibre"] = next(iter(known[key]))
            done["calibre"] += 1
    return done


def _effects(r: Replay) -> list[dict[str, Any]]:
    """
    Explosions (0xD08E) and flak bursts (0xD01F) as rows of their own, event
    `explosion` / `flak`, at their position, kind `effect`, no track (each is a
    moment, not a thing that moves); an explosion's direction where it has one.
    `type` is the message's kind field (hex); `effect` what burst (`burst_effect`).
    """
    out = []
    for event, items in (("explosion", r.explosions), ("flak", r.flak)):
        for e in items:
            x, y, z = e["pos"]
            row = {"time": e["t"], "event": event, "track": "", "player": "", "kind": "effect", "type": e.get("kind", ""),
                   "x": x, "y": y, "z": z, "xRaw": x, "yRaw": y, "zRaw": z, "alive": 1.0}
            d = e.get("dir")
            n = math.sqrt(sum(c * c for c in d)) if d else 0.0
            if n > 0.5:
                row.update(dirX=d[0] / n, dirY=d[1] / n, dirZ=d[2] / n)
            row["effect"] = "flak" if event == "flak" else burst_effect(e.get("kind", ""), row.get("dirY"))
            out.append(row)
    return out


def _uid_label(uid: Any) -> str:
    return "" if uid in (None, wrpl.NO_UID) else f"uid {uid}"


def table(data: list[dict[str, Any]]):
    import numpy as np
    import pyarrow as pa

    # Rows are sparse (a few dozen of the 222 columns each): walk each row's own keys once and fill every column
    # where it has a value, instead of asking every row for every column (that was 14 s of a battle's 45).
    n = len(data)
    present: dict[str, tuple[list[int], list[Any]]] = {name: ([], []) for name, _ in COLUMNS}
    for i, row in enumerate(data):
        for k, v in row.items():
            if v is not None:
                slot = present.get(k)
                if slot is not None:
                    slot[0].append(i)
                    slot[1].append(v)
    arrays, fields = [], []
    for name, kind in COLUMNS:
        idx, vals = present[name]
        if kind == "str":
            strs = [""] * n
            for i, v in zip(idx, vals):
                strs[i] = str(v)
            arr = pa.array(strs, type=pa.string()).dictionary_encode()
            fields.append(pa.field(name, pa.dictionary(pa.int32(), pa.string())))
        elif kind == "bool":
            bools: list[bool | None] = [None] * n
            for i, v in zip(idx, vals):
                bools[i] = bool(v)
            arr = pa.array(bools, type=pa.bool_())
            fields.append(pa.field(name, pa.bool_()))
        elif kind == "i16":
            mask = np.ones(n, dtype=bool)
            ints = np.zeros(n, dtype=np.int16)
            if idx:
                where = np.array(idx, dtype=np.intp)
                ints[where] = np.array(vals, dtype=np.int16)
                mask[where] = False
            arr = pa.array(ints, mask=mask)
            fields.append(pa.field(name, pa.int16()))
        else:
            t = pa.float64() if kind == "f64" else pa.float32()
            floats = np.full(n, np.nan, dtype=float)
            if idx:
                floats[np.array(idx, dtype=np.intp)] = np.array(vals, dtype=float)
            arr = pa.array(floats, type=t, from_pandas=True)
            fields.append(pa.field(name, t))
        arrays.append(arr)
    schema = pa.schema(fields, metadata={"heat3d": json.dumps(HINTS)})
    return pa.Table.from_arrays(arrays, schema=schema)


# ---------------------------------------------------------------- messages to units


@dataclass
class UnitMessage:
    """One message to a unit (see wrpl.read_mpi), with the entity it was sent to."""

    t: float
    mid: int
    entity: ecs.Entity | None
    body: bytes

    @property
    def uid(self) -> int | None:
        return self.entity.uid if self.entity is not None else None


def unit_messages(r: Replay) -> list[UnitMessage]:
    """
    Every message to a unit with its entity: the one whose eid (index and
    generation) is the message's ext UID and that was created by then (the
    last such; an index and generation can come again after the entity is
    gone).
    """
    made: dict[tuple[int, int], list[ecs.Entity]] = defaultdict(list)
    for e in r.stream.entities:
        made[(e.eid & 0x3FFFFF, e.eid >> 22)].append(e)
    out = []
    for t, ext, mid, body in r.unit_msgs:
        cands = made.get(wrpl.entity_of(ext), [])
        e = None
        for c in cands:
            if c.t - 1.0 <= t:
                e = c
        out.append(UnitMessage(t, mid, e, body))
    return out


#: Messages to units that become event rows at the unit: message id -> event.
UNIT_EVENTS = {
    0xF04B: "dead",          # OnUnitDead: every kill record's victim has one within 2 s (97 of 97, air arcade)
    0xF050: "bailout",       # UnitBailoutResponse
    0xF033: "repair",        # UnitRepair: the whole unit made new; every unit gets one as it spawns (SPAWN_RESET), so
                             # on the ground it is no repair at all; an aircraft's later ones are on an airfield
    0xF054: "rearm",         # UnitRearm
    0xF0BD: "bullet_rearm",  # UnitBulletRearm
    0xD046: "reload",        # UnitReloadGun
    0xF01B: "fire_start",    # a gun opens fire, a burst (each is followed by 0xF01C); not a vehicle on fire
    0xF01C: "fire_stop",     # GmDoStopFire: the burst ends (vehicle fires: fire_on, fire_off, see fire_rows)
    0xF0B1: "gun_shot",      # UnitSingleShot: a gun's single shot (heavy AA and artillery)
    0xF0A0: "gun_shot",      # GmDoSingleShotUnreliable
}


#: Unit kinds whose 0xF0E9 hit point is in their own frame, in cm (checked on aircraft and ships).
IN_FRAME_KINDS = {"aircraft", "helicopter", "ship", "boat"}
#: Ground units: their point is a signed 16-bit fraction of a range in m that depends on the replay's game version
#: (`ground_range`), and taken only within GROUND_REACH m of the unit's origin each way. Fitted against the vehicles'
#: own damage-model parts (each hit names the part it struck): on six sample ground battles of game version 101421
#: (1,729 hits on 104 vehicle models) the points lie on the named part's surface, a median 1 mm off at 50 m; at 48
#: or 51.2 m the median is 4-7 cm, at 44 or 54 m 11-15 cm. Replays of older versions (101404) use 20 m: read at 50 m
#: none of their points lies within 0.5 m of the part hit, at 20 m nearly all do.
GROUND_KINDS = {"tank", "apc", "spaa", "truck"}
#: The range before game version 101421, ...
GROUND_RANGE = 20.0
#: ... and from the versions named here on (step 50/32768 m, 1.5 mm).
GROUND_RANGE_SINCE = ((101421, 50.0),)
GROUND_REACH = 6.0


def ground_range(version: int) -> float:
    """The range in m of a ground unit's 16-bit hit point, for a replay of game `version`."""
    rng = GROUND_RANGE
    for since, metres in GROUND_RANGE_SINCE:
        if version >= since:
            rng = metres
    return rng


def _basis(s: Sample) -> tuple[tuple[float, ...], tuple[float, ...], tuple[float, ...]] | None:
    """A unit's forward, up and right axes in the game's axes, by the sample's attitude (None without one)."""
    a = s.smooth_angles or _angles(s)
    if a is None:
        return None
    h, p, rl = (math.radians(v) for v in a)
    fwd = (math.sin(h) * math.cos(p), math.sin(p), math.cos(h) * math.cos(p))
    right0 = (math.cos(h), 0.0, -math.sin(h))
    up0 = (-math.sin(h) * math.sin(p), math.cos(p), -math.cos(h) * math.sin(p))
    c, sn = math.cos(rl), math.sin(rl)
    right = tuple(right0[k] * c - up0[k] * sn for k in range(3))
    up = tuple(up0[k] * c + right0[k] * sn for k in range(3))
    return fwd, up, right


def _in_hull(s: Sample, heading: float, pitch: float) -> tuple[float, float] | None:
    """A world direction (compass heading, pitch; degrees) in the unit's own frame: its yaw (clockwise seen from
    above positive, 0 straight ahead) and pitch (up positive) relative to the hull, as `turretYaw` and `gunPitch`."""
    b = _basis(s)
    if b is None:
        return None
    h, p = math.radians(heading), math.radians(pitch)
    d = (math.sin(h) * math.cos(p), math.sin(p), math.cos(h) * math.cos(p))
    f, u, rt = (sum(a[k] * d[k] for k in range(3)) for a in b)
    return round(math.degrees(math.atan2(rt, f)), 3), round(math.degrees(math.asin(max(-1.0, min(1.0, u)))), 3)


def _rotate(s: Sample, local: tuple[float, float, float]) -> tuple[float, float, float] | None:
    """A point in a unit's own frame (x forward, y up, z right; m) in the game's axes, by the sample's attitude."""
    b = _basis(s)
    if b is None:
        return None
    fwd, up, right = b
    return tuple(s_ + fwd[k] * local[0] + up[k] * local[1] + right[k] * local[2]
                 for k, s_ in enumerate((s.x, s.y, s.z)))


def _unrotate(s: Sample, v: tuple[float, float, float]) -> tuple[float, float, float] | None:
    """A direction in the game's axes in a unit's own frame (x forward, y up, z right), by the sample's attitude."""
    b = _basis(s)
    if b is None:
        return None
    return tuple(sum(axis[k] * v[k] for k in range(3)) for axis in b)


#: A hit's outcome by rank, for the hit a list of damaged parts (0xF13A, no key) belongs to: of the hits on the unit
#: within DAMAGED_WINDOW s, the one that did most.
OUTCOME_RANK = {"kill": 4, "critical": 3, "penetration": 2, "nonpenetration": 1, "splash": 0, "": 0}
DAMAGED_WINDOW = 0.05
#: A unit's first UnitRepair within so many s of its creation is its spawn, not a repair (39 battles: 2,091 of 2,095 on
#: tanks, 580 of 605 on aircraft, a median 0 s after it).
SPAWN_RESET = 60.0


def _part_names(parts: "damage_parts.PartOrder | None", vehicle: str, ids: list[int]) -> list[str]:
    """A vehicle's parts by their numbers in its own list; '#<number>' where the install does not tell."""
    return [(parts.name(vehicle, i) if parts else "") or f"#{i}" for i in ids]


def _damage_columns(names: list[str], ids: list[int], flags: list[int | None]) -> dict[str, Any]:
    groups = [damage_parts.part_group(n) for n in names]
    out: dict[str, Any] = {"damagedPartIds": ",".join(str(i) for i in ids), "damagedParts": ",".join(names),
                           "damagedGroups": ",".join(sorted({g for g in groups if g})),
                           "crewDamaged": groups.count("crew"), "ammoDamaged": groups.count("ammo")}
    if any(flags):
        out["damagedFlags"] = ",".join("" if f is None else str(f) for f in flags)
    return out


def unit_rows(r: Replay, msgs: list[UnitMessage], all_lives: list[Life],
              arms: "arsenal.Arsenal | None" = None,
              parts: "damage_parts.PartOrder | None" = None,
              launched: dict[int, list[float]] | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """
    Rows from the messages to units, and their check:

    * `shot`: one row per projectile that hit a unit (0xF0E9), at the
      shooter's position at the moment of the hit, `targetX/Y/Z` the hit point
      (the unit hit, moved by the hit point in its own frame), the direction
      towards it, `other` the unit hit. Hits only: a shot that missed is not
      in a client replay.
    * `gun_shot`, `fire_start`, `fire_stop` of AA guns and artillery, and
      `dead`, `bailout`, `repair`, `rearm`, `bullet_rearm`, `reload` at the unit
      (`UNIT_EVENTS`); a static gun without a track at the place its entity
      was created.
    """
    by_uid: dict[int, list[Life]] = defaultdict(list)
    for life in all_lives:
        by_uid[life.uid].append(life)

    def where(uid: int | None, t: float) -> tuple[Life | None, Sample | None]:
        if uid is None:
            return None, None
        life = _life_at(by_uid.get(uid, []), t)
        return life, _at_time(life, t, near=1.0) if life else None

    def static(e: ecs.Entity | None) -> tuple[float, float, float] | None:
        tm = e.comps.get("transform") if e is not None else None
        return tuple(tm["pos"]) if isinstance(tm, dict) and tm.get("pos") else None

    entity_by_uid: dict[int, list[ecs.Entity]] = defaultdict(list)
    for e in r.stream.entities:
        if e.uid is not None:
            entity_by_uid[e.uid].append(e)

    def entity_at(uid: int, t: float) -> ecs.Entity | None:
        best = None
        for e in entity_by_uid.get(uid, []):
            if e.t - 1.0 <= t:
                best = e
        return best

    ground_rng = ground_range(int(r.header.get("version") or 0))
    out: list[dict[str, Any]] = []
    check: Counter = Counter()
    # What each hit did: the 0xF144 sent to the unit with it (within 5 ms; the nearest not yet taken).
    on_hit: dict[int, list[list[Any]]] = defaultdict(list)
    for m in msgs:
        if m.mid == 0xF144 and m.uid is not None:
            d = wrpl.read_unit_on_hit(m.body)
            if d is not None:
                on_hit[m.uid].append([m.t, d["flags"], False])
    # Each hit, for its ammunition (below): (victim, shooter, time, shell signature, row, burst).
    shells: list[tuple[int, int, float, str, dict[str, Any], bool]] = []
    bursts = set()
    # The messages about a hit that name it by its key (wrpl.hit_key): the projectile's last step (0xF15F) and
    # what came after the hit (0xF117, 0xF13C); the parts a hit damaged (0xF13A, no key) by unit and moment.
    states: dict[str, dict[str, Any]] = {}
    after: dict[str, list[tuple[float, int, dict[str, Any]]]] = defaultdict(list)
    damaged: dict[tuple[int, float], list[tuple[float, int, int | None, UnitMessage]]] = defaultdict(list)
    for m in msgs:
        if m.mid == 0xF133:
            d = wrpl.read_unit_explosion(m.body)
            if d is not None and d["number"] is not None:
                bursts.add((d["shooter"], d["number"]))
        elif m.mid == 0xF15F:
            d = wrpl.decode_unit_message(m.mid, m.body)
            if d and d["key"]:
                states.setdefault(d["key"], d)
                check["shellStates"] += 1
        elif m.mid in (0xF117, 0xF13C):
            d = wrpl.decode_unit_message(m.mid, m.body)
            if not d or not d.get("key"):
                continue
            after[d["key"]].append((m.t, m.mid, d))
            check["afterHit"] += 1
            life, s = where(m.uid, m.t)
            if s is None:
                check["afterHitWithoutPlace"] += 1
                continue
            row = {**_row(life, s, "after_hit"), "time": m.t, "hitKey": d["key"],
                   "afterHitMessage": f"{m.mid:04X}", "afterHitValue": d.get("value")}
            if m.mid == 0xF117:
                row["afterHitFlags"] = d.get("n")
            else:
                row.update(afterHitFlags=d.get("flags"), afterHitCount=d.get("n"))
            out.append(row)
        elif m.mid == 0xF13A and m.uid is not None:
            d = wrpl.read_part_damaged(m.body)
            if d is not None:
                damaged[(m.uid, round(m.t, 4))].append((m.t, d["part"], d["flag"], m))
                check["partsDamaged"] += 1
    hit_rows: dict[int, list[dict[str, Any]]] = defaultdict(list)
    repaired: set[int] = set()  # units (their entities) whose first UnitRepair was seen
    for m in msgs:
        if m.mid == 0xF0E9:
            try:
                hit = wrpl.read_hit_effect(m.body)
            except (wrpl.FormatError, EOFError, IndexError, struct.error):
                check["hitEffectsNotRead"] += 1
                continue
            if hit is None or m.uid is None:
                check["hitEffectsNotRead"] += 1
                continue
            check["projectileHits"] += 1
            victim, vs = where(m.uid, m.t)
            shooter, ss = where(hit["shooter"], m.t)
            target = None
            # An aircraft's and a ship's hit point is in the unit's own frame, whatever part it names (ships'
            # points lie inside their hulls, 95% within 41 m along, 9 m up, 4.6 m across a destroyer).
            # A ground unit's is not in centimetres (as read it lay 25-40 m off a 7 m tank) but a 16-bit fraction of
            # the game version's range (`ground_range`; 83% of 6,077 tank hits lie on the side facing a shooter 30 m or
            # more away): taken where it lies on the hull (within 6 m each way), else the unit's centre.
            local = hit["local"]
            kind = victim.figure if victim is not None else ""
            if kind in GROUND_KINDS:
                local = tuple(c * 100 * ground_rng / 32768 for c in local)
            in_frame = kind in IN_FRAME_KINDS or (kind in GROUND_KINDS and max(abs(c) for c in local) <= GROUND_REACH)
            if vs is not None:
                target = (_rotate(vs, local) if in_frame else None) or (vs.x, vs.y, vs.z)
            if ss is None:
                pos = static(entity_at(hit["shooter"], m.t))
                if pos is None:
                    check["shotWithoutShooterPlace"] += 1
                    continue
                row = {"time": m.t, "event": "shot", "track": "", "player": _uid_label(hit["shooter"]),
                       "uid": hit["shooter"], "kind": "effect", "x": pos[0], "y": pos[1], "z": pos[2]}
            else:
                row = {**_row(shooter, ss, "shot"), "time": m.t}
                pos = (ss.x, ss.y, ss.z)
            row["other"] = _label(victim) if victim else _uid_label(m.uid)
            if victim is not None:
                row.update(otherVehicle=victim.vehicle, otherLife=victim.id)
            row["hitPart"] = hit["part"]
            row["hitFlag"] = hit["part"] >> 8
            pname = parts.global_name(hit["partNumber"]) if parts else ""
            if pname:
                row["hitPartName"] = pname
                if pname in parts.install_index:
                    row["hitPartNumber"] = parts.install_index[pname]
            key = hit.get("key") or ""
            if key:
                row["hitKey"] = key
                st = states.get(key)
                if st is not None:
                    check["shotsWithShellState"] += 1
                    row.update(shellSpeed=st["speed"], shellValue=st["value"],
                               shellPointX=st["point"][0], shellPointY=st["point"][1], shellPointZ=st["point"][2],
                               shellDirX=st["dir"][0], shellDirY=st["dir"][1], shellDirZ=st["dir"][2],
                               shellLocalX=st["localPoint"][0], shellLocalY=st["localPoint"][1],
                               shellLocalZ=st["localPoint"][2], shellLocalDirX=st["localDir"][0],
                               shellLocalDirY=st["localDir"][1], shellLocalDirZ=st["localDir"][2])
                first = next((a for a in after.get(key, []) if a[1] == 0xF117 and abs(a[0] - m.t) <= DAMAGED_WINDOW), None)
                if first is not None:
                    row.update(afterHitFlags=first[2].get("n"), afterHitValue=first[2].get("value"))
                    check["shotsWithAfterHit"] += 1
            if m.uid is not None:
                hit_rows[m.uid].append(row)
            best = None
            for rec in on_hit.get(m.uid, []):
                if not rec[2] and abs(rec[0] - m.t) <= 0.005 and rec[1] & wrpl.HIT_DIRECT \
                        and (best is None or abs(rec[0] - m.t) < abs(best[0] - m.t)):
                    best = rec
            if best is not None:
                best[2] = True
                row["hitFlags"] = best[1]
                row["hitOutcome"] = wrpl.hit_outcome(best[1])
                check[f"outcome_{row['hitOutcome']}"] += 1
            if hit.get("shell"):
                row["hitShell"] = hit["shell"]
            shells.append((m.uid, hit["shooter"], m.t, hit.get("shell") or "", row, (hit["shooter"], hit["number"]) in bursts))
            if target is not None:
                d = [target[k] - pos[k] for k in range(3)]
                n = math.sqrt(sum(c * c for c in d))
                row.update(targetX=target[0], targetY=target[1], targetZ=target[2])
                if n > 0:
                    row.update(dirX=d[0] / n, dirY=d[1] / n, dirZ=d[2] / n)
                check["shotsWithTarget"] += 1
                # The hit on the victim itself: the point in its own frame as sent, and the way the shot came,
                # turned into that frame by the victim's attitude then.
                if vs is not None and in_frame:
                    loc = local
                    row.update(hitLocalX=loc[0], hitLocalY=loc[1], hitLocalZ=loc[2])
                    check["shotsWithLocalPoint"] += 1
                    ld = _unrotate(vs, (d[0] / n, d[1] / n, d[2] / n)) if n > 0 else None
                    if ld is not None:
                        row.update(hitDirX=ld[0], hitDirY=ld[1], hitDirZ=ld[2])
            out.append(row)
        elif m.mid in UNIT_EVENTS:
            event = UNIT_EVENTS[m.mid]
            if event == "repair" and m.entity is not None and id(m.entity) not in repaired:
                repaired.add(id(m.entity))
                if m.t - m.entity.t <= SPAWN_RESET:
                    check["spawnResets"] += 1
                    continue
            check[event] += 1
            life, s = where(m.uid, m.t)
            if s is not None:
                out.append({**_row(life, s, event), "time": m.t})
                continue
            pos = static(m.entity)
            if pos is None:
                check[f"{event}WithoutPlace"] += 1
                continue
            out.append({"time": m.t, "event": event, "track": "", "uid": m.uid, "kind": "effect",
                        "player": f"{m.entity.class_name.rpartition('/')[2]} #{m.uid}" if m.uid is not None else "",
                        "Vehicle": m.entity.class_name.rpartition("/")[2], "ai": True, "isPlayer": False,
                        "x": pos[0], "y": pos[1], "z": pos[2]})
    # The parts each hit damaged (0xF13A): on the hit on that unit at that moment that did most, else a row of its own.
    taken: dict[int, tuple[list[int], list[str], list[int | None]]] = {}
    for (uid, _), items in sorted(damaged.items(), key=lambda kv: kv[0][1]):
        t = items[0][0]
        ids = [i for _, i, _, _ in items]
        flags = [f for _, _, f, _ in items]
        life, s = where(uid, t)
        e = items[0][3].entity
        vehicle = life.vehicle if life is not None else (e.class_name.rpartition("/")[2] if e is not None else "")
        names = _part_names(parts, vehicle, ids)
        check["partsNamed"] += sum(1 for n in names if not n.startswith("#"))
        best = None
        for row in hit_rows.get(uid, []):
            dt = abs(row["time"] - t)
            if dt <= DAMAGED_WINDOW:
                rank = (OUTCOME_RANK.get(row.get("hitOutcome") or "", 0), -dt)
                if best is None or rank > best[0]:
                    best = (rank, row)
        if best is not None:
            row = best[1]
            prev = taken.get(id(row))
            if prev is not None:
                ids, names, flags = prev[0] + ids, prev[1] + names, prev[2] + flags
            taken[id(row)] = (ids, names, flags)
            row.update(_damage_columns(names, ids, flags))
            check["damageListsOnHits"] += 1
        elif s is not None:
            out.append({**_row(life, s, "parts_damaged"), "time": t, **_damage_columns(names, ids, flags)})
            check["damageListsOwnRow"] += 1
        else:
            check["damageListsWithoutPlace"] += 1
    followed, module_rows, check["partHealth"] = _part_health(msgs, hit_rows, where, parts, taken)
    out += module_rows
    _destroyed_on_hits(r, hit_rows, {uid for uid, _ in damaged} | followed, parts, check)
    check["ammunition"] = _shot_ammo(r, msgs, shells, arms, launched)
    return out, dict(check)


def _part_health(msgs: list[UnitMessage], hit_rows: dict[int, list[dict[str, Any]]], where,
                 parts: "damage_parts.PartOrder | None",
                 taken: dict[int, tuple[list[int], list[str], list[int | None]]]) -> tuple[set[int], list[dict[str, Any]], dict[str, int]]:
    """
    The health of the units' parts (0xF09A, part_health.py): the uids that have it, a `module` row at the unit for
    each part damaged, knocked out or working again (`partName`, `moduleState`, `partHealth` 0..1; plates left out),
    and on the hits what each did to every part: `damagedParts` with, in the same order, the per cent left in
    `damagedHealth`. A followed unit's hit that hurt no part says so (`damagedFrom` health and no parts).
    """
    check: Counter = Counter()
    units: dict[int, ecs.Entity] = {}
    uids: dict[int, int] = {}

    def messages():
        for m in msgs:
            if m.mid == part_health.MESSAGE and m.entity is not None and m.uid is not None:
                units[id(m.entity)], uids[id(m.entity)] = m.entity, m.uid
                yield id(m.entity), m.t, m.body

    histories = part_health.histories(messages(), check)
    out: list[dict[str, Any]] = []
    followed: dict[int, list[tuple[float, float]]] = defaultdict(list)
    lost: dict[int, tuple[dict[str, Any], dict[int, tuple[str, float]]]] = {}
    for key, history in histories.items():
        uid, vehicle = uids[key], units[key].class_name.rpartition("/")[2]
        names = parts.parts(vehicle) if parts else []
        if len(names) > len(history[0].hp):
            check["listTooLong"] += 1
            names = []
        if names:
            followed[uid].append((history[0].t, history[-1].t))
        for c in part_health.changes(history):
            name = names[c.part] if c.part < len(names) else ""
            if not name:
                check["notNamed"] += 1
                continue
            group = damage_parts.part_group(name)
            plate = part_health.is_plate(name, group)
            by = None
            if c.state != "repaired":
                for row in hit_rows.get(uid, []):
                    dt = abs(row["time"] - c.t)
                    if dt <= DAMAGED_WINDOW:
                        rank = (OUTCOME_RANK.get(row.get("hitOutcome") or "", 0), -dt)
                        if by is None or rank > by[0]:
                            by = (rank, row)
            if by is not None and not plate:
                lost.setdefault(id(by[1]), (by[1], {}))[1][c.part] = (name, c.health)
            check[f"plates_{c.state}" if plate else c.state] += 1
            if plate:
                continue
            life, s = where(uid, c.t)
            if s is None:
                check["withoutPlace"] += 1
                continue
            row = {**_row(life, s, "module"), "time": c.t, "partName": name, "partGroup": group,
                   "moduleState": c.state, "partHealth": round(c.health, 4)}
            if by is not None:
                row.update({k: by[1][k] for k in ("hitKey",) if by[1].get(k)}, other=by[1].get("player") or "")
            out.append(row)
    for row, hurt in lost.values():
        ids, names, flags = taken.get(id(row), ([], [], []))
        ids, names, flags = list(ids), list(names), list(flags)
        for i, (name, _) in sorted(hurt.items()):
            if i not in ids:
                ids.append(i)
                names.append(name)
                flags.append(None)
        row.update(_damage_columns(names, ids, flags), damagedFrom="health",
                   damagedHealth=",".join(f"{100 * hurt[i][1]:.0f}" if i in hurt else "" for i in ids))
        check["hits"] += 1
    for uid, spans in followed.items():
        for row in hit_rows.get(uid, []):
            if row.get("damagedParts") is None and any(a <= row["time"] <= b + 1.0 for a, b in spans):
                row["damagedFrom"] = "health"
                check["hitsWithoutDamage"] += 1
    return set(followed), out, dict(check)


def _destroyed_on_hits(r: Replay, hit_rows: dict[int, list[dict[str, Any]]], with_lists: set[int],
                       parts: "damage_parts.PartOrder | None", check: Counter) -> None:
    """
    The modules each hit destroyed (0xF118, `r.part_kills`; the game's part numbering): on the hit on that unit at
    that moment that did most (within DAMAGED_WINDOW), as `destroyedParts` (names, '#<number>' where not known). A
    unit that gets no lists of damaged parts (0xF13A: aircraft get none) has them as its `damagedParts` too
    (`damagedFrom` "destroyed"; `damagedPartIds` then the game's numbers), so its crew, engines, fuel tanks and
    airframe show the same way.
    """
    groups: dict[tuple[int, float], list[int]] = defaultdict(list)
    for m in r.part_kills:
        if m.get("uid") is not None and m.get("part") is not None and m["part"] != 0xFFFF:
            groups[(m["uid"], m["t"])].append(m["part"])
    taken: dict[int, tuple[dict[str, Any], list[int], list[str], int]] = {}
    for (uid, t), nums in sorted(groups.items(), key=lambda kv: kv[0][1]):
        best = None
        for row in hit_rows.get(uid, []):
            dt = abs(row["time"] - t)
            if dt <= DAMAGED_WINDOW:
                rank = (OUTCOME_RANK.get(row.get("hitOutcome") or "", 0), -dt)
                if best is None or rank > best[0]:
                    best = (rank, row)
        if best is None:
            check["destroyedWithoutHit"] += len(nums)
            continue
        names = [(parts.global_name(n) if parts else "") for n in nums]
        row = best[1]
        prev = taken.get(id(row))
        if prev is not None:
            nums, names = prev[1] + nums, prev[2] + names
        taken[id(row)] = (row, nums, names, uid)
        check["destroyedOnHits"] += 1
    for row, nums, names, uid in taken.values():
        row["destroyedParts"] = ",".join(n or f"#{i}" for n, i in zip(names, nums))
        if row.get("damagedParts") is None and uid not in with_lists:
            row.update(_damage_columns([f"{n}_dm" if n else f"#{i}" for n, i in zip(names, nums)], nums,
                                       [None] * len(nums)), damagedFrom="destroyed")
            check["destroyedAsDamaged"] += 1


#: A weapon or ammunition id's calibre: "120mm_ke_w" 120, "12_7mm_..." 12.7.
_CALIBRE = re.compile(r"(?:^|[^0-9_])(\d+)(?:_(\d+))?mm", re.I)


def calibre_of(ident: str) -> float | None:
    """The calibre an id names, mm, or None."""
    m = _CALIBRE.search(ident or "")
    return float(f"{m.group(1)}.{m.group(2) or 0}") if m else None


#: How long after a hit its weapon may report its next round loaded (a manual loader's reload is 6-8 s, some
#: guns' more), and how steady that delay must be over a group of hits (median absolute deviation, s).
RELOAD_MAX, RELOAD_STEADY = 20.0, 1.0


def shots_fired(msgs: list[UnitMessage]) -> dict[int, list[tuple[float, int, int]]]:
    """
    Every round loaded after a shot that 0xF0BD (UnitBulletRearm) reports,
    per shooter uid: (time, weapon index, ammunition slot). 0xF0BD carries
    three fields: the weapon's index in the vehicle's weapon list (see
    arsenal.py), the slot of the ammunition loaded and that slot's rounds
    left (u32). The server sends it when a count changes: one lower than the
    slot's last is a round taken from the stowage after a shot (on the ground
    test battle a manual loader's comes a steady 7.6 s after each of its
    hits, an autocannon's 0.1 s after); a higher one is a resupply or a new
    life. Machine guns (`user_machinegun`) are not counted by it.
    """
    last: dict[tuple[int, int, int], int] = {}
    out: dict[int, list[tuple[float, int, int]]] = defaultdict(list)
    for m in msgs:
        if m.mid != 0xF0BD or m.uid is None:
            continue
        f = wrpl.id_field_map(m.body)
        if not all(k in f and f[k][1] for k in (1, 2, 3)):
            continue
        key = (m.uid, f[1][1][0], f[2][1][0])
        n = int.from_bytes(f[3][1][:4], "little")
        if key in last and n < last[key]:
            out[m.uid].append((m.t, key[1], key[2]))
        last[key] = n
    return out


#: How sure a hit's ammunition is (`ammoConfidence`) by where its name came from (`ammoSource`): `recorded` the kill
#: it made names it; `slot` a kill by the same loaded slot (0xF0BD) names it; `speed` its own impact speed
#: (`shellSpeed`) fits that shell alone among the weapon's (`speed_match`); `slot-speed` the hits of its slot that
#: have a speed fit it; `candidate` the weapon has one shell of what the hit did (burst or not); `speed-calibre`
#: several shells fit its speed and share a calibre (and the type where they share it); `calibre` only the
#: calibre is known (the weapon's or, for a machine gun, by its hits' signature), the type only as kinetic or
#: explosive (`default`).
AMMO_CONFIDENCE = {"recorded": 1.0, "slot": 0.9, "speed": 0.85, "slot-speed": 0.75, "candidate": 0.6,
                   "speed-calibre": 0.6, "calibre": 0.4, "default": 0.4}
#: A shell fits a hit's speed when the drag model (arsenal.impact_speed) puts it within SPEED_FIT of the speed, and
#: the next-best shell is at least SPEED_MARGIN further off (fractions of the speed).
SPEED_FIT, SPEED_MARGIN = 0.03, 0.01


def _distance(row: dict[str, Any]) -> float:
    """From the shooter's place to the hit (m), 0 when the hit has no point."""
    if row.get("targetX") is None:
        return 0.0
    return math.dist((row["x"], row["y"], row["z"]), (row["targetX"], row["targetY"], row["targetZ"]))


def speed_match(guns: list["arsenal.Gun"], speed: float,
                distance: float) -> tuple[str, float, float | None, str] | None:
    """
    What a hit's impact speed (`speed`, m/s, after `distance` m) says of its shell among those `guns` can fire:
    (name, relative error observed / expected - 1, calibre mm, type). The name is that of the one shell within
    SPEED_FIT whose next-best is SPEED_MARGIN further off, else '' with the calibre and type all shells within
    SPEED_FIT share (None and '' where they differ); None when no shell fits.
    """
    fits = []
    for g in guns:
        for name, props in g.props.items():
            v = arsenal.impact_speed(props, distance)
            if v:
                fits.append((abs(speed / v - 1), name, speed / v - 1, g.shells[name][1] or g.calibre,
                             g.shells[name][0]))
    fits.sort(key=lambda f: f[0])
    if not fits or fits[0][0] > SPEED_FIT:
        return None
    near = [f for f in fits if f[0] <= SPEED_FIT]
    best = fits[0]
    rival = next((f for f in fits[1:] if f[1] != best[1]), None)
    if rival is None or rival[0] - best[0] >= SPEED_MARGIN:
        return best[1], round(best[2], 4), best[3], best[4]
    cals = {f[3] for f in near}
    types = {f[4] for f in near}
    return "", round(best[2], 4), (cals.pop() if len(cals) == 1 else None), (types.pop() if len(types) == 1 else "")


def _shell_of(guns: list["arsenal.Gun"], name: str) -> tuple[str, float | None] | None:
    for g in guns:
        if name in g.shells:
            return g.shells[name]
    return None


#: How long a rocket, missile, bomb or torpedo may fly from its launch to its hit (s): a burst hit by an aircraft or
#: ship that launched none in that time before is its guns'.
LAUNCH_WINDOW = 120.0


def _signature_calibres(options: dict[tuple[str, str], set[float]]) -> dict[str, float]:
    """The one calibre each hit signature can be: the same on every vehicle that fires it, and not one another
    signature already took on that vehicle (`options`: (vehicle, signature) -> the calibres it can be there)."""
    options = {k: set(v) for k, v in options.items()}
    cals: dict[str, float] = {}
    for _ in range(3):
        for sig in {s for _, s in options}:
            common = set.intersection(*[c for (v, s), c in options.items() if s == sig])
            if len(common) == 1:
                cals[sig] = next(iter(common))
        for (veh, sig), c in options.items():
            if sig not in cals:
                left = c - {cals[s] for v, s in options if v == veh and s in cals}
                if len(left) == 1:
                    options[(veh, sig)] = left
    return cals


def _belts(hits: list[tuple[int, int, float, str, dict[str, Any], bool]], arms: "arsenal.Arsenal") -> dict[str, int]:
    """
    `ammoBelt`: the belt a shooter's gun fired (an aircraft's guns, machine guns: belt-fed), where its kills name
    rounds (`ammoSource` recorded) that only one of the belts its guns of that calibre can load holds all of
    ('default' the gun's own belt); every hit of that shooter's vehicle with that calibre gets it.
    """
    seen: dict[tuple[int, str, float], set[str]] = defaultdict(set)
    for _, shooter, _, _, row, _ in hits:
        if row.get("ammoSource") == "recorded" and row.get("calibre") and row.get("ammoName"):
            seen[(shooter, row.get("Vehicle") or "", row["calibre"])].add(row["ammoName"])
    belt: dict[tuple[int, str, float], str] = {}
    for (shooter, veh, cal), names in seen.items():
        fed = arms.unit_kind(veh) == "aircraft"
        fits = {(g.blk, b) for g in arms.guns(veh) if g.kind == "gun" and g.calibre == cal and (fed or g.machine_gun)
                for b, rounds in g.belts.items() if names <= set(rounds)}
        if len({b for _, b in fits}) == 1:
            belt[(shooter, veh, cal)] = next(iter(fits))[1] or "default"
    n: Counter = Counter()
    for _, shooter, _, _, row, _ in hits:
        b = belt.get((shooter, row.get("Vehicle") or "", row.get("calibre")))
        if b:
            row["ammoBelt"] = b
            n["hitsWithBelt"] += 1
    n["beltsNamed"] = len(belt)
    return dict(n)


def _shot_ammo(r: Replay, msgs: list[UnitMessage], hits: list[tuple[int, int, float, str, dict[str, Any], bool]],
               arms: "arsenal.Arsenal | None", launched: dict[int, list[float]] | None = None) -> dict[str, Any]:
    """
    Each hit's weapon and ammunition (`calibre`, `ammoType`, `ammoName`,
    `ammoSlot`), as far as the replay and the install tell:

    * The weapon: a shooter's hits are grouped by vehicle, shell signature
      (`hitShell`) and whether the hit burst (an explosion 0xF133 with the
      hit's number: an explosive shell). A group is a weapon's when that
      weapon reports its next round loaded (0xF0BD, see `shots_fired`) within
      `RELOAD_MAX` after at least half its hits, at a steady delay (its
      reload, within `RELOAD_STEADY`). A group without one is a weapon 0xF0BD
      does not count: a machine gun.
    * The slot (`ammoSlot` "weapon/slot"): the one the weapon last loaded
      before the hit (else the one it loads next).
    * The name: a slot is the ammunition a kill by it names (`125mm_3bm46`,
      the killer's last hit on the victim) when the calibres agree, for that
      shooter's slot only (the player chose what each slot holds); its type
      and calibre from the weapon blk (see arsenal.py).
    * Else the calibre is the weapon's or, for a machine gun, the one calibre
      among the vehicle's machine guns that the signature can be: the same on
      every vehicle that fires it, and not one another signature already took
      on that vehicle. The type is then `explosive` for a hit that burst, else
      `kinetic`.
    * Aircraft and ships: a hit's signature among all their guns' calibres (an
      aircraft's cannons are no machine guns, and its signatures are not the
      ground's); a burst hit by one that launched no rocket, missile, bomb or
      torpedo in the `LAUNCH_WINDOW` before is its guns' that fire bursting
      rounds, named when they share a calibre. The belt its kills name
      (`_belts`).
    """
    arms = arms or arsenal.Arsenal()
    launched = launched or {}
    speed_named: set[tuple[int, str, int, int]] = set()
    fired = shots_fired(msgs)
    loads: dict[tuple[int, int], list[tuple[float, int]]] = defaultdict(list)
    for uid, v in fired.items():
        for t, w, slot in v:
            loads[(uid, w)].append((t, slot))
    groups: dict[tuple, list[int]] = defaultdict(list)
    for i, (_, shooter, t, sig, row, burst) in enumerate(hits):
        groups[(shooter, row.get("Vehicle") or "", sig, burst)].append(i)
    slot_of: dict[int, tuple[int, int]] = {}
    for (shooter, _, _, _), idx in groups.items():
        best = None
        for (uid, w), seq in loads.items():
            if uid != shooter:
                continue
            ts = [x[0] for x in seq]
            delays = []
            for i in idx:
                j = bisect.bisect_right(ts, hits[i][2])
                if j < len(ts) and ts[j] - hits[i][2] <= RELOAD_MAX:
                    delays.append(ts[j] - hits[i][2])
            if not delays or len(delays) * 2 < len(idx):
                continue
            med = sorted(delays)[len(delays) // 2]
            mad = sorted(abs(d - med) for d in delays)[len(delays) // 2]
            if mad <= RELOAD_STEADY and (best is None or len(delays) > best[0]):
                best = (len(delays), w, ts, seq)
        if best is None:
            continue
        _, w, ts, seq = best
        for i in idx:
            j = bisect.bisect_right(ts, hits[i][2])
            slot_of[i] = (w, seq[j - 1][1] if j > 0 else seq[0][1])
    # Kills name their slot's ammunition.
    by_victim: dict[int, list[int]] = defaultdict(list)
    for i, h in enumerate(hits):
        by_victim[h[0]].append(i)
    named: dict[tuple[int, str, int, int], str] = {}
    recorded: dict[int, str] = {}  # the killing hit: the ammunition its kill names
    kills_checked = kills_agree = 0
    for k in r.kills:
        killer = (k.get("killerUid") or 0) & wrpl.NO_UID
        last = None
        for i in by_victim.get(k.get("victimUid"), []):
            if hits[i][1] == killer and hits[i][2] <= k["t"] + 0.05 and (last is None or hits[i][2] >= hits[last][2]):
                last = i
        if last is not None and k.get("weapon") and last not in slot_of:
            veh = hits[last][4].get("Vehicle") or ""
            if _shell_of(arms.guns(veh), str(k["weapon"]).lower()) is not None:
                recorded[last] = str(k["weapon"]).lower()
        if last is None or last not in slot_of or not k.get("weapon"):
            continue
        veh = hits[last][4].get("Vehicle") or ""
        guns = arms.guns(veh)
        w = slot_of[last][0]
        cal = calibre_of(k["weapon"])
        agree = True
        if cal is not None and w < len(guns) and guns[w].calibre:
            kills_checked += 1
            agree = abs(guns[w].calibre - cal) < 1
            kills_agree += agree
        if agree:
            named.setdefault((killer, veh, *slot_of[last]), str(k["weapon"]).lower())
            recorded[last] = str(k["weapon"]).lower()
    # The projectile's speed at the hit (0xF15F, `shellSpeed`) against each shell the weapon can fire: a slot that
    # no kill names is named by its hits' speeds when they agree.
    by_speed: dict[int, tuple[str, float]] = {}
    for i, (_, shooter, _, _, row, burst) in enumerate(hits):
        if row.get("shellSpeed") is None:
            continue
        veh = row.get("Vehicle") or ""
        guns = arms.guns(veh)
        if i in slot_of:
            w = slot_of[i][0]
            pool = [guns[w]] if w < len(guns) else []
        else:
            pool = guns
        got = speed_match(pool, row["shellSpeed"], _distance(row))
        if got is not None:
            by_speed[i] = got
    speed_slots: dict[tuple[int, str, int, int], Counter] = defaultdict(Counter)
    for i, (name, *_) in by_speed.items():
        if i in slot_of and name:
            speed_slots[(hits[i][1], hits[i][4].get("Vehicle") or "", *slot_of[i])][name] += 1
    for key, votes in speed_slots.items():
        name, n = votes.most_common(1)[0]
        if key not in named and n * 2 > sum(votes.values()):
            named[key] = name
            speed_named.add(key)
    # Machine guns: the calibre each signature can be on each vehicle.
    # A signature whose hits came mostly from guns 0xF0BD counts is a gun's (its hits without a slot: the vehicle's
    # main gun, below), not a machine gun's.
    by_sig = Counter(h[3] for h in hits)
    gun_sigs = {s for s, n in Counter(hits[i][3] for i in slot_of).items() if s and n * 2 >= by_sig[s]}
    options: dict[tuple[str, str], set[float]] = {}
    other_options: dict[tuple[str, str], set[float]] = {}  # aircraft's and ships': all their guns
    for (shooter, veh, sig, burst), idx in groups.items():
        if sig and sig not in gun_sigs and not burst and idx[0] not in slot_of:
            if arms.unit_kind(veh) in ("aircraft", "ship"):
                cals = {g.calibre for g in arms.guns(veh) if g.fires_bullets}
                if cals:
                    other_options[(veh, sig)] = cals
                continue
            cals = {g.calibre for g in arms.guns(veh) if g.machine_gun and g.calibre}
            if cals:
                options[(veh, sig)] = cals
    mg_cals: dict[str, float | None] = dict(_signature_calibres(options))
    other_cals = _signature_calibres(other_options)
    for (veh, sig), c in other_options.items():
        # Where the ground's machine guns tell a signature's calibre and the unit has a gun of it, that one.
        if mg_cals.get(sig) in c:
            other_cals.setdefault(sig, mg_cals[sig])

    def recorded_fits(i: int) -> bool:
        """An aircraft's or ship's kill names the round that made it, but its last hit may be another gun's: the
        named round's weapon must fit the hit (a launched weapon's hit bursts; a gun's the calibre of its
        signature)."""
        veh, sig, burst = hits[i][4].get("Vehicle") or "", hits[i][3], hits[i][5]
        if arms.unit_kind(veh) not in ("aircraft", "ship"):
            return True
        g = next((g for g in arms.guns(veh) if recorded[i] in g.shells), None)
        if g is None:
            return False
        if g.kind != "gun":
            return burst
        known = other_cals.get(sig) if sig else None
        return known is None or g.calibre is None or abs(known - g.calibre) < 1

    def guns_only(shooter: int, t: float) -> bool:
        ts = launched.get(shooter, [])
        j = bisect.bisect_right(ts, t)
        return not (j > 0 and t - ts[j - 1] <= LAUNCH_WINDOW)

    check: Counter = Counter()
    for i, (_, shooter, _, sig, row, burst) in enumerate(hits):
        veh = row.get("Vehicle") or ""
        guns = arms.guns(veh)
        kind, name, cal, source = ("explosive" if burst else "kinetic"), "", None, "default"
        pool: list[arsenal.Gun] = []
        if i in slot_of:
            w, slot = slot_of[i]
            row["ammoSlot"] = f"{w}/{slot}"
            gun = guns[w] if w < len(guns) else None
            pool = [gun] if gun else []
            cal = gun.calibre if gun else None
            check["hitsWithShot"] += 1
            if (shooter, veh, w, slot) in named:
                name = named[(shooter, veh, w, slot)]
                source = "slot-speed" if (shooter, veh, w, slot) in speed_named else "slot"
        elif arms.unit_kind(veh) in ("aircraft", "ship") and i not in slot_of:
            if burst and guns_only(shooter, hits[i][2]):
                pool = [g for g in guns if g.fires_bullets and g.explosive]
                cals = {g.calibre for g in pool}
                cal = cals.pop() if len(cals) == 1 else None
                check["hitsBurstByGuns"] += 1
            elif not burst and sig in other_cals and other_cals[sig] in {g.calibre for g in guns if g.fires_bullets}:
                cal = other_cals[sig]
                pool = [g for g in guns if g.fires_bullets and g.calibre == cal]
                check["hitsBySignature"] += 1
            elif not burst and len({g.calibre for g in guns if g.fires_bullets}) == 1:
                # Not a burst: its one calibre of guns (an aircraft with only 12.7 mm guns).
                pool = [g for g in guns if g.fires_bullets]
                cal = pool[0].calibre
                check["hitsByOnlyCalibre"] += 1
        elif sig in mg_cals and not burst:
            cal = mg_cals[sig]
            check["hitsByMachineGun"] += 1
        elif burst or sig in gun_sigs:
            main = next((g for g in guns if not g.machine_gun and g.calibre and g.kind == "gun"), None) or next(
                (g for g in guns if g.kind == "rocket" and g.calibre), None)
            pool = [main] if main else []
            cal = main.calibre if main else None
            check["hitsByMainGun"] += 1
        if i in recorded and recorded_fits(i):
            name, source = recorded[i], "recorded"
        elif i in by_speed and by_speed[i][0] and (not name or source == "slot-speed"):
            name, source = by_speed[i][0], "speed"
        elif i in by_speed and not name and by_speed[i][2]:
            # Several shells fit the speed: their calibre (and type) where they share it.
            cal, source = by_speed[i][2], "speed-calibre"
            if by_speed[i][3]:
                kind = by_speed[i][3]
        elif not name and pool:
            # The one shell of the weapon that fits what the hit did (burst or not).
            fits = [n for g in pool for n, sh in g.shells.items() if (sh[0] in arsenal.EXPLOSIVE) == burst
                    and sh[0] not in ("smoke", "practice")]
            if len(set(fits)) == 1:
                name, source = fits[0], "candidate"
        shell = _shell_of(guns, name) if name else None
        if shell is not None:
            kind = shell[0] or kind
            cal = shell[1] or cal
        elif name:
            cal = calibre_of(name) or cal
        row["ammoType"] = kind
        row["ammoSource"] = source if (name or cal) else ""
        row["ammoConfidence"] = AMMO_CONFIDENCE[source] if (name or source == "speed-calibre") else (
            AMMO_CONFIDENCE["calibre"] if cal else None)
        if i in by_speed:
            row["ammoSpeedError"] = by_speed[i][1]
        if name:
            row["ammoName"] = name
            check["hitsWithAmmoName"] += 1
            check[f"source_{source}"] += 1
        if cal:
            row["calibre"] = cal
            check["hitsWithCalibre"] += 1
        check[f"type_{kind}"] += 1
    check.update(_belts(hits, arms))
    return {"hits": len(hits), "roundsLoaded": sum(len(v) for v in fired.values()), **dict(check),
            "slotsNamedByKills": len(named) - len(speed_named), "slotsNamedBySpeed": len(speed_named),
            "hitsNamedBySpeed": len(by_speed), "killsWeaponCalibreChecked": kills_checked,
            "killsWeaponCalibreAgree": kills_agree, "machineGunSignatures": {s: c for s, c in sorted(mg_cals.items())},
            "otherSignatures": {s: c for s, c in sorted(other_cals.items())},
            "install": bool(arms), "hitsWithShell": sum(1 for h in hits if h[3]),
            "hitsThatBurst": sum(1 for h in hits if h[5])}


#: The hash naming the entity event (0x20, the class that carries a hashed event: LEB128 bit count, the hash, its
#: bits) that lists a vehicle's fires as they are: one bit, the number of 32-bit words that follow (8 bits), then
#: three words per fire: two u16 that name it (the second a damage-model node), a u32 its kind, a u32 (-1 until the
#: fire burns). The server sends the list whenever it changes, to every client: a fire starts when it appears and
#: ends when it is gone; the list empties on its own, after the crew or an extinguisher put it out, or burns on
#: after the vehicle died. Read on tanks and ships (the server replay and the naval battle); aircraft have none.
FIRES_EVENT = bytes.fromhex("0a519c58")


def _fire_lists(r: Replay) -> tuple[list[tuple[float, int, list[tuple[int, int, int]]]], int, int]:
    """Every fires list (time, entity, fires as (first id, node, kind)), how many lists, how many did not read."""
    width, _ = ecs.message_classes(r.stream.messages)
    head = ((width or 6) + (1 if (width or 6) & 7 else 0) + 7) // 8
    out, seen, bad = [], 0, 0
    for t, eid, rest in r.stream.messages:
        if rest[head + 1 : head + 8].find(FIRES_EVENT) < 0:
            continue
        seen += 1
        try:
            n, at = wrpl._uleb(rest, head)
            if rest[at : at + 4] != FIRES_EVENT or n < 41 or len(rest) < at + (n + 7) // 8:
                raise wrpl.FormatError("not a fires list")
            b = wrpl.Bits(rest[at + 4 :])
            b.flag()
            words = b.bits(8)
            if words % 3 or 9 + words * 32 > n - 32:
                raise wrpl.FormatError("a fires list of odd length")
            fires = []
            for _ in range(words // 3):
                first, node, kind = b.u16(), b.u16(), b.u32()
                b.u32()
                fires.append((first, node, kind))
            out.append((t, eid, fires))
        except (wrpl.FormatError, EOFError, IndexError):
            bad += 1
    return out, seen, bad


def _fire_place(r: Replay, eid: int, t: float, first: int, node: int, kind: int) -> tuple[float, float, float] | None:
    """
    Where a fire burns on its vehicle (x forward, y up, z right; m): the
    entity message that starts it (33 bytes: the two ids, a u16, the kind,
    -1, the hit that lit it, the point as three floats with z to the left),
    sent within a second of the list that holds it. Only fires lit by a hit
    have one.
    """
    key = struct.pack("<HH", first, node)
    for tm, e, rest in r.stream.messages:
        if e != eid or not (t - 1.0 <= tm <= t + 1.5) or len(rest) != 33 or rest[1:5] != key:
            continue
        if struct.unpack_from("<I", rest, 7)[0] != kind:
            continue
        x, y, z = struct.unpack_from("<fff", rest, 21)
        if all(math.isfinite(v) and abs(v) < 40 for v in (x, y, z)):
            return x, y, -z
    return None


#: Replays from this game version on number the game's parts as the install read here does (checked: every fire of
#: the 101421 check battles names the same part both ways; on 101404 the numbers above about 860 are 6 to 32
#: places lower). Used for a replay with too few fires to tell (`numbering_matches`).
NUMBERING_SINCE = 101421


def numbering_matches(fires_check: dict[str, Any], version: int) -> dict[str, Any]:
    """Whether a replay numbers the game's part list as the install does: by its fires where it has three or more
    named both ways (90% must agree), else by its game version (NUMBERING_SINCE)."""
    agree, disagree = fires_check.get("partNamesAgree", 0), fires_check.get("partNamesDisagree", 0)
    if agree + disagree >= 3:
        ok, by = agree >= 0.9 * (agree + disagree), "fires"
    else:
        ok, by = version >= NUMBERING_SINCE, "version"
    return {"matches": ok, "by": by, "firesAgree": agree, "firesDisagree": disagree, "replayVersion": version}


#: An older numbering table (damage_parts.OLDER_NUMBERING) is taken by the fires when this share of them agree:
#: lower than for an archive, since its vehicles' own lists are the install's (some changed since).
TABLE_AGREE = 0.8


def _fire_keys(r: Replay, all_lives: list[Life], lists) -> list[tuple[str, int, int]]:
    """Each fire of the fires lists once, as (vehicle, its number in the vehicle's list, its game part number)."""
    by_uid: dict[int, list[Life]] = defaultdict(list)
    for life in all_lives:
        by_uid[life.uid].append(life)
    ents = {e.eid: e for e in r.stream.entities}
    seen: set[tuple[int, int, int]] = set()
    out = []
    for t, eid, fires in lists:
        for first, node, _ in fires:
            if (eid, first, node) in seen:
                continue
            seen.add((eid, first, node))
            e = ents.get(eid)
            lives_ = by_uid.get(e.uid, []) if e is not None and e.uid is not None else []
            life = _life_at(lives_, t) or max((x for x in lives_ if x.samples and x.start <= t), key=lambda x: x.start,
                                               default=None)
            vehicle = life.vehicle if life is not None else (e.class_name.rpartition("/")[2] if e is not None else "")
            out.append((vehicle, first, node))
    return out


def _fires_agree(keys: list[tuple[str, int, int]], parts: "damage_parts.PartOrder") -> tuple[int, int]:
    agree = disagree = 0
    for vehicle, first, node in keys:
        own, game = parts.name(vehicle, first), parts.global_name(node)
        if own and game:
            agree += own == game + "_dm"
            disagree += own != game + "_dm"
    return agree, disagree


def choose_numbering(r: Replay, all_lives: list[Life], lists, parts: "damage_parts.PartOrder",
                     game: str | Path | None = None) -> tuple["damage_parts.PartOrder", dict[str, Any]]:
    """
    The part lists that name this replay's parts, and how they were found (`selfCheck.damageParts.gameNumbering`):
    the install's where the fires name their parts alike both ways (90%, `numbering_matches`); else a kept archive
    of an older game version whose lists they agree with (90%, damage_parts.kept_archives); else the install's
    vehicle lists with the older numbering of the replay's game version (damage_parts.OLDER_NUMBERING, TABLE_AGREE).
    A replay with fewer than three such fires goes by its game version: the install's from NUMBERING_SINCE on, else
    that version's kept archive, else its table. `matches` stays whether the replay numbers parts as the install
    does (`hitPart` as the install's list), `named` says whether the game's names were written and `numbering` by
    which lists ("install", "archive <version>", "table <game version>").
    """
    version = int(r.header.get("version") or 0)
    keys = _fire_keys(r, all_lives, lists) if parts else []
    agree, disagree = _fires_agree(keys, parts) if parts else (0, 0)
    info = numbering_matches({"partNamesAgree": agree, "partNamesDisagree": disagree}, version)
    info.update(named=bool(parts) and info["matches"], numbering="install" if info["matches"] else "")
    if info["matches"] or not parts:
        return parts, info
    from .vromfs import Vromfs

    root = install.find_game(game)
    here = damage_parts.archive_version(Path(root) / "aces.vromfs.bin") if root else ""
    older = damage_parts.OLDER_NUMBERING.get(version)
    more = (*parts._more, *((parts.kept_path,) if parts.kept_path else ()))
    archives = damage_parts.kept_archives(root)
    picks: list[tuple[str, "damage_parts.PartOrder", float]] = []
    for ver, path in archives.items():
        if ver != here:
            try:
                picks.append((f"archive {ver}", damage_parts.PartOrder(Vromfs(path), parts.res_root, None, more), 0.9))
            except (OSError, ValueError, KeyError):
                continue
    if older is not None:
        base = parts if older["base"] == here else None
        if base is None and older["base"] in archives:
            try:
                base = damage_parts.PartOrder(Vromfs(archives[older["base"]]))
            except (OSError, ValueError, KeyError):
                base = None
        if base is not None:
            shift = (older["runs"], older["length"])
            picks.append((f"table {version}", parts.with_numbering(base.global_list(), shift), TABLE_AGREE))
    tried: dict[str, list[int]] = {}
    info["tried"] = tried
    for label, po, need in picks:
        a, d = _fires_agree(keys, po)
        tried[label] = [a, d]
        if a + d >= 3 and a >= need * (a + d):
            info.update(named=True, numbering=label, by="fires", firesAgree=a, firesDisagree=d)
            return po, info
    if agree + disagree < 3 and older is not None:
        for label, po, _ in picks:
            if label in (f"archive {older['archive']}", f"table {version}"):
                info.update(named=True, numbering=label, by="version")
                return po, info
    parts.global_ok = False
    return parts, info


def fire_rows(r: Replay, all_lives: list[Life],
              parts: "damage_parts.PartOrder | None" = None, lists=None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """
    `fire_on` and `fire_off` rows: a fire on a vehicle (see FIRES_EVENT),
    at the vehicle, with `fireId` (its two ids), `fireKind` and, when the
    message that lit it says, `fireLocalX/Y/Z` (in the vehicle's frame). A
    fire still burning when its entity is gone or the replay ends gets its
    `fire_off` then.
    """
    lists, seen, bad = lists or _fire_lists(r)
    check: Counter = Counter(lists=seen, listsNotRead=bad)
    by_uid: dict[int, list[Life]] = defaultdict(list)
    for life in all_lives:
        by_uid[life.uid].append(life)
    ents = {e.eid: e for e in r.stream.entities}
    end = r.end_ms / 1000.0
    out: list[dict[str, Any]] = []
    burning: dict[int, dict[tuple[int, int], dict[str, Any]]] = defaultdict(dict)

    def life_of(eid: int, t: float) -> Life | None:
        e = ents.get(eid)
        lives_ = by_uid.get(e.uid, []) if e is not None and e.uid is not None else []
        # A wreck burns on after its track's last sample: that life.
        return _life_at(lives_, t) or max((x for x in lives_ if x.samples and x.start <= t), key=lambda x: x.start,
                                          default=None)

    def row(eid: int, t: float, event: str, fire: dict[str, Any]) -> None:
        life = life_of(eid, t)
        s = _where(life, t) if life is not None else None
        if s is None and life is not None and life.samples and t >= life.samples[-1].t:
            s = life.samples[-1]
        if event == "fire_on" and life is not None and life.died is not None and t > life.died + 0.5:
            check["litAfterDeath"] += 1
        if event == "fire_off" and life is not None and life.died is not None and t > life.died + 0.5:
            check["burnedAfterDeath"] += 1
        if s is None:
            check[f"{event}WithoutPlace"] += 1
            return
        out.append({**_row(life, s, event), "time": t, **fire})

    def close(eid: int, t: float, key: tuple[int, int]) -> None:
        fire = burning[eid].pop(key)
        row(eid, t, "fire_off", {k: v for k, v in fire.items() if k in ("fireId", "fireKind", "firePart", "fireNode")})
        check["fireSeconds"] += t - fire["_t"]

    for t, eid, fires in lists:
        now = {(a, b): kind for a, b, kind in fires}
        for key in [k for k in burning[eid] if k not in now]:
            close(eid, t, key)
        for key, kind in now.items():
            if key in burning[eid]:
                continue
            fire: dict[str, Any] = {"fireId": f"{key[0]}:{key[1]}", "fireKind": kind, "_t": t}
            if parts:
                e = ents.get(eid)
                life = life_of(eid, t)
                vehicle = life.vehicle if life is not None else (e.class_name.rpartition("/")[2] if e is not None else "")
                own, node = parts.name(vehicle, key[0]), parts.global_name(key[1])
                if own:
                    fire["firePart"] = own
                if node:
                    fire["fireNode"] = node
                if own and node:
                    check["partNamesAgree" if own == node + "_dm" else "partNamesDisagree"] += 1
            place = _fire_place(r, eid, t, key[0], key[1], kind)
            if place is not None:
                fire.update(fireLocalX=place[0], fireLocalY=place[1], fireLocalZ=place[2])
                check["firesWithPlace"] += 1
            burning[eid][key] = fire
            check["fires"] += 1
            check[f"kind{kind}"] += 1
            row(eid, t, "fire_on", {k: v for k, v in fire.items() if k != "_t"})
    # The list of a vehicle that died is not sent again: its fires end with its wreck (the track's last sample),
    # else with its entity, else with the replay.
    for eid in list(burning):
        e = ents.get(eid)
        for key in list(burning[eid]):
            life = life_of(eid, burning[eid][key]["_t"])
            if life is not None and life.died is not None and life.samples:
                t, why = max(life.samples[-1].t, burning[eid][key]["_t"]), "endedWithWreck"
            elif e is not None and e.destroyed is not None:
                t, why = e.destroyed, "endedWithEntity"
            else:
                t, why = end, "burningAtEnd"
            check[why] += 1
            close(eid, t, key)
    check["fireSeconds"] = round(check["fireSeconds"], 1)
    return out, dict(check)


#: Figures whose ground states are not read for turrets: ships and boats send another layout after the position
#: (on the naval battle the tank layout fits some of their states by length, and the "main gun" then points
#: 63 degrees (median) away from their shots).
NO_TURRETS = {"ship", "boat", "structure", "train"}
#: The camera's rows: one at most this often (s); every message stays in the messages sidecar.
CAMERA_STEP = 0.1


def _qrot(q: list[float], v: tuple[float, float, float]) -> tuple[float, float, float]:
    """v turned by the quaternion q = (x, y, z, w)."""
    x, y, z, w = q
    d = x * v[0] + y * v[1] + z * v[2]
    uu = x * x + y * y + z * z
    c = (y * v[2] - z * v[1], z * v[0] - x * v[2], x * v[1] - y * v[0])
    return tuple(2 * d * u + (w * w - uu) * vv + 2 * w * cc for u, vv, cc in zip((x, y, z), v, c))


def _look(fwd: tuple[float, ...], up: tuple[float, ...] | None = None) -> tuple[float, float, float | None]:
    """Compass heading, pitch and (given an up vector) roll, right side down positive, of a direction (degrees)."""
    n = math.sqrt(sum(c * c for c in fwd)) or 1.0
    f = [c / n for c in fwd]
    h = math.atan2(f[0], f[2])
    p = math.asin(max(-1.0, min(1.0, f[1])))
    roll = None
    if up is not None:
        right0 = (math.cos(h), 0.0, -math.sin(h))
        up0 = (-math.sin(h) * math.sin(p), math.cos(p), -math.cos(h) * math.sin(p))
        roll = math.degrees(math.atan2(sum(a * b for a, b in zip(up, right0)), sum(a * b for a, b in zip(up, up0))))
    return math.degrees(h) % 360, math.degrees(p), roll


def camera_rows(r: Replay, all_lives: list[Life]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """
    The recording player's replay camera (0xD043 ReplayCameraParams) as a track of its own (kind `camera`), a row
    at most every CAMERA_STEP seconds. Its fields: 1 a quaternion (x, y, z, w) turning the camera's (0, 0, 1) to
    where it looks; 2 the camera's place from the vehicle it follows, in the game's axes (m); 4 the same in the
    vehicle's own frame (x forward, y up, z left); 5 the aim (a unit vector, the game's axes); 3 the zoom (1.19 the
    third-person view of a tank, about 1.0 in the air, 2.75 and 5.4 a gunner's sight); 6 and 7 the same in every
    replay. Checked: field 4 is field 2 turned into the frame of the recording player's vehicle (within 0.5 m for
    68 to 95 % of the messages, median 0.0 m); the quaternion's forward is the aim's heading (median 0.01 degrees
    apart) and, in a sight, its pitch, while in a tank's third-person view it looks 12 degrees below the aim (the
    view from above and behind). The camera is put at the vehicle's place plus field 2: the recording player's
    life with a sample within 0.5 s, the one whose frame gives field 4 where two are.
    """
    author = str(r.results.get("authorUserId") or "")
    mine = [l for l in all_lives if author and l.user_id == author]
    out: list[dict[str, Any]] = []
    check: Counter = Counter()
    last = -1e9
    for c in r.camera:
        t = c["t"]
        if t - last < CAMERA_STEP or len(c.get("quat") or []) != 4 or len(c.get("f2") or []) != 3:
            continue
        check["messages"] += 1
        f2, f4 = c["f2"], c.get("f4") or [0.0, 0.0, 0.0]
        best = None
        for life in mine:
            smp = _at_time(life, t, 0.5)
            if smp is None:
                continue
            local = _unrotate(smp, tuple(f2))
            err = math.dist((local[0], local[1], -local[2]), f4) if local is not None and any(f4) else math.inf
            key = (err, -life.start)
            if best is None or key < best[0]:
                best = (key, life, smp)
        if best is None:
            check["withoutVehicle"] += 1
            continue
        (err, _), life, smp = best
        if math.isfinite(err):
            check["localOffsetChecked"] += 1
            check["localOffsetWithin0.5m"] += err <= 0.5
        fwd = _qrot(c["quat"], (0.0, 0.0, 1.0))
        up = _qrot(c["quat"], (0.0, 1.0, 0.0))
        h, p, roll = _look(fwd, up)
        n = math.sqrt(sum(v * v for v in fwd)) or 1.0
        row = {"time": t, "event": "position", "track": f"{life.player or 'camera'} camera #ca", "player": life.player,
               "userId": life.user_id, "team": life.team, "life": "camera", "uid": None, "kind": "camera",
               "type": "camera", "Vehicle": "", "ai": False, "isPlayer": True,
               "x": smp.x + f2[0], "y": smp.y + f2[1], "z": smp.z + f2[2], "dirX": fwd[0] / n, "dirY": fwd[1] / n,
               "dirZ": fwd[2] / n, "heading": h, "pitch": p, "roll": roll, "alive": 1.0, "other": life.player,
               "otherLife": life.id, "otherVehicle": life.vehicle}
        row.update(xRaw=row["x"], yRaw=row["y"], zRaw=row["z"])
        if c.get("f3"):
            row["zoom"] = c["f3"][0]
        aim = c.get("f5") or []
        if len(aim) == 3 and any(aim):
            ah, ap, _ = _look(tuple(aim))
            row.update(aimHeading=ah, aimPitch=ap)
        out.append(row)
        last = t
    check["rows"] = len(out)
    return out, dict(check)


#: A unit's row takes its player's camera (0xF0CC) sent at most this long (s) before it.
VIEW_HOLD = 1.0


#: The camera mode of a targeting camera (a drone's, a helicopter's or a jet's sight or pod, wrpl.read_unit_camera).
TARGETING_CAMERA = 21


def _camera_direction(c: dict[str, Any]) -> tuple[float, float] | None:
    """
    Where a player's camera (0xF0CC) looks, as a compass heading and a pitch (degrees): in a targeting camera its
    quaternion's forward (its z axis), else its look vector (field 3). Checked on server replays of ground battles:
    the look vector's heading lies within 0.06 degrees (median) of a tank's aim and 0.4 of an aircraft's heading in
    its own view, but a targeting camera keeps the look it was entered with (25 degrees from where a drone's
    camera looked, median); there the quaternion's forward lies within 0.3 degrees in heading and 0.5 in pitch of
    the line to the point the flight model says the sight looks at (`sightX/Y/Z`, `opticX/Y/Z`).
    """
    v = None
    q = c.get("quat") or []
    if c.get("mode") == TARGETING_CAMERA and len(q) == 4 and all(math.isfinite(a) for a in q):
        x, y, z, w = q
        # The quaternion turning (0, 0, 1): its third column.
        v = (2 * (x * z + w * y), 2 * (y * z - w * x), 1 - 2 * (x * x + y * y))
    elif len(c.get("look") or []) == 3:
        v = tuple(c["look"])
    if v is None or not all(math.isfinite(a) for a in v):
        return None
    n = math.sqrt(sum(a * a for a in v))
    if not 0.9 < n < 1.1:
        return None
    return math.degrees(math.atan2(v[0], v[2])) % 360.0, math.degrees(math.asin(max(-1.0, min(1.0, v[1] / n))))


def unit_views(msgs: list[UnitMessage]) -> tuple[dict[int, tuple[list[float], list[tuple]]], dict[str, Any]]:
    """
    Each uid's player camera over time (0xF0CC, server replays; see wrpl.read_unit_camera): uid -> (times, (mode,
    zoom, where it looks: compass heading and pitch or None, `_camera_direction`) per message), and a check:
    messages, units, how often each mode came with a zoom near 1 (no sight), messages with a direction.
    """
    out: dict[int, tuple[list[float], list[tuple]]] = {}
    modes: dict[int, Counter] = defaultdict(Counter)
    looks = 0
    for m in msgs:
        if m.mid != wrpl.UNIT_CAMERA or m.uid is None:
            continue
        try:
            c = wrpl.read_unit_camera(m.body)
        except (wrpl.FormatError, EOFError, IndexError, ValueError, struct.error):
            c = None
        if c is None or not math.isfinite(c["zoom"]):
            continue
        ts, vs = out.setdefault(m.uid, ([], []))
        ts.append(m.t)
        look = _camera_direction(c)
        looks += look is not None
        vs.append((c["mode"], c["zoom"], look))
        modes[c["mode"]]["near1" if abs(c["zoom"] - 1.1) <= 0.1 else "zoomed"] += 1
    check = {"messages": sum(len(v[0]) for v in out.values()), "units": len(out),
             "modes": {str(k): dict(v) for k, v in sorted(modes.items())}, "withDirection": looks}
    return out, check


def _view_at(view: tuple[list[float], list[tuple]], t: float) -> dict[str, Any]:
    """
    The unit's player camera at t: the last message at most VIEW_HOLD seconds before it - its mode, zoom and where
    it looks (`viewYaw`, `viewPitch`; a ground unit's own aim, where it sends one, replaces them in `rows`).
    """
    ts, vs = view
    i = bisect.bisect_right(ts, t) - 1
    if i < 0 or t - ts[i] > VIEW_HOLD:
        return {}
    out: dict[str, Any] = {"cameraMode": vs[i][0], "zoom": vs[i][1]}
    look = vs[i][2] if len(vs[i]) > 2 else None
    if look is not None:
        out.update(viewYaw=round(look[0], 3), viewPitch=round(look[1], 3))
    return out


def rpm_series(msgs: list[UnitMessage]) -> dict[int, tuple[list[float], list[list[int]]]]:
    """Each uid's engine rpm over time (0xD047 FmwRpm): uid -> (times, rpm per engine)."""
    out: dict[int, tuple[list[float], list[list[int]]]] = {}
    for m in msgs:
        if m.mid == 0xD047 and m.uid is not None:
            v = wrpl.read_rpm(m.body)
            if v:
                ts, vs = out.setdefault(m.uid, ([], []))
                ts.append(m.t)
                vs.append(v)
    return out


def _rpm_at(series: tuple[list[float], list[list[int]]] | None, t: float) -> float | None:
    """The rpm sent last before t (within 2 s): the mean over the engines."""
    if not series:
        return None
    ts, vs = series
    i = bisect.bisect_right(ts, t) - 1
    if i < 0 or t - ts[i] > 2.0:
        return None
    return sum(vs[i]) / len(vs[i])


def _rpm_check(r: Replay, series: dict[int, tuple], all_lives: list[Life]) -> dict[str, Any]:
    """The recording player's rpm (0xD047) against its own cockpit instrument 93 at the same moments."""
    author = str(r.results.get("authorUserId") or "")
    mine = {l.uid for l in all_lives if author and l.user_id == author}
    inst = [(t, d[93]) for t, d in r.cockpit if 93 in d]
    ts = [t for t, _ in inst]
    pairs = []
    for uid in mine:
        for t, v in zip(*series.get(uid, ([], []))):
            i = bisect.bisect_left(ts, t)
            if i < len(ts) and abs(ts[i] - t) < 0.2:
                pairs.append((sum(v) / len(v), inst[i][1]))
    if len(pairs) < 10:
        return {"pairs": len(pairs)}
    xs, ys = [a for a, _ in pairs], [b for _, b in pairs]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    sxy = sum((a - mx) * (b - my) for a, b in pairs)
    sxx, syy = sum((a - mx) ** 2 for a in xs), sum((b - my) ** 2 for b in ys)
    diffs = sorted(abs(a - b) for a, b in pairs)
    return {"pairs": len(pairs), "correlation": round(sxy / math.sqrt(sxx * syy), 4) if sxx and syy else None,
            "medianDifference": round(diffs[len(diffs) // 2], 1)}


def _shooter_check(r: Replay, msgs: list[UnitMessage]) -> dict[str, Any]:
    """Each hit or kill record's attacker against the shooters of the projectile hits (0xF0E9, 0xF133) on its victim in the 3 s before."""
    shooters: dict[int, list[tuple[float, int]]] = defaultdict(list)
    for m in msgs:
        if m.uid is None or m.mid not in (0xF0E9, 0xF133):
            continue
        try:
            v = wrpl.read_hit_effect(m.body) if m.mid == 0xF0E9 else wrpl.read_unit_explosion(m.body)
        except (wrpl.FormatError, EOFError, IndexError, struct.error):
            continue
        if v:
            shooters[m.uid].append((m.t, v["shooter"]))
    out: Counter = Counter()
    for rec in [*r.hits, *({**k, "uid": k.get("killerUid")} for k in r.kills)]:
        v, a = rec.get("victimUid"), rec.get("uid")
        if a in (None, wrpl.NO_UID) or v in (None, wrpl.NO_UID):
            continue
        near = {s for t, s in shooters.get(v, []) if rec["t"] - 3.0 <= t <= rec["t"] + 0.5}
        out["noProjectileHitNear" if not near else "attackerAmongShooters" if a in near else "attackerNotAmongShooters"] += 1
    return dict(out)


def _death_check(r: Replay, msgs: list[UnitMessage]) -> dict[str, Any]:
    """OnUnitDead (0xF04B) against the kill records: how many kills have one for their victim within 2 s."""
    dead: dict[int, list[float]] = defaultdict(list)
    for m in msgs:
        if m.mid == 0xF04B and m.uid is not None:
            dead[m.uid].append(m.t)
    kills = [k for k in r.kills if k.get("victimUid") not in (None, wrpl.NO_UID)]
    return {"onUnitDead": sum(len(v) for v in dead.values()), "kills": len(kills),
            "killsWithOnUnitDead": sum(1 for k in kills if any(abs(t - k["t"]) <= 2 for t in dead.get(k["victimUid"], [])))}


def flight_entries(r: Replay) -> list[tuple | None]:
    """
    Every flight-model entry of `r.flight_raw` decoded once (wrpl.flight_extras), kept small: (velocity, the 14
    nibbles, the engines as (state, afterburner, condition, tail) tuples, the ammunition per weapon, the velocity word,
    the number list as JSON, the sensor columns (see `_sensor_columns`) or None); None where an entry does not read.
    """
    if r.flight_x is None:
        out: list[tuple | None] = []
        text: dict[str, str] = {}
        layout = r.layout or "2026"
        for _, _, n, bits, phase in r.flight_raw:
            try:
                x = wrpl.flight_extras(n, bits, layout, phase)
            except (wrpl.FormatError, EOFError):
                out.append(None)
                continue
            try:
                sensors = _sensor_columns(wrpl.flight_sensors(n, bits, layout, phase), text)
            except (wrpl.FormatError, EOFError, struct.error):
                sensors = None
            nums = json.dumps(x["numbers"], separators=(",", ":"))
            out.append((x["velocity"], bytes(x["nibbles"]), tuple(tuple(e) for e in x["engines"]), tuple(x["ammo"]),
                        x["velocityWord"], text.setdefault(nums, nums), sensors))
        r.flight_x = out
    return r.flight_x


def _contact(v: int) -> str:
    """A detecting sensor's contact as the table names it: a unit by its uid, a weapon in flight by its life."""
    what, n = wrpl.sensor_contact(v)
    return str(n) if what == "uid" else f"w{n:x}"


def _point(p: Any) -> tuple[float, float, float] | None:
    return tuple(p) if p and len(p) == 3 and all(math.isfinite(v) and abs(v) < 1e7 for v in p) else None


def _sensor_columns(fs: dict[str, Any] | None, text: dict[str, str] | None = None) -> dict[str, Any] | None:
    """
    An aircraft's sensor columns from its flight entry's sensors and targets (wrpl.flight_sensors): `sensors`,
    `sensorModes`, `sensorContacts`, `sensorLocks`, the optical sensor's tracked point (`opticX/Y/Z`), the tracked
    target's point (the target with id (6, 0): `lockX/Y/Z`) and where the sight looks (id (2, 7): `sightX/Y/Z`). None for an entry without sensors or targets (older aircraft, the 2025 layout).
    """
    if not fs or not (fs["sensors"] or fs["targets"]):
        return None
    keep = text if text is not None else {}
    state, modes, contacts, locks = [], [], [], []
    optic = None
    for s in fs["sensors"]:
        letter = {wrpl.SENSOR_DETECTING: "d", wrpl.SENSOR_OPTICAL: "o"}.get(s["kind"], f"k{s['kind']}")
        name = f"{letter}{s['slot']}"
        state.append(f"{name}{'+' if s['on'] else '-'}")
        if s["kind"] == wrpl.SENSOR_DETECTING and s["on"]:
            modes.append(f"{name}:{s['mode']:04x}" + (f"/{s['modeByte']}" if "modeByte" in s else ""))
        if s["kind"] == wrpl.SENSOR_OPTICAL and optic is None:
            optic = _point(s.get("point"))
        listed = s.get("contacts") or []
        if listed:
            contacts.append(f"{name}:" + " ".join(_contact(v) for v in listed))
            if s.get("pick", wrpl.NO_PICK) < len(listed):
                locks.append(f"{name}:{_contact(listed[s['pick']])}")
    lock = sight = None
    for t in fs["targets"]:
        if t["id"] == (6, 0) and lock is None:
            lock = _point(t.get("point"))
        elif t["id"] == (2, 7) and sight is None:
            sight = _point(t.get("point"))
    out: dict[str, Any] = {}
    for col, parts, sep in (("sensors", state, " "), ("sensorModes", modes, " "), ("sensorContacts", contacts, ";"),
                            ("sensorLocks", locks, " ")):
        if parts:
            v = sep.join(parts)
            out[col] = keep.setdefault(v, v)
    for prefix, p in (("optic", optic), ("lock", lock), ("sight", sight)):
        if p is not None:
            out.update({f"{prefix}X": p[0], f"{prefix}Y": p[1], f"{prefix}Z": p[2]})
    return out or None


def _engine(engines: tuple) -> tuple[str | None, float | None, int | None]:
    """An aircraft's engines as one: the state (all engines' when they differ, "running/dead"), the afterburner (0-1,
    the most of any engine, 0 when none is lit), the lowest condition byte (only sent after a hit)."""
    if not engines:
        return None, None, None
    states = [wrpl.ENGINE_STATES.get(e[0], str(e[0])) for e in engines]
    state = states[0] if len(set(states)) == 1 else "/".join(states)
    burn = max((e[1] / 32767 for e in engines if e[1] is not None), default=0.0)
    cond = min((e[2] for e in engines if e[2] is not None), default=None)
    return state, burn, cond


def completeness(r: Replay, sidecars: list[str]) -> dict[str, Any]:
    """
    The `completeness` block of 3DHeat's converter rule: per kind of packet how many the replay holds, how many were
    read and how many are only kept whole in the messages sidecar. A packet that does not parse is kept there too; what
    does not parse inside an entity's creation (`entity ...`) is not, and counts as lost.
    """
    types: dict[str, dict[str, int]] = {}

    def add(kind: str, seen: int, raw: int = 0, lost: int = 0) -> None:
        types[kind] = {"seen": seen, "decoded": seen - raw - lost, "partial": 0, "raw": raw, "lost": lost}

    for kind, n in sorted(r.packets.items()):
        add(kind, n, min(n, r.problems.get(kind, 0)))
    if r.chat or r.problems.get("chat"):
        add("chat", len(r.chat) + r.problems.get("chat", 0), r.problems.get("chat", 0))
    named = Counter("packet" if mid is None else f"message {mid:#06x}" for _t, _ptype, mid, _p in r.raw)
    camera = f"message {wrpl.CAMERA:#06x}"  # in the table, thinned; every one of them in the sidecar
    for kind, n in sorted(named.items()):
        if kind != camera:
            add(f"unread {kind}", n, n)
    unread = sum(1 for x in r.stream.replications if x[4] is None)
    add("component update", len(r.stream.replications), unread)
    add("entity message", len(r.stream.messages), len(r.stream.messages))
    for kind, n in sorted(r.problems.items()):
        if kind.startswith("entity "):
            add(kind, n, 0, n)
    return {"rule": "https://github.com/Holdi601/3DHeat/blob/main/docs/converters.md", "sidecars": sidecars,
            "types": types, "lost": sum(t["lost"] for t in types.values())}


def flight_table(r: Replay):
    """
    The flight sidecar: every flight-model entry of every aircraft, whole (its
    bits and the bit of its first byte it started at), with what is known of
    the fields the table does not use (`wrpl.flight_extras`): the velocity
    word and its velocity, the 14 nibbles after it (for the recording
    player's aircraft its elevator, ailerons, rudder and throttle; for others
    rarely updated), the engines' fields and states, the number list (the
    weapons' rounds left). The time is the packet's (before re-timing).
    """
    import pyarrow as pa

    names = ("time", "uid", "bits", "phase", "entry", "velocityWord", "vx", "vy", "vz", "control1", "control2",
             "control3", "throttle", "nibbles", "engines", "engineState", "afterburner", "engineCondition", "ammo",
             "numbers")
    cols: dict[str, list] = {k: [] for k in names}
    for (t, uid, n, bits, phase), x in zip(r.flight_raw, flight_entries(r)):
        cols["time"].append(t)
        cols["uid"].append(uid)
        cols["bits"].append(n)
        cols["phase"].append(phase)
        cols["entry"].append(bits)
        v, nib, eng, ammo, word, nums = x[:6] if x else (None, b"", (), (), None, "")
        state, burn, cond = _engine(eng)
        for k, val in zip(("vx", "vy", "vz"), v or (None, None, None)):
            cols[k].append(val)
        cols["velocityWord"].append(word)
        for k, i in (("control1", 1), ("control2", 2), ("control3", 3), ("throttle", 11)):
            cols[k].append(nib[i] if nib else None)
        cols["nibbles"].append(nib.hex())
        cols["engines"].append(json.dumps([list(e) for e in eng]) if eng else "")
        cols["engineState"].append(state or "")
        cols["afterburner"].append(burn)
        cols["engineCondition"].append(cond)
        cols["ammo"].append(" ".join(map(str, ammo)))
        cols["numbers"].append(nums)
    f32 = pa.float32()
    return pa.table({
        "time": pa.array(cols["time"], pa.float64()), "uid": pa.array(cols["uid"], pa.int16()),
        "bits": pa.array(cols["bits"], pa.int32()), "phase": pa.array(cols["phase"], pa.int8()),
        "entry": pa.array(cols["entry"], pa.binary()),
        "velocityWord": pa.array(cols["velocityWord"], pa.uint32()),
        "vx": pa.array(cols["vx"], f32), "vy": pa.array(cols["vy"], f32), "vz": pa.array(cols["vz"], f32),
        "control1": pa.array(cols["control1"], pa.int8()), "control2": pa.array(cols["control2"], pa.int8()),
        "control3": pa.array(cols["control3"], pa.int8()), "throttle": pa.array(cols["throttle"], pa.int8()),
        "nibbles": pa.array(cols["nibbles"], pa.string()).dictionary_encode(),
        "engines": pa.array(cols["engines"], pa.string()).dictionary_encode(),
        "engineState": pa.array(cols["engineState"], pa.string()).dictionary_encode(),
        "afterburner": pa.array(cols["afterburner"], f32),
        "engineCondition": pa.array(cols["engineCondition"], pa.int16()),
        "ammo": pa.array(cols["ammo"], pa.string()).dictionary_encode(),
        "numbers": pa.array(cols["numbers"], pa.string()).dictionary_encode(),
    })


def messages_table(r: Replay, msgs: list[UnitMessage]):
    """
    The sidecar: every message to a unit and every packet no reader here
    takes, whole, so nothing of the replay is lost to the table: time, packet
    type, message id and its community name, the unit's uid, entity id and
    template where the message names one, its id fields as hex where it has
    them, what is decoded of it (`decoded`, JSON; see wrpl.decode_unit_message)
    and the payload.
    """
    import pyarrow as pa

    cols: dict[str, list] = {k: [] for k in ("time", "packet", "message", "name", "uid", "eid", "template",
                                             "vehicle", "fields", "decoded", "payload")}

    def add(t, ptype, mid, uid, e, body, name=None, fields=None, unit=False):
        cols["time"].append(t)
        cols["packet"].append(ptype)
        cols["message"].append(f"{mid:#06x}" if mid is not None else "")
        cols["name"].append(name if name is not None else wrpl.UNIT_MESSAGES.get(mid, "") if mid is not None else "")
        cols["uid"].append(uid)
        cols["eid"].append(e.eid if e is not None else None)
        cols["template"].append(e.template if e is not None else "")
        cols["vehicle"].append(e.class_name.rpartition("/")[2] if e is not None else "")
        f = fields or ""
        if fields is None and ptype == 4 and body:
            try:
                f = json.dumps({str(n): v.hex() for n, (_, v) in wrpl.id_field_map(body).items()})
            except (wrpl.FormatError, EOFError, IndexError, ValueError):
                f = ""
        cols["fields"].append(f)
        d = wrpl.decode_unit_message(mid, body) if unit else None
        cols["decoded"].append(json.dumps(_jsonable(d)) if d is not None else "")
        cols["payload"].append(bytes(body))

    for m in msgs:
        add(m.t, 4, m.mid, m.uid, m.entity, m.body, unit=True)
    by_eid = {e.eid: e for e in r.stream.entities}
    for t, eid, comp, kind, v, rest in r.stream.replications:
        e = by_eid.get(eid)
        add(t, 6, 0x22, e.uid if e else None, e, rest, name=comp,
            fields=json.dumps({"type": kind, "value": _jsonable(v)}) if v is not None else json.dumps({"type": kind}))
    width, classes = ecs.message_classes(r.stream.messages)
    for (t, eid, rest), cls in zip(r.stream.messages, classes):
        e = by_eid.get(eid)
        add(t, 6, 0x20, e.uid if e else None, e, rest, name="entity message" if cls is None else f"entity message {cls}",
            fields=json.dumps({"class": cls, "classBits": width}) if cls is not None else None)
    for t, mid, oid, ext, fields, body in r.reflection:
        add(t, 4, mid, None, None, body, name=f"{_REFLECTION.get(mid, '')} {oid >> 11}/{oid & 0x7FF}",
            fields=json.dumps({"object": oid, "ext": ext, **{str(k): v.hex() for k, v in fields.items()}}))
    for t, ptype, mid, payload in r.raw:
        add(t, ptype, mid, None, None, payload[4:] if ptype == 4 and mid is not None else payload)
    order = sorted(range(len(cols["time"])), key=lambda i: cols["time"][i])
    arrays = {k: [v[i] for i in order] for k, v in cols.items()}
    return pa.table({
        "time": pa.array(arrays["time"], pa.float64()),
        "packet": pa.array(arrays["packet"], pa.int8()),
        "message": pa.array(arrays["message"], pa.string()).dictionary_encode(),
        "name": pa.array(arrays["name"], pa.string()).dictionary_encode(),
        "uid": pa.array(arrays["uid"], pa.int16()),
        "eid": pa.array(arrays["eid"], pa.int64()),
        "template": pa.array(arrays["template"], pa.string()).dictionary_encode(),
        "vehicle": pa.array(arrays["vehicle"], pa.string()).dictionary_encode(),
        "fields": pa.array(arrays["fields"], pa.string()),
        "decoded": pa.array(arrays["decoded"], pa.string()),
        "payload": pa.array(arrays["payload"], pa.binary()),
    })


# ---------------------------------------------------------------- the match


#: The header's difficulty byte (offset 688), its low four bits: 0 arcade, 5 realistic, 10 simulator. Checked on the
#: user's 104 replays: the two named air simulator battles read 10, the named air arcade battle 0; of the 100 ground
#: battles 99 read 5 and one 0, and that one alone names the arcade killstreak aircraft in the header's `killStreaks`
#: (the realistic ones leave it empty). The high four bits (3, 7, 11 with them) are not read. The game's own short forms.
DIFFICULTY = {0: "AB", 5: "RB", 10: "SB"}
DIFFICULTY_NAMES = {"AB": "arcade", "RB": "realistic", "SB": "simulator"}


def difficulty(h: dict[str, Any]) -> str:
    """The battle's difficulty, "AB" (arcade), "RB" (realistic) or "SB" (simulator); "" when the byte says something
    else."""
    d = h.get("difficulty")
    return DIFFICULTY.get(d & 0x0F, "") if isinstance(d, int) else ""


def battle_mode(r: Replay, missions: vehicle_names.Missions | None = None) -> dict[str, Any]:
    """
    What kind of battle: the difficulty (header), the game mode by the unit types the mission allows (`ground`
    when tanks may spawn, else `naval` when ships may, else `air`), and the mission's mode from its key
    (`missions/_Dom` -> `Dom`) with its English name from the install's localisation where found.
    """
    allowed = r.settings.get("allowedUnitTypes") if isinstance(r.settings.get("allowedUnitTypes"), dict) else {}
    game = ("ground" if allowed.get("isTanksAllowed") else "naval" if allowed.get("isShipsAllowed") else
            "air" if allowed else "")
    mode = mission_mode(r.header)
    name = missions.lookup(f"missions/_{mode}")[0] if mode and missions else ""
    diff = difficulty(r.header)
    return {"difficulty": diff, "difficultyName": DIFFICULTY_NAMES.get(diff, ""),
            "difficultyByte": r.header.get("difficulty"), "gameMode": game,
            "missionMode": mode, "missionModeName": name,
            "allowedUnitTypes": allowed}


def mission_mode(h: dict[str, Any]) -> str:
    """The mission's mode from its key (`missions/_Conq4;...` -> `Conq4`, `Dom`, `Bttl`); "" when it names none."""
    key = re.search(r"missions/_([A-Za-z0-9]+)", h.get("locName") or "")
    return key.group(1) if key else ""


def match_name(h: dict[str, Any]) -> str:
    """`<map>_<difficulty>_<mode>_<start, UTC>_<session id>` (`_server` for a server replay); the difficulty and the
    mode (`mission_mode`: `Conq4`, `Dom`) are left out where the header names none."""
    when = datetime.fromtimestamp(h["startTime"], tz=timezone.utc).strftime("%Y-%m-%d_%H-%M-%S") if h.get(
        "startTime") else "unknown"
    diff, mode = difficulty(h), mission_mode(h)
    return (f"{h['map'] or 'unknown'}{'_' + diff if diff else ''}{'_' + mode if mode else ''}_{when}_"
            f"{h['sessionId']}{'_server' if h.get('server') else ''}")


def _rate(all_lives: list[Life], kind: str) -> float | None:
    """Samples per second along the tracks of one kind: the median over lives of at least 10 samples."""
    rates = sorted((len(l.samples) - 1) / (l.end - l.start) for l in all_lives
                   if l.kind == kind and len(l.samples) >= 10 and l.end > l.start)
    return round(rates[len(rates) // 2], 2) if rates else None


#: The recording player's instruments (0xD04A) by number: (name, unit, how it was checked). The numbers are one list
#: for all cockpits (rpm is 93 in a piston fighter and in a jet); a cockpit sends the ones its gauges show. Checked on
#: client replays of a piston fighter and a jet against what the replay says otherwise: the aircraft's own track (speed, climb, height, attitude, turn), the flight entries (velocity,
#: controls, ammunition), FmwRpm, the weapon preset and the header's start time. "likely": the behaviour fits, nothing
#: independent to check it against.
INSTRUMENTS: dict[int, tuple[str, str, str]] = {
    0: ("ias", "m/s", "indicated airspeed: the track's speed corrected by the ISA air density at its height, "
                      "correlation 0.99, a few m/s apart"),
    23: ("stickElevator", "-1..1", "the stick as the cockpit moves it (its sign differs between cockpits): with the "
                                   "flight entry's elevator and the angle of attack"),
    31: ("stickAilerons", "-1..1", "with the flight entry's ailerons and the roll rate"),
    39: ("vario", "m/s", "climb rate: the track's, correlation above 0.99"),
    40: ("altitude", "m", "the track's height, a few metres apart"),
    41: ("altitudeHundreds", "m", "altitude modulo 1000, exactly (the altimeter's small hand)"),
    52: ("horizonRoll", "degrees", "minus the table's roll, under a degree apart"),
    53: ("horizonPitch", "degrees", "minus the table's pitch, under a degree apart"),
    58: ("slipBall", "-8..8", "likely the slip ball (moves with the side force, weakly)"),
    61: ("turnNeedle", "", "likely the turn needle (with the turn rate, weakly)"),
    64: ("compass", "degrees", "the table's heading, under 0.1 degree apart"),
    69: ("clockHour", "h", "the recording computer's local time, 12-hour dial: the header's start plus the "
                          "replay time, to the minute"),
    71: ("clockMinute", "min", "as clockHour"),
    73: ("clockSecond", "s", "as clockHour"),
    75: ("manifoldPressure", "atm", "higher at war emergency power than at full throttle"),
    135: ("oilTemperature", "C", "likely: rises over a sortie"),
    159: ("headTemperature", "C", "likely: cylinder heads, rises over a sortie"),
    195: ("fuel", "kg", "falls through a sortie, full again at a respawn; the unit is the gauge's"),
    223: ("airbrake", "0..1", "likely: only on approach, with flight-entry nibble 5"),
}
for _i in range(6):
    INSTRUMENTS[15 + _i] = (f"pedals{_i + 1}", "-1..1", "rudder pedals (all alike): with the side force on the "
                                                        "aircraft and the flight entry's rudder")
    INSTRUMENTS[81 + _i] = (f"rpm{_i + 1}", "rpm", f"engine {_i + 1}: equal to instrument {93 + _i}")
    INSTRUMENTS[87 + _i] = (f"rpm{_i + 1}Hundreds", "rpm", f"engine {_i + 1}'s rpm modulo 1000, exactly")
    INSTRUMENTS[93 + _i] = (f"rpm{_i + 1}Gauge", "rpm", f"engine {_i + 1}: FmwRpm (0xD047) correlation above 0.97")
for _i in range(3):
    INSTRUMENTS[228 + _i] = (f"gear{_i + 1}", "0..1", "landing gear leg, 1 down: down only at the airfields' height "
                                                      "and at landing speed")
    INSTRUMENTS[330 + _i] = (f"ammoCounter{_i + 1}", "rounds", "starts at the weapon preset's count "
                                                              "and falls with the flight entry's ammunition")
    INSTRUMENTS[346 + _i] = (f"ammoCounter{_i + 1}b", "rounds", f"equal to instrument {330 + _i}")
for _i in range(2):
    INSTRUMENTS[240 + _i] = (f"throttle{_i + 1}", "0..1.1", "1.1 war emergency power or afterburner: the flight "
                                                           "entry's throttle; manifold pressure higher with it")
for _i in list(range(490, 498)) + list(range(500, 506)):
    INSTRUMENTS[_i] = (f"brake{_i - 489}", "0..1", "likely the wheel brakes: set only standing on the airfield "
                                                    "with flight-entry nibble 4")

#: Columns of the table filled on the recording player's own aircraft from its instruments: column -> instrument.
AUTHOR_COLUMNS = {"ias": 0, "vario": 39, "fuel": 195, "manifoldPressure": 75, "gear": 228, "oilTemperature": 135,
                  "headTemperature": 159}


def _thin(items: list[dict[str, Any]], step: float) -> list[dict[str, Any]]:
    """Every item at least `step` seconds after the one kept before (all of them stay in the messages sidecar)."""
    out, last = [], -1e9
    for x in items:
        if x["t"] - last >= step:
            out.append({"time": x["t"], **{k: v for k, v in x.items() if k != "t"}})
            last = x["t"]
    return out


def _jsonable(v: Any) -> Any:
    if isinstance(v, float):
        return round(v, 6) if math.isfinite(v) else None
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, bytes):
        return v.hex()
    return v


def _turret_check(table_rows: list[dict[str, Any]], all_lives: list[Life], raw: bool = False) -> dict[str, Any]:
    """
    The turrets against the shots: for every shot row (a projectile that hit) of a tank whose sample at or just
    before the hit (within 0.5 s) has turrets, the main gun's world direction (the hull's attitude turned by the
    turret's yaw and the gun's pitch) against the line from the shooter to the unit hit (its centre at the hit:
    a hit point on a tank is not read), at least 30 m away: heading and elevation apart, in degrees. A shot can
    come from another weapon (a machine gun in its own turret), so not all agree.
    """
    by_life = {l.id: l for l in all_lives}
    dh, de = [], []
    for row in table_rows:
        if row.get("event") != "shot" or row.get("life") not in by_life or row.get("otherLife") not in by_life:
            continue
        hit = _at_time(by_life[row["otherLife"]], row["time"], 1.0)
        if hit is None:
            continue
        life = by_life[row["life"]]
        if life.kind != "ground" or life.figure in NO_TURRETS:
            continue
        ts = [q.t for q in life.samples]
        i = bisect.bisect_right(ts, row["time"]) - 1
        if i < 0 or row["time"] - ts[i] > 0.5 or not life.samples[i].turrets:
            continue
        s = life.samples[i]
        d = (hit.x - s.x, hit.y - s.y, hit.z - s.z)
        if math.sqrt(sum(c * c for c in d)) < 30:
            continue
        b = _basis(s)
        if b is None:
            continue
        yaw, pitch = (math.radians(v) for v in (s.turrets[0] if raw or s.turret is None else s.turret))
        local = (math.cos(pitch) * math.cos(yaw), math.sin(pitch), math.cos(pitch) * math.sin(yaw))
        g = tuple(sum(axis[k] * c for axis, c in zip(b, local)) for k in range(3))
        h1, p1, _ = _look(g)
        h2, p2, _ = _look(d)
        dh.append(abs((h1 - h2 + 180) % 360 - 180))
        de.append(abs(p1 - p2))
    if not dh:
        return {}
    dh.sort()
    de.sort()
    return {"shots": len(dh), "headingMedianDeg": round(dh[len(dh) // 2], 2),
            "headingWithin3Deg": round(sum(x <= 3 for x in dh) / len(dh), 3),
            "elevationMedianDeg": round(de[len(de) // 2], 2),
            "elevationWithin3Deg": round(sum(x <= 3 for x in de) / len(de), 3)}


#: Crew skills and the drive's modifications speed a turret up; the limit allows this much over the install's speed.
DRIVE_ALLOWANCE = 1.3
#: Where the install names no drive (no install, a vehicle not found): traverse and elevation, degrees a second.
DRIVE_DEFAULT = (45.0, 20.0)
#: A shot is the main gun's (and the turret is set to it) when its line lies within this many degrees of the turret
#: as sent at the sample nearest the hit, and that sample within ANCHOR_NEAR seconds of it.
SHOT_SNAP = 10.0
ANCHOR_NEAR = 0.25


def limit_turrets(all_lives: list[Life], extra: list[dict[str, Any]], arms: arsenal.Arsenal | None = None
                  ) -> dict[str, Any]:
    """
    The main turret held to its drive (`Sample.turret`; the replay's own value stays in `turrets`). The value the
    server sends follows the drive while the player's aim is far from the gun (at the drive's steady rate,
    for seconds) but jumps onto the aim when it is near (several degrees in one 0.041 s step, far faster than any
    drive): no turret turns so. Here each turret's yaw and gun pitch, relative to the hull, move towards the
    replay's value at no more than its drive's speed (`speedYaw`, `speedPitch` from the install, times
    DRIVE_ALLOWANCE for crew and modifications; a stabiliser takes back the hull's turn with the same drive), and
    take the replay's value wherever that is within reach. At every shot of the main gun (a `shot`
    row of the life whose line lies within SHOT_SNAP degrees of the turret as sent) the turret is set exactly to the
    shot's line, and a backward pass makes it arrive there in time. The shot row gets the same `turretYaw` and
    `gunPitch`.
    """
    shots: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in extra:
        if row.get("event") == "shot" and row.get("life") and row.get("dirX") is not None:
            shots[row["life"]].append(row)
    rates_raw: list[float] = []
    rates: list[float] = []
    stats: Counter = Counter()
    no_drive: set[str] = set()
    for life in all_lives:
        if life.kind != "ground" or life.figure in NO_TURRETS:
            continue
        S = [s for s in life.samples if s.turrets]
        if not S:
            continue
        own = arms.drive(life.vehicle) if arms else None
        stats["livesWithInstallDrive" if own else "livesWithDefaultDrive"] += 1
        if not own:
            no_drive.add(life.vehicle or f"uid {life.uid}")
        vy, vp = ((own or DRIVE_DEFAULT)[k] * DRIVE_ALLOWANCE for k in (0, 1))
        t = [s.t for s in S]
        yaw = [S[0].turrets[0][0]]
        for s in S[1:]:
            yaw.append(yaw[-1] + (s.turrets[0][0] - yaw[-1] + 180) % 360 - 180)  # unwrapped
        pitch = [s.turrets[0][1] for s in S]
        reach_y = [0.0] + [(t[i] - t[i - 1]) * vy for i in range(1, len(S))]
        reach_p = [0.0] + [(t[i] - t[i - 1]) * vp for i in range(1, len(S))]
        anchors: dict[int, tuple[float, float]] = {}
        for row in shots.get(life.id, []):
            i = bisect.bisect_left(t, row["time"])
            near = [k for k in (i - 1, i) if 0 <= k < len(S) and abs(t[k] - row["time"]) <= ANCHOR_NEAR]
            if not near:
                continue
            k = min(near, key=lambda k: abs(t[k] - row["time"]))
            h, p, _ = _look((row["dirX"], row["dirY"], row["dirZ"]))
            line = _in_hull(S[k], h, p)
            if line is None or abs((line[0] - S[k].turrets[0][0] + 180) % 360 - 180) > SHOT_SNAP:
                stats["shotsNotMainGun"] += 1
                continue
            anchors[k] = (yaw[k] + (line[0] - yaw[k] + 180) % 360 - 180, line[1])
            row["_line"] = line
        # Two shots the drive cannot turn between (a coaxial gun's burst at another target, hits that came late):
        # the later one is not taken.
        last = None
        for k in sorted(anchors):
            if last is not None and (abs(anchors[k][0] - anchors[last][0]) > (t[k] - t[last]) * vy + 1e-6
                                     or abs(anchors[k][1] - anchors[last][1]) > (t[k] - t[last]) * vp + 1e-6):
                del anchors[k]
                stats["shotsBeyondDrive"] += 1
                continue
            last = k
        for row in shots.get(life.id, []):
            line = row.pop("_line", None)
            if line is not None:
                k = min(range(len(S)), key=lambda i: abs(t[i] - row["time"]))
                if k in anchors:
                    row.update(turretYaw=round(line[0], 3), gunPitch=round(line[1], 3))
                    stats["shotsSnapped"] += 1
        fy, fp = list(yaw), list(pitch)
        for i in range(len(S)):
            if i in anchors:
                fy[i], fp[i] = anchors[i]
            elif i:
                fy[i] = min(max(yaw[i], fy[i - 1] - reach_y[i]), fy[i - 1] + reach_y[i])
                fp[i] = min(max(pitch[i], fp[i - 1] - reach_p[i]), fp[i - 1] + reach_p[i])
        for i in range(len(S) - 2, -1, -1):
            if i not in anchors:
                fy[i] = min(max(fy[i], fy[i + 1] - reach_y[i + 1]), fy[i + 1] + reach_y[i + 1])
                fp[i] = min(max(fp[i], fp[i + 1] - reach_p[i + 1]), fp[i + 1] + reach_p[i + 1])
        for i, s in enumerate(S):
            s.turret = (round((fy[i] + 180) % 360 - 180, 3), round(fp[i], 3))
            stats["samples"] += 1
            stats["samplesAsSent"] += abs(fy[i] - yaw[i]) < 1e-6 and abs(fp[i] - pitch[i]) < 1e-6
            if i and t[i] > t[i - 1] and (life.died is None or t[i] < life.died):
                dt = t[i] - t[i - 1]
                rates_raw.append(abs(yaw[i] - yaw[i - 1]) / dt)
                rates.append(abs(fy[i] - fy[i - 1]) / dt)
                stats["stepsOverDrive"] += abs(fy[i] - fy[i - 1]) > reach_y[i] + 1e-6

    def q(v: list[float]) -> dict[str, float]:
        v = sorted(v)
        return {"p50": round(v[len(v) // 2], 1), "p99": round(v[int(len(v) * 0.99)], 1),
                "max": round(v[-1], 1)} if v else {}

    return {**stats, "allowance": DRIVE_ALLOWANCE, "defaultDrive": sorted(no_drive)[:20],
            "yawRateRawDegS": q(rates_raw), "yawRateDegS": q(rates)}


def _turret_view_check(all_lives: list[Life], window: float = 0.5) -> dict[str, Any]:
    """
    The turret against where its player looks (a server replay sends both for every player's tank): how far the
    turret's yaw lies from the view's (`viewYaw`, both relative to the hull), and how fast each turns over `window`
    seconds (deg/s; 99th percentile and highest). A turret read from the replay turns no faster than its drive
    (plus the hull's turn where the gun is stabilised); a camera can swing at any speed. Samples while the unit is
    alive only.
    """
    diffs: list[float] = []
    rates: dict[str, list[float]] = {"turret": [], "view": []}
    for life in all_lives:
        if life.kind != "ground" or life.figure in NO_TURRETS:
            continue
        both = []
        for s in life.samples:
            if not s.turrets or s.aim is None or (life.died is not None and s.t >= life.died):
                continue
            if not all(math.isfinite(v) for v in s.aim[:3]) or s.aim[2] <= 0:
                continue
            view = _in_hull(s, (90.0 - s.aim[0]) % 360, s.aim[1])
            if view is not None:
                yaw = (s.turret or s.turrets[0])[0]
                both.append((s.t, yaw, view[0]))
                diffs.append(abs((yaw - view[0] + 180) % 360 - 180))
        ts = [b[0] for b in both]
        for i, (t, ty, vy) in enumerate(both):
            j = bisect.bisect_left(ts, t + window)
            if j >= len(both) or ts[j] - t > window + 0.1:
                continue
            dt = ts[j] - t
            rates["turret"].append(abs((both[j][1] - ty + 180) % 360 - 180) / dt)
            rates["view"].append(abs((both[j][2] - vy + 180) % 360 - 180) / dt)
    if not diffs:
        return {}
    diffs.sort()
    out: dict[str, Any] = {"samples": len(diffs), "yawApartMedianDeg": round(diffs[len(diffs) // 2], 2),
                           "yawApartP90Deg": round(diffs[int(len(diffs) * 0.9)], 1),
                           "yawWithin3Deg": round(sum(x <= 3 for x in diffs) / len(diffs), 3)}
    for k, v in rates.items():
        if v:
            v.sort()
            out[f"{k}RateP99DegS"] = round(v[int(len(v) * 0.99)], 1)
            out[f"{k}RateMaxDegS"] = round(v[-1], 1)
    return out


def objectives(r: Replay, all_lives: list[Life], doc: dict[str, Any], game: str | None = None
               ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """
    The battle's objectives (see objectives.py): the mission objects the replay sends, the mission file's areas of
    this mode and difficulty from the install (not read when `HEAT3D_WT_NO_NAMES` is set, as in the tests), the
    capture zones' states over time as rows for the sidecar, and the check of the captures: each owner change
    against the scoreboard (a player of that team gaining a `captureZone` within 1.5 s) and against the tracks (a
    living ground unit of that team within the zone's radius and 15 m).
    """
    import os

    from .install import find_game

    mode, battle = doc["battle"]["missionMode"], doc["battle"]
    root = None if os.environ.get("HEAT3D_WT_NO_NAMES") else find_game(game)
    areas, mfile = mission_objectives.mission_areas(root, str(r.header.get("battleType") or ""), battle["gameMode"])
    objs, rows = mission_objectives.replay_objectives(r.reflection, list(r.objects.values()))
    mission_objectives.match_zones(objs, areas)
    from_mission = mission_objectives.mission_objectives(areas, mode, battle["difficulty"])
    if any(o["type"] == "capture_zone" for o in objs):
        from_mission = [o for o in from_mission if o["type"] != "capture_zone"]
    have = {o["name"] for o in objs}
    objs += [o for o in from_mission if o["name"] not in have]
    starts = [(life.team, life.samples[0].x, life.samples[0].y, life.samples[0].z) for life in all_lives
              if life.samples and life.is_player and life.figure not in NO_TURRETS]
    mission_objectives.spawn_use(objs, starts)
    teams = mission_objectives.replay_teams(objs, starts)
    # The scoreboard's capture moments: a player's captureZone count rising.
    gains: list[tuple[float, str]] = []
    slot_team = {int(k): str(v.get("team") or "") for k, v in r.slots.items() if isinstance(v, dict)}
    for p in (doc.get("scoreboard") or {}).get("players") or []:
        prev = 0
        for s in p.get("series") or []:
            c = s.get("captureZone") or 0
            if c > prev:
                gains.append((s["time"], slot_team.get(p.get("slot"), "")))
            prev = c
    zones = {o["name"]: o for o in objs if o["type"] == "capture_zone" and o["source"] == "replay"}
    caps = [row for row in rows if row["event"] == "captured"]
    by_score = inside = 0
    for row in caps:
        team = str(row["owner"])
        if any(abs(t - row["time"]) <= 1.5 and (not tm or tm == team) for t, tm in gains):
            by_score += 1
        z = zones.get(row["zone"])
        reach = (z.get("radius") or 0.0) + 15.0 if z else 15.0
        for life in all_lives:
            if life.kind != "ground" or life.team != team or (life.died is not None and life.died <= row["time"]):
                continue
            s = _at_time(life, row["time"], 3.0)
            if s is not None and math.hypot(s.x - row["x"], s.z - row["z"]) <= reach:
                inside += 1
                break
    check = {"mode": mode, "missionFile": mfile, "missionAreas": len(areas), "objectives": len(objs),
             "byType": dict(Counter(o["type"] for o in objs)), "zoneRows": len(rows), "captures": len(caps),
             "capturesInScoreboard": by_score, "scoreboardCaptureMoments": len({round(t, 1) for t, _ in gains}),
             "capturesWithTeamInZone": inside,
             "spawnsUsed": sum(1 for o in objs if o.get("used")),
             "spawnsUsedByOtherTeam": sum(1 for o in objs if o.get("team") and any(
                 k != str(o["team"]) for k in (o.get("usedByTeam") or {}))), "teams": teams}
    return objs, rows, check


#: The rows that can show where a team spawned: its players' vehicles (not their projectiles, effects or cameras).
SPAWN_KINDS = frozenset({"aircraft", "helicopter", "tank", "apc", "spaa", "truck", "ship", "boat"})
_AIR_SPAWN = re.compile(r"air|bomber|heli|plane")


def mission_line(objs: list[dict[str, Any]], game_mode: str) -> tuple[float, float] | None:
    """
    The battle's spawn line in the viewer's world (east, south) from the mission's spawn areas: from the centre of
    the side 1 (`t1_`) areas the battle's players began in to that of the side 2 areas, each area counted as often as
    tracks began in it (`used`; a mission may hold several spawn layouts, of which a battle uses one), a ground
    battle's tank spawns only (not its aircraft's). None without the mission's spawn areas (no mission file in the
    install) or where no track began in them.
    """
    acc: dict[int, list[float]] = {1: [0.0, 0.0, 0.0], 2: [0.0, 0.0, 0.0]}
    for o in objs:
        t = o.get("missionTeam", o.get("team"))
        if o.get("type") != "spawn" or o.get("source") != "mission" or t not in (1, 2) or not o.get("used"):
            continue
        if game_mode == "ground" and _AIR_SPAWN.search((o.get("name") or "").lower()):
            continue
        pts = o.get("points") or [o["position"]]
        w = float(o["used"])
        acc[t][0] += w * sum(p[0] for p in pts) / len(pts)
        acc[t][1] -= w * sum(p[2] for p in pts) / len(pts)
        acc[t][2] += w
    if not (acc[1][2] and acc[2][2]):
        return None
    c = {t: (v[0] / v[2], v[1] / v[2]) for t, v in acc.items()}
    return c[2][0] - c[1][0], c[2][1] - c[1][1]


def map_sides(data: list[dict[str, Any]], objs: list[dict[str, Any]], game_mode: str,
              teams: dict[str, Any]) -> dict[str, Any]:
    """
    Each row's map side (`mapSide` 1 / 2, `mapSideFrom`; mapside.py, the rule every 3DHeat converter and the
    viewer share): the two teams' spawns are their players' vehicles' first positions; the spawn line is the
    mission's own where the install has the mission file (`mission_line`), else the match's. The check: which
    team is side 1, and whether that agrees with which team began in the mission's side 1 spawn areas.
    """
    import numpy as np

    n = len(data)
    if not n:
        return {"rows": 0}
    team = [str(row.get("team") or "") for row in data]
    track = [str(row.get("track") or "") for row in data]
    time = np.array([row.get("time") if row.get("time") is not None else np.nan for row in data], dtype=float)
    x = np.array([row.get("x") if row.get("x") is not None else np.nan for row in data], dtype=float)
    z = np.array([row.get("z") if row.get("z") is not None else np.nan for row in data], dtype=float)
    east, south = mapside.world_ground(x, x, z, HINTS["axes"])
    line = mission_line(objs, game_mode)
    players = np.array([bool(row.get("isPlayer")) and row.get("kind") in SPAWN_KINDS for row in data])
    units = np.array([row.get("kind") in SPAWN_KINDS for row in data])
    mask = players
    side, fro = mapside.map_sides(None, track, team, east, south, time, None, line, mask)
    if not (side > 0).any():
        mask = units  # no player vehicles of both teams (a battle against AI): any unit's
        side, fro = mapside.map_sides(None, track, team, east, south, time, None, line, mask)
    for row, s, f in zip(data, side.tolist(), fro):
        row["mapSide"] = s
        row["mapSideFrom"] = f
    side1 = sorted({t for t, s in zip(team, side.tolist()) if s == 1})
    side2 = sorted({t for t, s in zip(team, side.tolist()) if s == 2})
    out: dict[str, Any] = {"line": "the mission's spawn areas used" if line else "the battle's first positions",
                           "side1": side1, "side2": side2, "spawnRows": "players" if mask is players else "units",
                           "rows": {"spawn": int((side > 0).sum()), "unknown": int((side == 0).sum())}}
    if line:
        held = mapside.orient(line)
        out["lineDeg"] = round(math.degrees(math.atan2(-line[1], line[0])) % 180.0, 1)
        out["held"] = "east" if abs(held[1]) <= abs(held[0]) * mapside._FLAT else "north"
        # The mission's side 1 spawns lie first along the line: they are map side 1 or 2.
        first = 1 if mapside.side_one_first((0.0, 0.0), line, line) else 2
        out["missionTeam1Side"] = first
        if teams.get("from") == "spawns" and side1 and len(side1) == 1:
            t1 = "2" if teams.get("swapped") else "1"
            out["agreesWithSpawnAreas"] = (side1[0] == t1) == (first == 1)
    return out


def objectives_table(rows: list[dict[str, Any]]):
    """The capture zones' states over time (see objectives.py): one row per replicated change."""
    import pyarrow as pa

    def col(k: str) -> list[Any]:
        return [row.get(k) for row in rows]

    return pa.table({
        "time": pa.array(col("time"), pa.float64()),
        "event": pa.array(col("event"), pa.string()),
        "zone": pa.array(col("zone"), pa.string()),
        "zoneId": pa.array(col("zoneId"), pa.int32()),
        "object": pa.array(col("object"), pa.string()),
        "owner": pa.array(col("owner"), pa.int32()),
        "progress": pa.array(col("progress"), pa.int32()),
        "x": pa.array(col("x"), pa.float32()),
        "y": pa.array(col("y"), pa.float32()),
        "z": pa.array(col("z"), pa.float32()),
        "fields": pa.array([json.dumps(f) if f is not None else None for f in col("fields")], pa.string()),
    })


def _scene(game: str | None, level: str) -> list[tuple[str, str, bool, list[float]]]:
    """The level's scene units (`gamedata/scenes/<level>_objects.blk` in `aces.vromfs.bin`): (unit class, unit type,
    placed dead, transform) of every `unit_loader` entity - the trams and rail wagons a level places."""
    import os

    from .install import find_game

    root = None if os.environ.get("HEAT3D_WT_NO_NAMES") else find_game(game)
    if root is None or not level:
        return []
    try:
        from .vromfs import Vromfs

        blk = Vromfs(Path(root) / "aces.vromfs.bin").blk(f"gamedata/scenes/{level.lower()}_objects.blk")
    except Exception:  # no scene file, or an unreadable one: the units keep their uid names
        return []
    out = []
    for e in blk.blocks:
        tm, cls = e.get("setting__tm"), e.get("setting__unit_class")
        if isinstance(tm, list) and len(tm) == 12 and cls:
            out.append((str(cls), str(e.get("setting__unitType") or ""), bool(e.get("setting__isDead")), tm))
    return out


def scene_units(r: Replay, all_lives: list[Life], game: str | None = None, near: float = 2.0,
                keep_every: float = 10.0) -> dict[str, Any]:
    """
    The level's own units (trams, rail wagons): a ground track without a unit entity of its own (or, in a client
    replay, with a vehicle-less `unit_loader` entity) whose first sample
    lies within `near` m of a scene unit (see `_scene`) is that unit - its class as the vehicle, kind `train`, type
    `tram`, `locomotive` or `wagon`, no team; one placed dead is a wreck from its first sample. The replay's
    `unit_loader+rail_wagon` entities carry no uid that could be read, so the place decides. Such a unit stands
    still unless pushed: of its samples only those that move it (0.05 m, 0.1 degrees) are kept, and one every
    `keep_every` seconds, so that thousands of equal samples do not stand for motion.
    """
    level = re.sub(r"\.bin$", "", Path(str(r.header.get("level") or "")).name)
    scene = _scene(game, level)
    matched = thinned = 0
    for life in all_lives:
        # A client replay gives each wagon its own entity (`unit_loader`, no vehicle); a server replay none.
        loader = life.unit is not None and life.unit.type == "unit_loader" and not life.unit.vehicle
        if not scene or life.kind != "ground" or (life.unit is not None and not loader) or life.user_id or not life.samples:
            continue
        s0 = life.samples[0]
        best = min(scene, key=lambda u: math.hypot(u[3][9] - s0.x, u[3][11] - s0.z))
        if math.hypot(best[3][9] - s0.x, best[3][11] - s0.z) > near:
            continue
        cls = best[0]
        life.vehicle, life.figure, life.team = cls, "train", ""
        life.type = "tram" if "tram" in cls else "locomotive" if "locomotive" in cls else "wagon"
        if best[2] and life.died is None:
            life.died = s0.t - 0.001
        matched += 1
        kept = [s0]
        for s in life.samples[1:-1]:
            a, b = _angles(kept[-1]) or (0, 0, 0), _angles(s) or (0, 0, 0)
            moved = math.dist((s.x, s.y, s.z), (kept[-1].x, kept[-1].y, kept[-1].z)) > 0.05 or any(
                abs((p - q + 180) % 360 - 180) > 0.1 for p, q in zip(a, b) if p is not None and q is not None)
            if moved or s.t - kept[-1].t >= keep_every:
                kept.append(s)
        if len(life.samples) > 1:
            kept.append(life.samples[-1])
        thinned += len(life.samples) - len(kept)
        life.samples = kept
    return {"level": level, "sceneUnits": len(scene), "matched": matched, "samplesDropped": thinned}


def _wreck_check(all_lives: list[Life]) -> dict[str, Any]:
    """Ground units' and ships' wrecks: how many, how long they stay (median, longest; s) and how far a tank's wreck
    moves after its death (99th percentile of its samples' distance from where it died, m)."""
    stay, moved = [], []
    for life in all_lives:
        if life.kind != "ground" or life.died is None:
            continue
        stay.append(life.end - life.died)
        if life.figure in ("tank", "spaa", "apc", "truck"):
            # From its first sample at or after the death (an enemy is often unseen for a while before it dies).
            at = next((q for q in life.samples if q.t >= life.died), life.samples[-1])
            moved += [math.dist((at.x, at.y, at.z), (q.x, q.y, q.z)) for q in life.samples if q.t > life.died + 5]
    stay.sort()
    moved.sort()
    return {"wrecks": len(stay), "stayMedianS": round(stay[len(stay) // 2], 1) if stay else None,
            "stayMaxS": round(stay[-1], 1) if stay else None,
            "tankWreckMovedP99M": round(moved[int(len(moved) * 0.99)], 2) if moved else None}


def _travel_check(all_lives: list[Life]) -> dict[str, Any]:
    """Ground units' heading against their direction of travel (moving at 2 m/s or more, samples under 4 s apart)."""
    diffs = []
    for life in all_lives:
        if life.kind != "ground":
            continue
        for a, b in zip(life.samples, life.samples[1:]):
            if not b.angles or b.angles[0] is None or not 0 < b.t - a.t <= 4:
                continue
            dx, dz = b.x - a.x, b.z - a.z
            if math.hypot(dx, dz) / (b.t - a.t) < 2:
                continue
            travel = math.degrees(math.atan2(dx, dz)) % 360
            diffs.append(abs((b.angles[0] - travel + 180) % 360 - 180))
    diffs.sort()
    if not diffs:
        return {}
    return {"samples": len(diffs), "medianDeg": round(diffs[len(diffs) // 2], 2),
            "within10Deg": round(sum(d <= 10 for d in diffs) / len(diffs), 3)}


def _step_speeds(table_rows: list[dict[str, Any]], limits: dict[str, float] | None = None) -> dict[str, Any]:
    """
    Per kind, the speed between consecutive rows of a track as the viewer
    joins them (m/s): median, 99th percentile, highest, and how many steps
    are faster than the kind can go (TOP_SPEED, above the slack).
    """
    tracks: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in table_rows:
        # Explosions and flak bursts are moments, not tracks; the camera jumps between views and vehicles.
        if row["track"] and row.get("kind") != "camera":
            tracks[row["track"]].append(row)
    by: dict[str, list[float]] = defaultdict(list)
    over: Counter = Counter()
    over_own: Counter = Counter()
    limits = limits or {}
    for track, rs in tracks.items():
        rs.sort(key=lambda row: row["time"])
        kind = rs[0]["kind"]
        dom = "weapon" if kind in ("missile", "rocket", "bomb", "torpedo", "payload", "jettisoned") else (
            "air" if kind in ("aircraft", "helicopter") else "ground")
        for a, b in zip(rs, rs[1:]):
            dt = b["time"] - a["time"]
            if dt <= 1e-3:
                continue
            d = math.dist((a["x"], a["y"], a["z"]), (b["x"], b["y"], b["z"]))
            by[kind].append(d / dt)
            if d > max(SLACK[dom], TOP_SPEED[dom] * dt):
                over[kind] += 1
            if track in limits and d > max(SLACK[dom], limits[track] * dt):
                over_own[kind] += 1
    out = {}
    for k, v in sorted(by.items()):
        v.sort()
        out[k] = {"steps": len(v), "median": round(v[len(v) // 2], 1), "p99": round(v[int(len(v) * 0.99)], 1),
                  "max": round(v[-1], 1), "faster than possible": over[k], "faster than its own limit": over_own[k]}
    return out


def _break_reasons(r: Replay, author_uids: set[int]) -> list[dict[str, Any]]:
    """Each track break with what it most likely is: a respawn or rearm point, the recording player's own aircraft
    moved by the game, or the client correcting a distant unit it had extrapolated."""
    out = []
    for b in r.breaks:
        again = sum(1 for o in r.breaks if o is not b and math.dist(o["to"], b["to"]) < 150)
        if again:
            why = "to a point other breaks also lead to: a respawn or rearm point"
        elif b["uid"] in author_uids:
            why = "the recording player's own aircraft, moved by the game (its own position in the packet moves too)"
        else:
            why = "a distant unit's position corrected after the client had extrapolated it"
        out.append({**b, "speed": round(b["distance"] / max(b["seconds"], 1e-3)), "reason": why})
    return out


def summary(r: Replay, all_lives: list[Life], table_rows: list[dict[str, Any]], check: dict[str, Any],
            all_units: list[Unit] | None = None, all_weapons: list[Weapon] | None = None,
            more: dict[str, Any] | None = None, names: vehicle_names.Names | None = None) -> dict:
    h = r.header
    roster = players(r)
    all_units = all_units or []
    all_weapons = all_weapons or []
    uids: dict[str, set[int]] = defaultdict(set)
    for life in all_lives:
        if life.user_id:
            uids[life.user_id].add(life.uid)
    keys = ("kills", "groundKills", "navalKills", "teamKills", "aiKills", "aiGroundKills", "aiNavalKills",
            "assists", "deaths", "captureZone", "damageZone", "score", "awardDamage", "missileEvades")
    plist = []
    for uid, p in roster.items():
        plist.append({"name": p.get("name", ""), "userId": uid, "team": str(p.get("team", "")),
                      "clanTag": p.get("clanTag", ""), "squad": p.get("squadId"), "country": p.get("country"),
                      "vehicles": p.get("vehicles", []), "uids": sorted(uids.get(uid, ())),
                      **{k: p.get(k) for k in keys if k in p}})
    plist.sort(key=lambda p: (p["team"], -(p.get("score") or 0)))
    lives_by_uid: dict[int, list[Life]] = defaultdict(list)
    for life in all_lives:
        lives_by_uid[life.uid].append(life)

    def who(uid: Any, pid: Any, t: float) -> str:
        return _who(r, lives_by_uid, uid, pid, t)

    kills = []
    for k in r.kills:
        kills.append({"time": round(k["t"], 3), "killer": who(k.get("killerUid"), k.get("killerPid"), k["t"]),
                      "killerVehicle": k.get("killerVehicle", ""), "victim": who(k.get("victimUid"), None, k["t"]),
                      "victimVehicle": (_life_at(lives_by_uid.get(k.get("victimUid"), []), k["t"]) or Life(0, "", 0, [])).vehicle,
                      "weapon": k.get("weapon", ""), "killerUid": k.get("killerUid"),
                      "victimUid": k.get("victimUid"), "crash": k.get("killerUid") == wrpl.NO_UID})
    air = [l for l in all_lives if l.kind == "air"]
    gnd = [l for l in all_lives if l.kind == "ground"]
    events = Counter(row["event"] for row in table_rows)
    start = datetime.fromtimestamp(h["startTime"], tz=timezone.utc).isoformat() if h.get("startTime") else None
    slot_list = [{"pid": pid, **v} for pid, v in sorted(r.slots.items())]
    by_eid = {e.eid: e for e in r.stream.entities}
    unit_list = []
    for u in all_units:
        e = u.entity
        tm = e.comps.get("transform")
        player = u.pid is not None and bool(r.slots.get(u.pid, {}).get("userId"))
        unit_list.append({"eid": e.eid, "uid": u.uid, "template": e.template, "vehicle": u.vehicle,
                          "vehicleName": names.lookup(u.vehicle, _folder(u))[0] if names else "",
                          "kind": u.kind, "type": u.type, "team": u.team, "pid": u.pid, "ai": not player,
                          "player": r.slots.get(u.pid, {}).get("name", "") if u.pid is not None else "",
                          "mission": u.mission, "created": round(e.t, 3),
                          "removed": round(e.destroyed, 3) if e.destroyed is not None else None,
                          "createdAt": tm["pos"] if isinstance(tm, dict) else None,
                          "skippedComponents": e.skipped})
    weapon_list = []
    for w in all_weapons:
        e = w.entity
        weapon_list.append({"eid": e.eid & 0x3FFFFF, "template": e.template, "kind": w.kind, "time": round(e.t, 3),
                            "removed": round(e.destroyed, 3) if e.destroyed is not None else None,
                            "release": w.release, "launcher": _label(w.launcher) if w.launcher else None,
                            "launcherUid": w.launcher.uid if w.launcher else None, "launcherDistance": w.distance,
                            "flightSamples": 0 if w.ballistic else len(w.track),
                            "lastSeen": [round(v, 2) for v in w.track[-1][1:4]] if w.track and not w.ballistic else None,
                            **({"ballisticImpact": [round(v, 2) for v in w.track[-1][1:4]]} if w.ballistic else {})})
    dists = sorted(w.distance for w in all_weapons if w.distance is not None)
    instruments: dict[str, list] = defaultdict(list)
    last: dict[int, float] = {}
    for t, d in r.cockpit:
        for k, v in d.items():
            if t - last.get(k, -1e9) >= 1.0:
                last[k] = t
                instruments[str(k)].append([round(t, 2), round(v, 4)])
    other = [k for k in r.seen_ids if k not in _READ_IDS]
    return {
        "format": "heat3d-wt-replay-match",
        "version": 2,
        "match": match_name(h),
        "map": h["map"],
        "level": h["level"],
        "mission": h["battleType"],
        "missionKey": h["locName"],
        "battleClass": h["battleClass"],
        "environment": h["environment"],
        "weather": h["visibility"],
        "sessionId": h["sessionId"],
        "server": h["server"],
        "replayVersion": h["version"],
        "flightLayout": r.layout,
        "files": [Path(f).name for f in r.files],
        "started": start,
        "timePlayed": r.results.get("timePlayed"),
        "replayEnd": round(r.end_ms / 1000.0, 3),
        "author": r.results.get("author"),
        "authorUserId": r.results.get("authorUserId"),
        "teams": sorted({p["team"] for p in plist if p["team"]}),
        "settings": _jsonable(r.settings),
        "sky": _jsonable(r.weather[0]) if r.weather else None,
        "players": plist,
        "slots": _jsonable(slot_list),
        "units": unit_list,
        "objects": _jsonable(list(r.objects.values())),
        "kills": kills,
        "hits": [{"time": round(x["t"], 3), "severity": x["severity"],
                  "attacker": who(x.get("uid"), x.get("pid"), x["t"]), "attackerVehicle": x.get("vehicle", ""),
                  "victim": who(x.get("victimUid"), None, x["t"])} for x in r.hits],
        "modulesDestroyed": [{"time": m["t"], "unit": who(m.get("uid"), None, m["t"]), "uid": m.get("uid"),
                              "part": m.get("part")} for m in r.part_kills],
        "weapons": weapon_list,
        "explosions": r.explosions,
        "flak": r.flak,
        "awards": r.awards,
        "detections": [{"time": d["t"], "a": who(d.get("a"), None, d["t"]), "b": who(d.get("b"), None, d["t"])}
                       for d in r.detections],
        "unitStates": [{**s, "unit": who(s.get("uid"), None, s["t"])} for s in r.unit_states],
        "authorInstruments": {"known": {str(k): {"name": v[0], "unit": v[1], "check": v[2]}
                                        for k, v in sorted(INSTRUMENTS.items()) if str(k) in instruments},
                              "notNamed": sorted(int(k) for k in instruments if int(k) not in INSTRUMENTS),
                              "series": dict(instruments)},
        "triggers": [{"time": x["t"], "action": x.get("action", ""), "words": x["words"], "raw": x["raw"]}
                     for x in r.triggers],
        "hints": [{"time": x["t"], "words": x["words"]} for x in r.hints],
        "missionProgress": [{"time": x["t"], **{k: v for k, v in x.items() if k != "t"}} for x in r.progress],
        "camera": _thin(r.camera, 0.25),
        "trackBreaks": _break_reasons(r, {l.uid for l in all_lives if l.user_id and l.user_id == str(r.results.get("authorUserId"))}),
        "chat": [{"time": round(c["t"], 3), "sender": c.get("sender", ""), "text": c.get("text", "")}
                 for c in r.chat],
        "results": _jsonable(r.results),
        "counts": {
            "rows": len(table_rows),
            "events": dict(events),
            "aircraftUids": len({l.uid for l in air}),
            "groundUids": len({l.uid for l in gnd}),
            "lives": len(all_lives),
            "identified": sum(1 for l in all_lives if l.player),
            "withVehicle": sum(1 for l in all_lives if l.vehicle),
            "fromEntities": sum(1 for l in all_lives if l.unit is not None),
            "kinds": dict(Counter(l.figure for l in all_lives)),
            "aircraftSamples": sum(len(l.samples) for l in air),
            "groundSamples": sum(len(l.samples) for l in gnd),
            "aircraftHz": _rate(all_lives, "air"),
            "groundHz": _rate(all_lives, "ground"),
            "entities": len(r.stream.entities),
            "entityTemplates": dict(Counter(e.template for e in r.stream.entities)),
            "replicatedComponents": {f"{k[0]} {k[1]}": n for k, n in Counter(
                ((by_eid[eid].template if eid in by_eid else "?"), comp)
                for _, eid, comp, _, _, _ in r.stream.replications).most_common()},
            "replicatedNotRead": sum(1 for x in r.stream.replications if x[4] is None),
            "entityMessages": len(r.stream.messages),
            "weapons": len(all_weapons),
            "weaponsWithFlight": sum(1 for w in all_weapons if len(w.track) >= 2 and not w.ballistic),
            "bombsBallistic": sum(1 for w in all_weapons if w.ballistic),
            "packets": dict(r.packets),
            "unreadPackets": dict(r.problems),
            "droppedSamples": dict(r.dropped),
            "messageIds": dict(sorted(r.seen_ids.items())),
            "messageIdsNotRead": {k: r.seen_ids[k] for k in sorted(other)},
        },
        "vehicleNames": {"source": names.source if names else "",
                         "language": vehicle_names.LANGUAGE.strip("<>") if names else "",
                         "note": "read from the game's own localisation in your install when converting; "
                                 "not part of the converter"},
        "selfCheck": {
            **check,
            **(more or {}),
            "weaponLauncherDistanceMedian": dists[len(dists) // 2] if dists else None,
            "weaponsWithLauncher": len(dists),
            "groundHeadingVsTravel": _travel_check(all_lives),
            "packedGroundHeight": r.packed_height,
            "flightPacketsRetimed": r.retimed,
            "aircraftSamplesRetimed": r.releaded,
            "stepSpeed": _step_speeds(table_rows, {_track(l): l.limit for l in all_lives}),
            "trackBreaks": len(r.breaks),
        },
        "conventions": {
            "axes": "metres; x east, y up, z north (the game's own); the table's hints mirror z for the viewer",
            "time": "seconds of the replay's own clock",
            "life": "uid#n: a unit's track, cut where its entity changes, it jumps (respawn) or is long unseen; "
                    "w<hex>: a weapon's flight",
            "track": "what the viewer draws as one thing: '<player or unit> #<hex>', one per life or weapon flight",
            "alive": "0 for samples after a unit's death (its wreck), for at most 60 s or until its entity is removed; "
                     "a ground unit's samples after that are dropped (counts.droppedSamples)",
            "player": "a player's name from the entity stream's player slot, else the kill and hit records; "
                      "AI units '<VehicleName> #<uid>', 'uid <n>' when nothing names it",
            "VehicleName": "the vehicle's full English name from the game's localisation in your install "
                           "(VehicleShortName the short one, VehicleNameKey its key); the vehicle id where the "
                           "game has no name for it or no install was found",
            "ai": "true for every unit no player account drives (mission units, AI aircraft, ground targets, ships, "
                  "AA guns); isPlayer the opposite; for a weapon, its launcher's; empty when unknown",
            "match": "the match id (as 'match' here), on every row",
            "roll": "degrees, right wing down positive (the flight model's own sign is the opposite; checked against "
                    "the recording player's turns, selfCheck.aircraftAttitude)",
            "extrapolated": "an aircraft sample that is the client's dead reckoning (straight on at the last received "
                            "velocity, turning at the last received rates), not a state it received",
            "moved": "how far the smoother moved the sample (m); xRaw/yRaw/zRaw and headingRaw/pitchRaw/rollRaw "
                     "are the replay's own values (roll in the table's sign); selfCheck.deadReckoning",
            "explosion": "rows of explosions (0xD08E) and flak bursts (event flak) at their position, kind 'effect', "
                         "no track; what burst in effect, its calibre where one gun on the shell's line fits",
            "kind": "aircraft, helicopter, tank, apc, spaa, truck, ship, boat, structure; weapons missile, rocket, bomb, "
                    "torpedo, payload, jettisoned",
            "type": "the game's own type where the results name it (fighter, destroyer, gun_boat), else the kind",
            "speed": "m/s over about two seconds of the track (derived, not in the replay)",
            "heading": "compass degrees, clockwise from north",
            "hits": "rows at the position of the unit hit; 'other' is who hit it, 'weapon' their vehicle",
            "module": "rows at the unit when one of its parts was damaged, knocked out (moduleState out) or worked again "
                      "(repaired): partName, partGroup, partHealth 0..1 after it, 'other' whose hit did it",
            "repair": "rows of an aircraft made whole on an airfield (the message every unit gets as it spawns is left "
                      "out); a part repaired in the field is a module row",
            "module_destroyed": "rows at the unit; 'weapon' the part's number, 'other' who last hit the unit "
                                "within 5 s before (empty when no hit record is that close)",
            "hitOutcome": "shot rows on ground units: what the hit did - kill, critical, penetration or "
                          "nonpenetration (bounced or stopped) - from the bits of the UnitOnHit message sent with it "
                          "(hitFlags, raw: 0x20 a projectile's hit, 0x01 through, 0x02 critical, 0x04 destroyed, "
                          "0x08 heavy damage); hitShell the hit's shell signature (hex, raw)",
            "ammoType": "shot rows: the ammunition - APFSDS, APDS, HE, HEAT-FS, ATGM... where a kill names the "
                        "shooter's slot, else explosive (the hit burst) or kinetic; ammoName the shell's id "
                        "(125mm_3bm46), ammoSlot the gun's 'weapon/slot' from its reloads, calibre in mm from the "
                        "install's weapon files (README: Hit outcomes)",
            "hitLocalX": "shot rows: the hit point on the unit hit, in its own frame as the replay sends it (m; "
                         "hitLocalX forward, hitLocalY up, hitLocalZ right): aircraft and ships as sent (cm), "
                         "ground units' read as a 16-bit fraction of 50 m and kept only within 6 m of the unit (rows "
                         "farther out have none); hitDirX/Y/Z the way "
                         "the shot travelled (shooter to hit point, a unit vector) "
                         "in the same frame, by the unit's attitude at the hit; otherVehicle and otherLife the unit "
                         "hit's vehicle id and life; hitPart the damage-model part hit as the "
                         "message sends it before the point, one or two bytes little-endian (the part number: bits 1-6 "
                         "of the first byte, and when its bit 7 is set the second byte's low seven bits above them; "
                         "the place in the game's list of part names from config/damagemodelparts.blk); hitFlag its "
                         "second byte (0 for a one-byte part)",
            "fire_on": "a vehicle catches fire (fire_off: that fire is out), at the vehicle; fireId its two ids "
                       "('first:node'), fireKind the kind the game sends (a number; names not known), "
                       "fireLocalX/Y/Z where it burns in the vehicle's frame (m; forward, up, right) when the "
                       "message that lit it says; a wreck burns on after its death; selfCheck.fires. fire_start "
                       "and fire_stop are gun bursts, not fires",
            "launch": "rows at the launcher, the nearest unit within 300 m and 1.5 s of the release point",
            "impact": "a weapon's last sample when its entity was removed within 3 s after it",
            "vx": "vx, vy, vz: an aircraft's velocity as its flight entry sends it (m/s, the game's axes; speeds over "
                  "500 m/s read 500); selfCheck.flightEntries",
            "engine": "off, starting, running, dead (all engines', '/'-joined when they differ); afterburner 0-1; "
                      "engineCondition a byte sent only after the engine was hit",
            "ammo": "the recording player's rounds left per weapon, in its preset's order (everyone's, as last "
                    "refreshed, in the flight sidecar)",
            "throttle": "the recording player's aircraft only: 0-1.1 from its cockpit (1.1 war emergency power or "
                        "afterburner), else the flight entry's fifteenths; elevator, aileron, rudder -1..1 from the "
                        "flight entry (elevator positive pulling, aileron positive rolling right)",
            "ias": "the recording player's own instruments: ias and vario m/s, fuel, manifoldPressure atm, gear 0-1 "
                   "(1 down), oilTemperature, headTemperature; authorInstruments names every instrument",
        },
    }


_REFLECTION = {wrpl.SLOTS: "ReflectionData", wrpl.REDUNDANT_SLOTS: "RedundancyReflectionData"}
#: Replicated object kinds (an object id's top 5 bits) that are read: 14 player slots, 15 teams.
_SLOT_KIND, _TEAM_KIND = 14, 15


def entity_message_classes(r: Replay) -> dict[str, Any]:
    """The entity messages (0x20) by class number (see ecs.message_classes): how many, to which templates, how long."""
    width, classes = ecs.message_classes(r.stream.messages)
    by_eid = {e.eid: e for e in r.stream.entities}
    out: dict[str, dict[str, Any]] = {}
    for (t, eid, rest), cls in zip(r.stream.messages, classes):
        c = out.setdefault(str(cls), {"count": 0, "templates": Counter(), "bytes": Counter(), "first": round(t, 3)})
        c["count"] += 1
        e = by_eid.get(eid)
        c["templates"][e.template if e else ""] += 1
        c["bytes"][len(rest)] += 1
    for c in out.values():
        c["templates"] = dict(c["templates"].most_common(5))
        c["bytes"] = dict(c["bytes"].most_common(5))
    return {"classBits": width, "messages": len(classes),
            "classes": dict(sorted(out.items(), key=lambda kv: -kv[1]["count"]))}


#: A team's tickets falling to 0 from more than this share of their most in one step: its last
#: vehicles lost at once (no one left to spawn), not a bleed.
_DESTRUCTION_STEP = 0.1


def ticket_end(board: dict[str, Any] | None) -> dict[str, Any] | None:
    """
    How the battle ended, from the teams' tickets at the end (`scoreboard`:
    field 3, `ticketsLikely`, and field 2, the capture zones a team holds).
    The battle is over for a team whose tickets are 0 while the other's are
    not: that team lost. Checked on every client replay of the user's whose
    results say the outcome (53 of 53 agree) and seen on every server replay
    sampled (150 of 150 end with one team at 0). How the loser's tickets
    went: to 0 in one step from more than a tenth of their most -
    `destruction` (its last vehicles lost, no one left to spawn); bled down
    while the winner held zones - `capture`; otherwise `tickets` (lost to
    kills). Both teams above 0 at the end: a battle left before its end, or
    decided by time - None here (see `battle_result`).
    """
    teams = (board or {}).get("teams") or {}
    last = {k: v[-1] for k, v in teams.items() if v}
    if len(last) != 2 or any(len(row) < 4 or row[2] is None for row in last.values()):
        return None
    zero = [k for k, row in last.items() if row[2] == 0]
    if len(zero) != 1:
        return {"tickets": {k: row[2] for k, row in last.items()}, "zones": {k: row[3] for k, row in last.items()},
                "winner": None, "endReason": None}
    loser = zero[0]
    winner = next(k for k in last if k != loser)
    series = [row[2] for row in teams[loser] if len(row) > 2 and row[2] is not None]
    peak = max(series) if series else 0
    before = next((v for v in reversed(series) if v), 0)
    if peak > 0 and before > _DESTRUCTION_STEP * peak:
        reason = "destruction"
    elif (last[winner][3] or 0) > 0:
        reason = "capture"
    else:
        reason = "tickets"
    return {"tickets": {k: row[2] for k, row in last.items()}, "zones": {k: row[3] for k, row in last.items()},
            "winner": winner, "endReason": reason}


def battle_result(r: Replay, roster: dict[str, dict[str, Any]], board: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    Who won, where the replay says: the results' `status` (`success` or
    `fail`) is the author's own outcome, so the author's team won or lost and
    the other of the two teams the reverse. Server replays carry `success`
    and no author; they, and client replays without a status, are decided by
    the tickets at the end (`ticket_end`), which also says how the battle
    ended (`endReason`: `destruction`, `capture`, `tickets`; `time` where the
    status names a winner whose tickets were both above 0 and the winner's
    the more). A client replay left before the end says neither; then
    `winner` is None. The replay holds no installed modifications either: the
    results list each player's vehicles by name and type only.
    """
    status = str(r.results.get("status") or "")
    author = str(r.results.get("authorUserId") or "")
    team = str((roster.get(author) or {}).get("team") or "")
    teams = sorted({str(p.get("team")) for p in roster.values() if p.get("team") not in (None, "", 0, "0")})
    winner, source = None, None
    if status in ("success", "fail") and team and len(teams) == 2 and team in teams:
        winner = team if status == "success" else next(t for t in teams if t != team)
        source = "results.status"
    end = ticket_end(board)
    reason = None
    if end and end["winner"] and (len(teams) != 2 or end["winner"] in teams):
        if winner is None:
            winner, source = end["winner"], "tickets"
        if end["winner"] == winner:
            reason = end["endReason"]
    elif end and winner and end["tickets"].get(winner) is not None:
        other = [v for k, v in end["tickets"].items() if k != winner and v is not None]
        if other and end["tickets"][winner] > max(other):
            reason = "time"
    return {"winner": winner, "status": status or None, "authorTeam": team or None, "teams": teams,
            "source": source, "endReason": reason}


def scoreboard(r: Replay) -> dict[str, Any]:
    """
    The battle's scoreboard over time from the replicated objects (0xF02D,
    0xF0AA; each message carries the fields that changed): per player slot
    its statistics (`wrpl.slot_stats`) each time they change, per team its
    score (field 7, a float: at the end equal to the sum of its players'
    scores in the results, 4 teams of 4 checked), field 3 (u16; likely the
    tickets left: lower for the team that lost more, 0 for the naval
    battle's losing side) and field 2 (u16, not known). Returns the series and
    the check of every player's last values against the results.
    """
    merged: dict[int, dict[int, bytes]] = defaultdict(dict)
    by_slot: dict[int, dict[str, Any]] = {}
    teams: dict[int, list[list]] = defaultdict(list)
    last: dict[int, Any] = {}
    for t, _, oid, _, fields, _ in r.reflection:
        kind, index = oid >> 11, oid & 0x7FF
        if kind not in (_SLOT_KIND, _TEAM_KIND) or not fields:
            continue
        merged[oid].update(fields)
        f = merged[oid]
        if kind == _SLOT_KIND:
            stats = wrpl.slot_stats(f)
            if stats and stats != last.get(oid):
                last[oid] = stats
                slot = by_slot.setdefault(index, {"slot": index, "series": []})
                slot["series"].append({"time": round(t, 3), **stats})
        else:
            score = struct.unpack("<f", f[7][:4])[0] if len(f.get(7, b"")) >= 4 else None
            row = [round(score, 1) if score is not None else None,
                   int.from_bytes(f[3][:2], "little") if len(f.get(3, b"")) >= 2 else None,
                   int.from_bytes(f[2][:2], "little") if len(f.get(2, b"")) >= 2 else None]
            if row != last.get(oid):
                last[oid] = row
                teams[index].append([round(t, 3), *row])
    for index, p in by_slot.items():
        p.update({k: v for k, v in r.slots.get(index, {}).items() if k in ("name", "userId", "team")})
    # The last values against the results.
    results = {p["name"]: {**p, "squad": p.get("squadId")} for p in players(r).values()}
    check: dict[str, list[int]] = {}
    for p in by_slot.values():
        res = results.get(p.get("name", ""))
        if not res or not p["series"]:
            continue
        end = p["series"][-1]
        for k, v in end.items():
            if k == "time" or k not in res:
                continue
            c = check.setdefault(k, [0, 0])
            c[1] += 1
            c[0] += int(v == (res.get(k) or 0))
    return {"players": sorted(by_slot.values(), key=lambda p: p["slot"]),
            "teams": {str(k): v for k, v in sorted(teams.items()) if k},
            "teamColumns": ["time", "score", "ticketsLikely", "field2"],
            "check": {k: f"{a} of {b}" for k, (a, b) in sorted(check.items())}}


#: Message ids this converter reads (the rest is counted under messageIdsNotRead).
_READ_IDS = {"2", "3", "0", "1", "6/0x24", "6/0x25", "6/0x26"} | {
    f"4/{m:#06x}" for m in (wrpl.KILL, wrpl.CRITICAL, wrpl.SEVERE, wrpl.SLOTS, wrpl.REDUNDANT_SLOTS, wrpl.GROUND_CLIENT,
                            wrpl.GROUND_SERVER,
                            wrpl.COCKPIT, wrpl.OBJECTS, *wrpl.SHELLS, *_MORE)} | {
    f"4/unit/{m:#06x}" for m in (0xF0E9, 0xF133, 0xD047, 0xF13E, 0xF031, 0xD041, 0xD0FE, *UNIT_EVENTS)}


def _folder(u: Unit | None) -> str:
    """A unit's folder in the game ("ships", "tankModels"), which some localisation keys carry."""
    return u.entity.class_name.rpartition("/")[0] if u else ""


def name_vehicles(all_lives: list[Life], names: vehicle_names.Names) -> dict[str, Any]:
    """Gives each life its vehicle's names (see names.py). Returns which vehicles the game names and which not."""
    named, unnamed = set(), set()
    for life in all_lives:
        if not life.vehicle or life.vehicle == "dummy_plane":
            continue
        full, short, key = names.lookup(life.vehicle, _folder(life.unit))
        life.vehicle_name, life.vehicle_short, life.vehicle_key = full, short, key
        (named if full else unnamed).add(life.vehicle)
    return {"vehicles": len(named) + len(unnamed), "named": len(named), "notNamed": sorted(unnamed)}


def _identity_check(table_rows: list[dict[str, Any]], roster: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Rows of the results' players against the ai flag (must all be ai false), and the AI ground units and ships."""
    names = {p.get("name") for p in roster.values() if p.get("name")}
    rows_ = [row for row in table_rows if row.get("track") and row.get("uid") is not None]
    of_players = [row for row in rows_ if row["player"] in names]
    ground = [row for row in rows_ if row["kind"] in ("tank", "apc", "spaa", "truck", "ship", "boat", "structure")]
    return {"playerNames": len(names),
            "playerNamesWithRows": len({row["player"] for row in of_players}),
            "rowsOfPlayersAi": sum(1 for row in of_players if row["ai"]),
            "rowsOfPlayersNotAi": sum(1 for row in of_players if not row["ai"]),
            "rowsAiNotAPlayerName": sum(1 for row in rows_ if row["ai"] and row["player"] not in names),
            "rowsNotAiNotAPlayerName": sum(1 for row in rows_ if not row["ai"] and row["player"] not in names),
            "groundAndShipRows": len(ground), "groundAndShipRowsAi": sum(1 for row in ground if row["ai"])}


def _flight_check(r: Replay, all_lives: list[Life], author: str) -> dict[str, Any]:
    """
    The flight entries' decoded fields against what else the replay says: the
    sent velocity against the step between the received samples before and
    after (direction in degrees, speed as a ratio; under 500 m/s), the
    recording player's ammunition against its cockpit counters, and an
    engine "dead" against the kill records and the track's end.
    """
    entries = flight_entries(r)
    out: dict[str, Any] = {}
    for who in ("author", "others"):
        angles: list[float] = []
        ratios: list[float] = []
        for life in all_lives:
            if life.kind != "air" or (who == "author") != (bool(author) and life.user_id == author):
                continue
            ss = life.samples
            for a, b, c in zip(ss, ss[1:], ss[2:]):
                x = entries[b.entry] if 0 <= b.entry < len(entries) else None
                if x is None or a.extrapolated or b.extrapolated or c.extrapolated or not 0 < c.t - a.t < 0.6:
                    continue
                raw_a, raw_c = a.raw or (a.x, a.y, a.z), c.raw or (c.x, c.y, c.z)
                d = [(raw_c[k] - raw_a[k]) / (c.t - a.t) for k in range(3)]
                sd, sv = math.hypot(*d), math.hypot(*x[0])
                if sd < 30 or sv <= 0 or sv >= 499:
                    continue
                cos = sum(d[k] * x[0][k] for k in range(3)) / (sd * sv)
                angles.append(math.degrees(math.acos(max(-1.0, min(1.0, cos)))))
                ratios.append(sv / sd)
        angles.sort()
        ratios.sort()
        out[f"velocity_{who}"] = {
            "samples": len(angles),
            "angleMedian": round(angles[len(angles) // 2], 3) if angles else None,
            "angle90": round(angles[int(len(angles) * 0.9)], 3) if angles else None,
            "speedRatioMedian": round(ratios[len(ratios) // 2], 4) if ratios else None}
    # The recording player's rounds against its cockpit's counters, one tick later.
    counters = [(t, sorted(v for k, v in d.items() if 330 <= k <= 345)) for t, d in r.cockpit]
    counters = [c for c in counters if c[1]]
    times = [c[0] for c in counters]
    same = total = 0
    for life in all_lives:
        if not (author and life.user_id == author and life.kind == "air"):
            continue
        for s in life.samples:
            x = entries[s.entry] if 0 <= s.entry < len(entries) else None
            if x is None or not x[3] or not times:
                continue
            i = bisect.bisect_right(times, s.t + 0.6) - 1
            if i < 0:
                continue
            total += 1
            guns = sorted(x[3])[-len(counters[i][1]):]
            same += guns == [round(v) for v in counters[i][1]]
    out["authorAmmoVsCockpit"] = {"samples": total, "equalOneTickLater": same}
    # An engine "dead": is the aircraft killed, or does its track end, soon after?
    kills: dict[int, list[float]] = defaultdict(list)
    for k in r.kills:
        kills[k.get("victimUid")].append(k["t"])
    dead = Counter()
    for life in all_lives:
        if life.kind != "air":
            continue
        first = next((s.t for s in life.samples if 0 <= s.entry < len(entries) and entries[s.entry]
                      and any(e[0] == 8 for e in entries[s.entry][2])), None)
        if first is None:
            continue
        dead["lives"] += 1
        if any(first - 5 <= t <= life.end + 5 for t in kills.get(life.uid, [])):
            dead["killed"] += 1
        elif life.end - first <= 120:
            dead["trackEndsWithin120s"] += 1
        else:
            dead["fliesOn"] += 1
    out["engineDead"] = dict(dead)
    return out


def _attitude_check(all_lives: list[Life], author: str, everyone: bool = False) -> dict[str, Any]:
    """
    The aircraft attitude against the flight path, on the recording player's
    own aircraft (which the client does not extrapolate; `everyone`: on every
    aircraft, for a server replay, whose aircraft are all the server's own and
    which has no recording player): heading against the
    direction of travel, pitch against the climb angle, and in clear turns
    (turning at 6 deg/s or more, banked 20 to 80 deg) whether the roll's sign
    is the turn's (right wing down in a right turn).
    """
    head, pitch, agree, disagree = [], [], 0, 0
    for life in all_lives:
        if life.kind != "air" or not (everyone or (author and life.user_id == author)):
            continue
        ss = [s for s in life.samples if (life.died is None or s.t <= life.died) and not s.extrapolated]
        for a, b, c in zip(ss, ss[1:], ss[2:]):
            if not (0.15 < b.t - a.t < 0.6 and 0.15 < c.t - b.t < 0.6):
                continue
            dx, dy, dz = c.x - a.x, c.y - a.y, c.z - a.z
            hv = math.hypot(dx, dz)
            if hv / (c.t - a.t) < 40:
                continue
            at = _attitude(b)
            if at is None:
                continue
            travel = math.degrees(math.atan2(dx, dz))
            if abs(at[4]) < 60:
                head.append(abs((at[3] - travel + 180) % 360 - 180))
                pitch.append(abs(at[4] - math.degrees(math.atan2(dy, hv))))
            t1 = math.degrees(math.atan2(b.x - a.x, b.z - a.z))
            t2 = math.degrees(math.atan2(c.x - b.x, c.z - b.z))
            rate = ((t2 - t1 + 180) % 360 - 180) / ((c.t - a.t) / 2)
            if abs(rate) >= 6 and 20 <= abs(at[5]) <= 80:
                if (rate > 0) == (at[5] > 0):
                    agree += 1
                else:
                    disagree += 1
    head.sort()
    pitch.sort()
    return {"samples": len(head), "headingVsTravelMedianDeg": round(head[len(head) // 2], 2) if head else None,
            "pitchVsClimbMedianDeg": round(pitch[len(pitch) // 2], 2) if pitch else None,
            "turnsRollRightWingDownAgrees": agree, "turnsRollDisagrees": disagree}


def name_weapons(data: list[dict[str, Any]], arms: vehicle_names.Weapons) -> dict[str, Any]:
    """Kill and death rows' weapon (an ammunition, bomb or missile id) in the install's English (`weaponName`)."""
    named, unnamed = set(), set()
    for row in data:
        if row.get("event") in ("kill", "death") and row.get("weapon"):
            name = arms.lookup(row["weapon"])[0]
            row["weaponName"] = name
            (named if name else unnamed).add(row["weapon"])
    return {"source": arms.source, "named": len(named), "notNamed": sorted(unnamed)}


def _hit_replay(m: UnitMessage, arms: vehicle_names.Weapons) -> dict[str, Any]:
    """0xD0FE: its texts, and the weapon (the text with a blk path) and ammunition (the text after it) named."""
    texts = wrpl.read_projectile_hit_replay(m.body)
    out: dict[str, Any] = {"time": round(m.t, 3), "uid": m.uid, "texts": texts}
    for i, x in enumerate(texts):
        if x.lower().endswith(".blk"):
            out["weapon"] = x.rpartition("/")[2][:-4]
            out["weaponName"], out["weaponShortName"] = arms.lookup(x)
            if i + 1 < len(texts):
                out["ammo"] = texts[i + 1]
                out["ammoName"], out["ammoShortName"] = arms.lookup(texts[i + 1])
            break
    return out


def convert(paths: list[Path], out: Path, game: str | None = None, smoothing: bool = True,
            names: vehicle_names.Names | None = None,
            weapon_names: vehicle_names.Weapons | None = None,
            missions: vehicle_names.Missions | None = None) -> tuple[Path, Path]:
    """
    One battle's replay file(s) into `<out>/<map>/<match>.parquet` (`<match>` is
    `<map>_<difficulty>_<mode>_<start>_<session>`, see `match_name`) and
    `.match.json`. `game`: the War Thunder folder whose localisation names the
    vehicles (found by itself when not given); `smoothing`: re-place other
    units' dead-reckoned samples and smooth their received ones (see `_smooth`).
    """
    import pyarrow.parquet as pq

    r = read(paths, game)
    all_units = units(r)
    all_lives = lives(r, all_units)
    roster = players(r)
    check = identify(r, all_lives, roster)
    scenery = scene_units(r, all_lives, game)
    names = names if names is not None else vehicle_names.load(game)
    more: dict[str, Any] = {"vehicleNames": name_vehicles(all_lives, names), "vehicleSwitch": end_abandoned(all_lives),
                            "sceneUnits": scenery}
    for life in all_lives:
        if life.figure == "train" and not life.vehicle_name:
            # No English name in the install: the id read as words (`germ_railway_tram_a` -> "Railway tram A").
            words = re.sub(r"^[a-z]{2,5}_", "", life.vehicle).split("_")
            words = [w.upper() if len(w) == 1 and i else w for i, w in enumerate(words)]
            life.vehicle_name = " ".join(words)[:1].upper() + " ".join(words)[1:]
    author = str(r.results.get("authorUserId") or "")
    more["deadReckoning"] = smooth(all_lives, author, smoothing)
    server = bool(r.header.get("server"))
    more["aircraftAttitude"] = _attitude_check(all_lives, author, everyone=server)
    if server:
        more["aircraftAttitude"]["checked"] = "every aircraft (a server replay)"
    results = r.results.get("player") or []
    results = results if isinstance(results, list) else [results]
    more["players"] = {"inResults": sum(1 for p in results if isinstance(p, dict)), "inSlots": len(r.slots),
                       "roster": len(roster), "notInResults": sum(1 for p in roster.values() if p.get("notInResults")),
                       "resultsWithoutUserId": sum(1 for p in results if isinstance(p, dict) and not p.get("userId"))}
    more["flightEntries"] = _flight_check(r, all_lives, author)
    all_weapons = weapons(r, all_lives)
    msgs = unit_messages(r)
    rpm = rpm_series(msgs)
    arms_install = arsenal.Arsenal.from_game(game)
    install_parts = damage_parts.PartOrder.from_game(game, arms_install.archive)
    damage_parts.keep_archive(install.find_game(game))
    # The fires first: each names its part both ways, which tells which part lists this replay numbers its parts
    # by (`choose_numbering`); the game's names (hitPartName, fireNode, partName) only where that is known.
    lists = _fire_lists(r)
    parts, numbering = choose_numbering(r, all_lives, lists[0], install_parts, game)
    fires, more["fires"] = fire_rows(r, all_lives, parts, lists)
    parts.install_index = {n: i for i, n in enumerate(install_parts.global_list())} if numbering["named"] else {}
    launched: dict[int, list[float]] = defaultdict(list)  # each unit's launches (rockets, missiles, bombs, torpedoes)
    for w in all_weapons:
        if w.launcher is not None:
            launched[w.launcher.uid].append(w.entity.t)
    for ts in launched.values():
        ts.sort()
    extra, more["unitMessages"] = unit_rows(r, msgs, all_lives, arms_install, parts, launched)
    more["turretLimit"] = limit_turrets(all_lives, extra, arms_install)
    more["unitMessages"].update(shooters=_shooter_check(r, msgs), deaths=_death_check(r, msgs),
                                rpm=_rpm_check(r, rpm, all_lives),
                                withEntity=sum(1 for m in msgs if m.entity is not None), messages=len(msgs))
    more["damageParts"] = {"install": bool(install_parts), "fromPacks": install_parts.res_root is not None,
                           "vehicles": sum(1 for p in parts._parts.values() if p), "kept": install_parts.save(),
                           "gameNumbering": numbering}
    cam, more["camera"] = camera_rows(r, all_lives)
    views, more["unitCameras"] = unit_views(msgs)
    data = rows(r, all_lives, all_weapons, rpm, extra + fires + cam, views, parts)
    more["bursts"] = burst_calibres(data, arms_install)
    board = scoreboard(r)
    result = battle_result(r, roster, board)
    eco = economy.Economy.from_game(game, arms_install)
    econ = economy.annotate(data, eco, difficulty(r.header), lives=all_lives, kills=r.kills, hits=r.hits,
                             detections=r.detections, board=board, fired=shots_fired(msgs), where=_at_time,
                             label=_label)
    # Each tank main-gun shot's line, target and outcome (aiming.py), its path checked against the level's ground.
    shots_aimed, more["aim"] = aiming.salvo_rows(data, arms_install, author,
                                                 level_heights(r.header.get("level") or "", game))
    data.extend(shots_aimed)
    # The outcome contract (the viewer's data-formats page): one battle, so it is round 1, and
    # the round's outcome is the match's. After the economy, so its reward rows carry it too.
    for row in data:
        row["round"] = 1
        if result["winner"]:
            t = str(row.get("team") or "")
            row["won"] = (1 if t == result["winner"] else 0) if t in result["teams"] else None
            row["matchWon"] = row["won"]
            row["roundEndReason"] = result["endReason"] or ""
    more["turretsVsShots"] = _turret_check(data, all_lives)
    more["turretsVsShotsRaw"] = _turret_check(data, all_lives, raw=True)
    more["turretVsView"] = _turret_view_check(all_lives)
    more["wrecks"] = _wreck_check(all_lives)
    arms = weapon_names if weapon_names is not None else vehicle_names.load_weapons(game)
    more["weaponNames"] = name_weapons(data, arms)
    more["identity"] = _identity_check(data, roster)
    name = match_name(r.header)
    folder = Path(out) / (r.header["map"] or "unknown")
    folder.mkdir(parents=True, exist_ok=True)
    tpath = folder / f"{name}.parquet"
    jpath = folder / f"{name}.match.json"
    pq.write_table(messages_table(r, msgs), folder / f"{name}.messages.parquet", compression="zstd")
    pq.write_table(flight_table(r), folder / f"{name}.flight.parquet", compression="zstd")
    doc = summary(r, all_lives, data, check, all_units, all_weapons, more, names)
    doc["battle"] = battle_mode(r, missions if missions is not None else vehicle_names.load_missions(game))
    doc["difficulty"], doc["gameMode"] = doc["battle"]["difficulty"], doc["battle"]["gameMode"]
    doc["projectileHitReplays"] = [_hit_replay(m, arms) for m in msgs if m.mid == 0xD0FE]
    doc["scoreboard"] = board
    doc["result"] = result
    doc["economy"] = econ
    doc["entityMessages"] = entity_message_classes(r)
    doc["selfCheck"]["scoreboardVsResults"] = doc["scoreboard"].pop("check")
    for k in doc["kills"]:
        k["weaponName"] = arms.lookup(k.get("weapon") or "")[0]
    doc["objectives"], zone_rows, doc["selfCheck"]["objectives"] = objectives(r, all_lives, doc, game)
    # What helped or hindered the guns (crew and parts hurt or knocked out): a side file, never rows of the table.
    # Written also when empty: the file says the battle was read for them and nothing was wrong (3DHeat then says
    # "nothing affected this shot", not "this game's recordings hold nothing").
    infl_rows = influence.rows(row for row in data if row.get("event") == "module")
    sides = ("messages", "flight", "objectives", "influences")
    doc["selfCheck"]["influences"] = influence.check(infl_rows, f"{name}.influences.parquet")
    doc["selfCheck"]["completeness"] = completeness(r, [f"{name}.{w}.parquet" for w in sides])
    doc["selfCheck"]["mapSide"] = map_sides(data, doc["objectives"], doc["battle"].get("gameMode") or "",
                                            doc["selfCheck"]["objectives"].get("teams") or {})
    pq.write_table(heat3d_check.stamp(table(data), doc, "warthunder"), tpath, compression="snappy", row_group_size=256_000)
    pq.write_table(objectives_table(zone_rows), folder / f"{name}.objectives.parquet", compression="zstd")
    pq.write_table(influence.table_of(infl_rows), folder / f"{name}.influences.parquet", compression="zstd")
    jpath.write_text(json.dumps(doc, indent=1, ensure_ascii=False), encoding="utf-8")
    return tpath, jpath
