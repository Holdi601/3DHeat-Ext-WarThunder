"""
Where each tank's main gun pointed when it fired, where the shell went and why it hit or missed (the viewer's
aim and shells view, 3DHeat's docs/aim-and-shells.md).

A replay sends every single shot of a tank's gun (`gun_shot`, no direction) and every projectile that hit a unit
(`shot`, with the hit point); shells that missed are not sent. So each shot's line comes from the turret: the
hull's attitude turned by the main turret's yaw and the gun's pitch at the moment of the shot (`Sample.turret`,
held to the turret's drive, see convert.limit_turrets). The shell flies that line with the drag and drop of its
own type (muzzle speed, mass, calibre and drag coefficient from the install, arsenal.py): flat fire, dv/ds = -k v,
so it takes t(s) = (e^(ks) - 1) / (k v0) to cover s metres, and falls g t^2 / 2 meanwhile.

Its target is the unit it hit; for a miss, the enemy ground unit the line passed nearest (within NEAR_ANGLE
degrees and NEAR_RANGE metres; a second within AMBIGUOUS times that is named too). At the target's range the
shell's place against the target's middle (`aimSide` to the right, `aimUp` up, metres) tells how far off the shot
was, and against where the target's course and speed at the shot would have taken it (`leadSide`, `leadUp`) what
the lead was worth; the target's own move against that course is `turnSide`. The player's view at the shot (server
replays send every player's) gives the same at the target's range (`viewSide`, `viewUp`): a gun that had not come
onto the aim yet (a turret still turning), against an aim that was off.

The chance a shot so aimed hits (`hitsExpected`) is a window round the target (a nominal tank's size, turned by its
heading against the line of fire) against a normal spread on each axis: the gun's own dispersion (tank guns barely
spread) and, far more, this reading's error, as both were fitted on the hits and misses of 104 battles (`fit`
constants below, checked on halves the fit had not seen). `hitsBest` is the same with the shell through the
window's middle. The replay's gun pitch is rough: high or low counts only when it is off by metres, side to side
much sooner.

A shell whose path as read goes into the ground before the target (`cover` 1, `coverAt` metres out) is a miss for
the ground's reason (`reason` "ground"); else a miss is the aim's (`reason` "aim": its chance was under
AIM_OFF of a perfect aim's) or not explained by the aim (`reason` "near": the aim was on; the shell met a
building, the target's shape or bad luck - the replay cannot tell which).
"""

from __future__ import annotations

import bisect
import math
from collections import defaultdict
from typing import Any

#: The columns of the `salvo` rows (one per tank main-gun shot; the viewer's aim and shells view).
AIM_COLUMNS = [
    ("volley", "f32"), ("shells", "f32"), ("aimDistance", "f32"), ("unitMetres", "f32"), ("ellipseSide", "f32"),
    ("ellipseAlong", "f32"), ("targetHow", "str"), ("alsoNear", "str"), ("targetYaw", "f32"),
    ("targetLength", "f32"), ("targetBeam", "f32"), ("targetHeight", "f32"), ("aimSide", "f32"), ("aimUp", "f32"),
    ("leadX", "f32"), ("leadZ", "f32"), ("leadSide", "f32"), ("leadUp", "f32"), ("turnSide", "f32"),
    ("targetTurned", "f32"), ("turnDegrees", "f32"), ("speedChange", "f32"), ("targetSideSpeed", "f32"),
    ("viewSide", "f32"), ("viewUp", "f32"), ("hits", "f32"), ("hitsExpected", "f32"), ("hitsBest", "f32"),
    ("luckJudged", "f32"), ("endsSeen", "f32"), ("salvoHit", "f32"), ("seconds", "f32"), ("toX", "f32"),
    ("toY", "f32"), ("toZ", "f32"), ("own", "f32"), ("fall", "f32"), ("reason", "str"), ("cover", "f32"),
    ("coverAt", "f32"), ("dispH", "f32"), ("dispV", "f32"), ("fromX", "f32"), ("fromY", "f32"), ("fromZ", "f32"),
    # Near misses (`nearmiss` rows, see near_rows).
    ("missKind", "str"), ("missRole", "str"), ("missDistance", "f32"), ("missRight", "f32"), ("missUp", "f32"),
    ("missFwd", "f32"), ("missPassUp", "f32"), ("impactX", "f32"), ("impactY", "f32"), ("impactZ", "f32"),
    ("closeX", "f32"), ("closeY", "f32"), ("closeZ", "f32"), ("missCalc", "f32"), ("burst", "f32"),
    ("missNear", "f32"),
]

#: Near misses: a shell's path as read passing an enemy ground unit's box by up to FAR_MISS metres (in the plane
#: square to the line at its range), or striking the ground short of it within FAR_SHORT metres of its hull, gives a
#: `nearmiss` row; NEAR_MISS and NEAR_SHORT metres are what the viewer calls near by default. The path is the
#: model's (missCalc 1): the gun line as read is good to about NEAR_ACCURACY metres (the fitted 1-sigma floor).
NEAR_MISS, FAR_MISS = 2.0, 10.0
NEAR_SHORT, FAR_SHORT = 5.0, 25.0
NEAR_ACCURACY = 1.6
#: One shooter's shells at one unit with gaps under this many seconds are one situation (a duel).
BURST_GAP = 20.0

#: A nominal tank (m): length, beam, height. The replay does not say a vehicle's size.
TANK = (6.5, 3.3, 2.4)
#: The gun's muzzle over the track's point, along the hull's up (m; a ground unit's point is on the ground), and a
#: lift of the gun's line (milliradians): fitted on the hits of 104 battles (8,254 shots that hit, 100-1,500 m), where
#: the line as read passed 0.09 m under the hit point at no range and 0.41 m more each kilometre. A model's own
#: height is no guide: its bounds hold aerials and roof guns.
MUZZLE_UP = 1.9
LINE_RISE_MRAD = 0.41
#: The cover check: the path walked in steps of COVER_STEP m from COVER_FROM m out (clear of the shooter's own hull
#: and the ground under its gun) to the target's near side; under the ground by more than COVER_SLACK m is blocked.
#: The ground only: buildings, walls and trees are left out, as shells go through what can be destroyed and the
#: replay does not say what already was (a straight line to the hit point passed through a building on 662 of 2,026
#: hits, through the ground on 23).
COVER_STEP = 0.5
COVER_FROM = 4.0
COVER_SLACK = 0.3
#: A miss's target: the enemy the line passed nearest, within this angle (degrees) and range (m).
NEAR_ANGLE = 3.0
NEAR_RANGE = 4000.0
#: A second enemy within this many times the nearest's miss distance makes the target ambiguous.
AMBIGUOUS = 1.5
#: The hit chance (fitted by maximum likelihood on 104 battles, 14,058 shots with a target; on two halves split by
#: battle each predicted the other's hits within 4 %): across the line of fire a window of SIDE_WINDOW times the
#: width the target shows, with a spread of SIDE_FLOOR m and SIDE_MRAD milliradians (added as squares); up and down
#: a window of UP_WINDOW times its height, its middle HIT_LIFT m over the box's, with a spread of UP_FLOOR m and
#: UP_MRAD milliradians; on a path into the ground the chance kept is COVER_KEEP.
SIDE_WINDOW = 1.66
SIDE_FLOOR = 1.57
SIDE_MRAD = 2.18
UP_WINDOW = 4.0
UP_FLOOR = 3.83
UP_MRAD = 5.96
HIT_LIFT = 0.4
COVER_KEEP = 0.86
#: A miss is the aim's when its chance was under this share of a perfect aim's.
AIM_OFF = 0.4
#: Hits of a smaller calibre (mm) are a machine gun's, not the main gun's (a hit that names none counts).
MAIN_GUN_MM = 20.0
#: A hit belongs to a shot when it comes within this long after it (s) and within this angle of its line (degrees).
HIT_WITHIN = 5.0
HIT_ANGLE = 2.0
#: The target turned or changed speed while the shell flew: by this many degrees, or by this share of its speed.
TURNED_DEGREES = 10.0
SPEED_CHANGE = 0.25
GRAVITY = 9.81
RHO = 1.225
#: A shell's drag coefficient where its block states none (arsenal.DEFAULT_CX).
DEFAULT_CX = 0.35


def _phi(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def window(off: float, half: float, sd: float) -> float:
    """The chance a normal spread of `sd` about `off` falls within -half..half."""
    if sd <= 0:
        return float(abs(off) <= half)
    return max(0.0, _phi((half - off) / sd) - _phi((-half - off) / sd))


def hit_chance(side: float, up: float, width: float, height: float, rng: float, cover: bool = False) -> float:
    """The chance a shell `side` m right of and `up` m over the target's middle at `rng` m hits (the fitted model)."""
    sds = math.hypot(SIDE_FLOOR, SIDE_MRAD * rng / 1000.0)
    sdu = math.hypot(UP_FLOOR, UP_MRAD * rng / 1000.0)
    p = window(side, SIDE_WINDOW * width / 2, sds) * window(up - HIT_LIFT, UP_WINDOW * height / 2, sdu)
    return p * COVER_KEEP if cover else p


def box_chance(side: float, up: float, width: float, height: float, sd: float) -> float:
    """The chance a shell aimed `side` m right and `up` m above the middle of a width x height box lands in it, with
    a normal spread of `sd` m on each axis."""
    if sd <= 0:
        return float(abs(side) <= width / 2 and abs(up) <= height / 2)
    ps = _phi((width / 2 - side) / sd) - _phi((-width / 2 - side) / sd)
    pu = _phi((height / 2 - up) / sd) - _phi((-height / 2 - up) / sd)
    return max(0.0, ps * pu)


def presented(length: float, beam: float, rel: float) -> float:
    """The width a box of `length` x `beam` shows to a line of fire at `rel` radians off its length."""
    return abs(length * math.sin(rel)) + abs(beam * math.cos(rel))


def drag_k(props: dict | None) -> tuple[float, float]:
    """A shell's muzzle speed (m/s) and drag constant k (1/m; dv/ds = -k v), (0, 0) when not known."""
    if not props:
        return 0.0, 0.0
    v0, m = props.get("speed"), props.get("mass")
    cal = props.get("ballisticCaliber") or props.get("caliber")
    if not (v0 and m and cal):
        return float(v0 or 0.0), 0.0
    area = math.pi * (cal / 2000.0) ** 2
    return float(v0), RHO * (props.get("Cx") or DEFAULT_CX) * area / (2 * m)


def flight(v0: float, k: float, s: float) -> float:
    """Seconds a shell of muzzle speed v0 and drag constant k takes for s metres."""
    if v0 <= 0:
        return math.nan
    if k * s < 1e-6:
        return s / v0
    return math.expm1(k * s) / (k * v0)


def _unit(v: tuple[float, float, float]) -> tuple[float, float, float]:
    n = math.sqrt(sum(c * c for c in v)) or 1.0
    return (v[0] / n, v[1] / n, v[2] / n)


def gun_line(heading: float, pitch: float, roll: float, yaw: float, elev: float) -> tuple[float, float, float]:
    """The gun's world direction (x east, y up, z north): the hull's attitude (compass heading, pitch up, roll right
    side down; degrees) turned by the turret's yaw (clockwise) and the gun's pitch (up) relative to it."""
    h, p, rl = (math.radians(v) for v in (heading, pitch, roll))
    fwd = (math.sin(h) * math.cos(p), math.sin(p), math.cos(h) * math.cos(p))
    right0 = (math.cos(h), 0.0, -math.sin(h))
    up0 = (-math.sin(h) * math.sin(p), math.cos(p), -math.cos(h) * math.sin(p))
    c, sn = math.cos(rl), math.sin(rl)
    right = tuple(right0[k] * c - up0[k] * sn for k in range(3))
    up = tuple(up0[k] * c + right0[k] * sn for k in range(3))
    y, q = math.radians(yaw), math.radians(elev)
    local = (math.cos(q) * math.cos(y), math.sin(q), math.cos(q) * math.sin(y))
    return _unit(tuple(fwd[k] * local[0] + up[k] * local[1] + right[k] * local[2] for k in range(3)))


def hull_up(heading: float, pitch: float, roll: float) -> tuple[float, float, float]:
    h, p, rl = (math.radians(v) for v in (heading, pitch, roll))
    right0 = (math.cos(h), 0.0, -math.sin(h))
    up0 = (-math.sin(h) * math.sin(p), math.cos(p), -math.cos(h) * math.sin(p))
    c, sn = math.cos(rl), math.sin(rl)
    return tuple(up0[k] * c + right0[k] * sn for k in range(3))


def crossing(muzzle: tuple[float, float, float], d: tuple[float, float, float], v0: float, k: float,
             at: tuple[float, float, float]) -> tuple[float, float, float, float]:
    """Where a shell fired from `muzzle` along `d` passes the upright plane through `at` square to its line, and
    when: (side m to the right, up m over `at`, seconds, metres flown). Seconds NaN without the shell's speed (then
    no drop either)."""
    hx, hz = d[0], d[2]
    hl = math.hypot(hx, hz) or 1e-9
    fx, fz = hx / hl, hz / hl
    rx, rz = fz, -fx
    ox, oy, oz = at[0] - muzzle[0], at[1] - muzzle[1], at[2] - muzzle[2]
    rng = ox * fx + oz * fz
    if rng <= 0:
        return math.nan, math.nan, math.nan, math.nan
    s = rng / hl  # along the line
    t = flight(v0, k, s)
    drop = 0.5 * GRAVITY * t * t if math.isfinite(t) else 0.0
    px = d[0] * s
    py = d[1] * s - drop
    pz = d[2] * s
    side = (px - ox) * rx + (pz - oz) * rz
    return side, py - oy, t, s


class _Track:
    """One life's position rows, for places and attitudes between them."""

    __slots__ = ("t", "rows")

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        rows.sort(key=lambda r: r["time"])
        self.rows = rows
        self.t = [r["time"] for r in rows]

    def at(self, t: float, near: float = 1.0) -> dict[str, Any] | None:
        i = bisect.bisect_right(self.t, t) - 1
        if i < 0:
            return self.rows[0] if self.t[0] - t <= 0.05 else None
        a = self.rows[i]
        if i + 1 >= len(self.rows) or self.t[i + 1] - self.t[i] <= 0:
            return a if t - self.t[i] <= near else None
        b = self.rows[i + 1]
        if t - self.t[i] > near and self.t[i + 1] - t > near:
            return None
        f = (t - self.t[i]) / (self.t[i + 1] - self.t[i])
        out = dict(a)
        for c in ("x", "y", "z"):
            out[c] = a[c] + (b[c] - a[c]) * f
        return out

    def velocity(self, t: float, span: float = 0.5) -> tuple[float, float, float] | None:
        a, b = self.at(t - span, span), self.at(t, span)
        if a is None or b is None:
            return None
        return ((b["x"] - a["x"]) / span, (b["y"] - a["y"]) / span, (b["z"] - a["z"]) / span)


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _hit_point(h: dict[str, Any], target: "_Track | None") -> tuple[float, float, float] | None:
    """Where a hit struck: its hit point, else (a hit sent without one) its target's middle at the time."""
    if _num(h.get("targetX")) is not None and _num(h.get("targetZ")) is not None:
        return h["targetX"], _num(h.get("targetY")) or 0.0, h["targetZ"]
    o = target.at(h["time"], 1.0) if target else None
    return (o["x"], o["y"] + TANK[2] / 2, o["z"]) if o else None


def _shell_of(arms, vehicle: str, ammo_name: str, calibre: float | None) -> dict | None:
    """The shell's static data: by its name where a hit names it, else the main gun's stock shell."""
    if not arms:
        return None
    try:
        guns = [g for g in arms.guns(vehicle) if g.kind == "gun" and g.props]
    except Exception:  # noqa: BLE001 - an install without the vehicle: no ballistics
        return None
    if not guns:
        return None
    for g in guns:
        if ammo_name and ammo_name in g.props:
            return g.props[ammo_name]
    main = max(guns, key=lambda g: g.calibre or 0)
    stock = (main.belts.get("") or list(main.props))[:1]
    return main.props.get(stock[0]) if stock else None


def blocked(muzzle: tuple[float, float, float], d: tuple[float, float, float], v0: float, k: float, upto: float,
            ground, start: float = COVER_FROM) -> float | None:
    """Where (metres along the ground from the muzzle) the shell's path first goes under the ground, before `upto`
    metres; None when clear. `ground(xs, zs)` gives the ground's heights at arrays of places (NaN off the level)."""
    import numpy as np

    if upto <= start:
        return None
    hl = math.hypot(d[0], d[2]) or 1e-9
    fx, fz = d[0] / hl, d[2] / hl
    r = np.arange(start, upto, COVER_STEP)
    s_ = r / hl
    if v0 > 0 and k * float(s_[-1]) >= 1e-6:
        t = np.expm1(k * s_) / (k * v0)
    else:
        t = s_ / v0 if v0 > 0 else np.zeros_like(s_)
    y = muzzle[1] + d[1] * s_ - 0.5 * GRAVITY * t * t
    h = np.asarray(ground(muzzle[0] + fx * r, muzzle[2] + fz * r), dtype=np.float64)
    under = np.nonzero(np.isfinite(h) & (y < h - COVER_SLACK))[0]
    return float(r[under[0]]) if len(under) else None


def near_rows(out: list[dict[str, Any]], check: dict, g: dict[str, Any], s: dict[str, Any], by: dict, ground_tracks,
              track: str, muzzle, d, v0: float, k: float, target: str | None, hit_track: str | None, ground,
              bursts: dict) -> None:
    """
    The `nearmiss` rows of one shell (the 3DHeat near-miss rows): each enemy ground unit, other than one it hit,
    whose box its path passed by up to FAR_MISS metres (`beside`, `over`), or short of which it struck the ground
    within FAR_SHORT metres of the hull (`short`: `impact*` the ground point, `missPassUp` how far over the box's
    middle the path would have passed had the ground not been there). Offsets (`missRight`, `missUp`, `missFwd`)
    are from the box's middle in the unit's own hull frame; `close*` where the path came closest.
    """
    hl = math.hypot(d[0], d[2]) or 1e-9
    fx, fz = d[0] / hl, d[2] / hl
    rx, rz = fz, -fx
    L, B, H = TANK
    for other in ground_tracks:
        if other == track or other == hit_track:
            continue
        o0 = by[other].at(g["time"], 1.0)
        if o0 is None or not o0.get("team") or o0.get("team") == s.get("team") or _num(o0.get("alive")) == 0:
            continue
        ox, oz = o0["x"] - muzzle[0], o0["z"] - muzzle[2]
        rng0 = ox * fx + oz * fz
        if rng0 < 10 or rng0 > NEAR_RANGE or abs(ox * rx + oz * rz) > FAR_SHORT + L:
            continue
        T = 0.0
        o = o0
        for _ in range(2):
            o = by[other].at(g["time"] + T, 1.0) or o0
            mid = (o["x"], o["y"] + H / 2, o["z"])
            side, upm, t, _ = crossing(muzzle, d, v0, k, mid)
            T = t if math.isfinite(t) else 0.0
        if not math.isfinite(side):
            continue
        rng = (mid[0] - muzzle[0]) * fx + (mid[2] - muzzle[2]) * fz
        th = math.radians(_num(o.get("heading")) or 0.0)
        width = presented(L, B, th - math.atan2(fx, fz))
        depth = presented(L, B, th - math.atan2(fx, fz) + math.pi / 2)
        tf, tr = (math.sin(th), math.cos(th)), (math.cos(th), -math.sin(th))
        side_gap = abs(side) - width / 2
        at = blocked(muzzle, d, v0, k, rng - depth / 2, ground) if ground is not None else None
        impact = (math.nan,) * 3
        pass_up = math.nan
        if at is not None:
            # Struck the ground short of the unit: how far on the ground from its hull edge.
            along = rng - depth / 2 - at
            dist = math.hypot(along, max(side_gap, 0.0))
            if dist > FAR_SHORT:
                continue
            s_ = at / hl
            t_ = flight(v0, k, s_)
            fall = 0.5 * GRAVITY * t_ * t_ if math.isfinite(t_) else 0.0
            impact = (muzzle[0] + fx * at, muzzle[1] + d[1] * s_ - fall, muzzle[2] + fz * at)
            point = impact
            kind, near = "short", NEAR_SHORT
            pass_up = upm
        else:
            up_gap = upm - H / 2
            if side_gap <= 0 and abs(upm) <= H / 2:
                continue  # through the box as read, yet no hit: no near miss to claim
            dist = math.hypot(max(side_gap, 0.0), max(up_gap, 0.0))
            if dist > FAR_MISS:
                continue
            point = (mid[0] + rx * side, mid[1] + upm, mid[2] + rz * side)
            kind = "over" if up_gap > 0 and up_gap >= side_gap else "beside"
            near = NEAR_MISS
            if kind == "over" and ground is not None:
                land = blocked(muzzle, d, v0, k, rng + 3000.0, ground, start=rng)
                if land is not None:
                    s_ = land / hl
                    t_ = flight(v0, k, s_)
                    fall = 0.5 * GRAVITY * t_ * t_ if math.isfinite(t_) else 0.0
                    impact = (muzzle[0] + fx * land, muzzle[1] + d[1] * s_ - fall, muzzle[2] + fz * land)
        rel = (point[0] - mid[0], point[1] - mid[1], point[2] - mid[2])
        key = (track, other)
        b = bursts.get(key)
        if b is None or g["time"] - b[0] > BURST_GAP:
            check["bursts"] = check.get("bursts", 0) + 1
            b = [g["time"], check["bursts"]]
            bursts[key] = b
        b[0] = g["time"]
        row = {c: o.get(c) for c in ("track", "player", "userId", "team", "life", "uid", "kind", "type", "Vehicle",
                                     "VehicleName", "VehicleShortName", "VehicleNameKey", "ai", "isPlayer", "match",
                                     "mission")}
        row.update(event="nearmiss", time=g["time"] + T, x=o["x"], y=o["y"], z=o["z"], other=track,
                   otherLife=s.get("life"), otherVehicle=s.get("Vehicle"), fromX=muzzle[0], fromY=muzzle[1],
                   fromZ=muzzle[2], missKind=kind, missRole="target" if other == target else "bystander",
                   missDistance=round(dist, 2), missRight=rel[0] * tr[0] + rel[2] * tr[1], missUp=rel[1],
                   missFwd=rel[0] * tf[0] + rel[2] * tf[1], missPassUp=pass_up, impactX=impact[0],
                   impactY=impact[1], impactZ=impact[2], closeX=point[0], closeY=point[1], closeZ=point[2],
                   missCalc=1, burst=b[1], missNear=round(dist / near, 3), unitMetres=1.0)
        out.append(row)
        check["nearMisses"] = check.get("nearMisses", 0) + 1
        kinds = check.setdefault("nearKinds", {})
        kinds[kind] = kinds.get(kind, 0) + 1


def salvo_rows(data: list[dict[str, Any]], arms=None, own_user: str = "", ground=None) -> tuple[list[dict[str, Any]], dict]:
    """
    One `salvo` row per tank main-gun shot (at the shell's place at its target's range, or at 400 m along the line
    without a target) and one `impact` row where it ended: the hit point, or (a miss) its place at the target's
    range. Returns the rows and a check: shots, hits, expected hits, targets by how found.
    """
    tracks: dict[str, list[dict[str, Any]]] = defaultdict(list)
    shots: list[dict[str, Any]] = []
    hits: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in data:
        e = row.get("event")
        if e == "position" and row.get("track") and _num(row.get("x")) is not None:
            tracks[row["track"]].append(row)
        elif e == "gun_shot" and row.get("kind") == "tank":
            shots.append(row)
        elif e == "shot" and row.get("kind") == "tank" and (row.get("otherLife") or _num(row.get("targetX")) is not None):
            hits[row["track"]].append(row)
    by = {k: _Track(v) for k, v in tracks.items()}
    life_track = {v[0].get("life"): k for k, v in tracks.items() if v}
    for k, v in tracks.items():
        for r in v:
            life_track.setdefault(r.get("life"), k)
    for v in hits.values():
        v.sort(key=lambda r: r["time"])
    shots.sort(key=lambda r: (r["track"], r["time"]))
    out: list[dict[str, Any]] = []
    check = {"shots": 0, "noTurret": 0, "hits": 0, "expected": 0.0, "targets": defaultdict(int), "noBallistics": 0,
             "nearMisses": 0, "nearKinds": {}, "nearAccuracy": NEAR_ACCURACY, "nearLimit": FAR_MISS,
             "nearShortLimit": FAR_SHORT}
    bursts: dict = {}
    count: dict[str, int] = defaultdict(int)
    used: set[int] = set()
    last: dict[str, float] = {}
    ground_tracks = [k for k, v in tracks.items() if v and v[0].get("kind") in ("tank", "spaa", "ground", "ship", "boat")]
    for g in shots:
        track = g["track"]
        if g["time"] - last.get(track, -1e9) < 0.02:  # the same shot sent twice (0xF0B1 and 0xF0A0)
            continue
        last[track] = g["time"]
        me = by.get(track)
        s = me.at(g["time"], 0.5) if me else None
        if s is None or _num(s.get("turretYaw")) is None or _num(s.get("gunPitch")) is None:
            check["noTurret"] += 1
            continue
        heading, pitch, roll = (_num(s.get(c)) or 0.0 for c in ("heading", "pitch", "roll"))
        d = gun_line(heading, pitch, roll, s["turretYaw"], s["gunPitch"] + math.degrees(LINE_RISE_MRAD / 1000.0))
        up = hull_up(heading, pitch, roll)
        muzzle = (s["x"] + up[0] * MUZZLE_UP, s["y"] + up[1] * MUZZLE_UP, s["z"] + up[2] * MUZZLE_UP)
        bearing = math.degrees(math.atan2(d[0], d[2])) % 360
        # The hit this shot made: the first of its life's within HIT_WITHIN s on its line (and of a gun's calibre).
        hit = None
        for h in hits.get(track, []):
            if h["time"] < g["time"] - 0.05:
                continue
            if h["time"] > g["time"] + HIT_WITHIN:
                break
            cal = _num(h.get("calibre"))
            if id(h) in used or (cal is not None and cal < MAIN_GUN_MM):
                continue
            at = _hit_point(h, by.get(life_track.get(h.get("otherLife"), "")))
            if at is None:
                continue
            b = math.degrees(math.atan2(at[0] - muzzle[0], at[2] - muzzle[2])) % 360
            if abs((b - bearing + 180) % 360 - 180) <= HIT_ANGLE:
                hit = h
                break
        if hit is not None:
            used.add(id(hit))
        props = _shell_of(arms, s.get("Vehicle") or "", (hit or {}).get("ammoName") or "", None)
        v0, k = drag_k(props)
        if v0 <= 0:
            check["noBallistics"] += 1
        # The target: the unit hit, else the enemy the line passed nearest.
        found: list[tuple[float, str, dict, float]] = []
        for other in ground_tracks:
            if other == track:
                continue
            o = by[other].at(g["time"], 1.0)
            if o is None or not o.get("team") or o.get("team") == s.get("team") or (_num(o.get("alive")) == 0):
                continue
            ox, oz = o["x"] - muzzle[0], o["z"] - muzzle[2]
            R = math.hypot(ox, oz)
            if R < 10 or R > NEAR_RANGE:
                continue
            ang = abs((math.degrees(math.atan2(ox, oz)) - bearing + 180) % 360 - 180)
            if ang <= NEAR_ANGLE:
                found.append((math.radians(ang) * R, other, o, R))
        found.sort(key=lambda f: f[0])
        how = ""
        target = None
        if hit is not None and hit.get("otherLife"):
            target = life_track.get(hit["otherLife"]) or None
            how = "hit"
        elif found:
            target = found[0][1]
            how = "nearest"
        also = ""
        if found and how == "nearest" and len(found) > 1 and found[1][0] <= AMBIGUOUS * max(found[0][0], 1.0):
            how += "+ambiguous"
            also = found[1][1]
        near_rows(out, check, g, s, by, ground_tracks, track, muzzle, d, v0, k, target,
                  target if hit is not None else None, ground, bursts)
        row: dict[str, Any] = {c: g.get(c) for c in ("track", "player", "userId", "team", "life", "uid", "kind", "type",
                                                     "Vehicle", "VehicleName", "VehicleShortName", "VehicleNameKey",
                                                     "ai", "isPlayer", "match", "mission")}
        count[track] += 1
        row.update(event="salvo", time=g["time"], volley=count[track], shells=1, unitMetres=1.0, ellipseSide=0.0,
                   ellipseAlong=0.0, luckJudged=0, own=1 if own_user and str(g.get("userId") or "") == own_user else 0,
                   targetHow=how or "none", alsoNear=also, calibre=_num((hit or {}).get("calibre")),
                   ammoType=(hit or {}).get("ammoType") or (props or {}).get("ammoType") or "",
                   ammoName=(hit or {}).get("ammoName") or (props or {}).get("name") or "")
        hl = math.hypot(d[0], d[2]) or 1e-9
        row.update(dirX=d[0] / hl, dirY=0.0, dirZ=d[2] / hl, heading=bearing, pitch=math.degrees(math.asin(d[1])),
                   fromX=muzzle[0], fromY=muzzle[1], fromZ=muzzle[2])
        check["shots"] += 1
        tr = by.get(target) if target else None
        o0 = tr.at(g["time"], 1.0) if tr else None
        if o0 is None:
            # No target: the line's place 400 m out, for drawing.
            side, upm, t, sflown = crossing(muzzle, d, v0, k, (muzzle[0] + d[0] / hl * 400, muzzle[1],
                                                             muzzle[2] + d[2] / hl * 400))
            fx, fz = d[0] / hl, d[2] / hl
            row.update(x=muzzle[0] + fx * 400, y=muzzle[1] + upm, z=muzzle[2] + fz * 400, aimDistance=400.0,
                       seconds=t, hits=1 if hit is not None else 0, other="")
            check["targets"]["none"] += 1
            out.append(row)
            continue
        # The target's middle when the shell gets there (two passes: the range gives the flight time).
        T = 0.0
        for _ in range(2):
            o = tr.at(g["time"] + T, 1.0) or o0
            L, B, H = TANK
            mid = (o["x"], o["y"] + H / 2, o["z"])
            side, upm, t, sflown = crossing(muzzle, d, v0, k, mid)
            T = t if math.isfinite(t) else 0.0
        if not math.isfinite(side):
            check["targets"]["behind"] += 1
            continue
        fx, fz = d[0] / hl, d[2] / hl
        rx, rz = fz, -fx
        rng = (mid[0] - muzzle[0]) * fx + (mid[2] - muzzle[2]) * fz
        place = (mid[0] + rx * side, mid[1] + upm, mid[2] + rz * side)
        th = _num(o.get("heading")) or 0.0
        rel = math.radians(th) - math.atan2(fx, fz)
        width = presented(L, B, rel)
        at = blocked(muzzle, d, v0, k, rng - max(L, B) / 2, ground) if ground is not None else None
        p = hit_chance(side, upm, width, H, rng, at is not None)
        best = hit_chance(0.0, HIT_LIFT, width, H, rng)
        # Lead: where the target's course and speed at the shot would have taken it.
        vel = tr.velocity(g["time"]) or (0.0, 0.0, 0.0)
        lead = (o0["x"] + vel[0] * T, o0["y"] + H / 2 + vel[1] * T, o0["z"] + vel[2] * T)
        lside = (place[0] - lead[0]) * rx + (place[2] - lead[2]) * rz
        lup = place[1] - lead[1]
        tside = (mid[0] - lead[0]) * rx + (mid[2] - lead[2]) * rz
        vel2 = tr.velocity(g["time"] + T) or vel
        sp0, sp1 = math.hypot(vel[0], vel[2]), math.hypot(vel2[0], vel2[2])
        turn = 0.0
        if sp0 > 1 and sp1 > 1:
            turn = abs((math.degrees(math.atan2(vel2[0], vel2[2]) - math.atan2(vel[0], vel[2])) + 180) % 360 - 180)
        change = abs(sp1 - sp0) / sp0 if sp0 > 1 else 0.0
        # The player's view at the shot, at the target's range.
        vside = vup = None
        vy, vp = _num(s.get("viewYaw")), _num(s.get("viewPitch"))
        if vy is not None and vp is not None:
            vd = (math.sin(math.radians(vy)) * math.cos(math.radians(vp)), math.sin(math.radians(vp)),
                  math.cos(math.radians(vy)) * math.cos(math.radians(vp)))
            vs, vu, _, _ = crossing(muzzle, vd, 0.0, 0.0, mid)
            vside, vup = vs, vu
        row.update(x=place[0], y=place[1], z=place[2], aimDistance=rng, seconds=T, other=target,
                   otherLife=o.get("life"), otherVehicle=o.get("Vehicle"), toX=mid[0], toY=mid[1], toZ=mid[2],
                   targetYaw=math.radians(th), targetLength=L, targetBeam=B, targetHeight=H, aimSide=side,
                   aimUp=upm, leadX=lead[0], leadZ=lead[2], leadSide=lside, leadUp=lup, turnSide=tside,
                   targetTurned=1 if turn > TURNED_DEGREES or change > SPEED_CHANGE else 0, turnDegrees=turn,
                   speedChange=change, targetSideSpeed=vel[0] * rx + vel[2] * rz, viewSide=vside, viewUp=vup,
                   hits=1 if hit is not None else 0, hitsExpected=p, hitsBest=best, endsSeen=1,
                   dispH=math.hypot(SIDE_FLOOR, SIDE_MRAD * rng / 1000.0),
                   dispV=math.hypot(UP_FLOOR, UP_MRAD * rng / 1000.0),
                   fall=math.atan2(GRAVITY * T, v0) if v0 > 0 and T > 0 else None,
                   reason="" if hit is not None else "ground" if at is not None else
                   "aim" if p < AIM_OFF * best else "near")
        if ground is not None:
            row.update(cover=1 if at is not None else 0, coverAt=at)
            check["cover"] = check.get("cover", 0) + (at is not None)
            check["coverOnHits"] = check.get("coverOnHits", 0) + (at is not None and hit is not None)
        check["targets"][how] += 1
        check["hits"] += row["hits"]
        check["expected"] += p
        out.append(row)
        end = dict(row)
        for c in ("aimSide", "aimUp", "leadSide", "leadUp", "turnSide", "hitsExpected", "hitsBest", "viewSide",
                  "viewUp", "targetSideSpeed"):
            end.pop(c, None)
        if hit is not None:
            hp = _hit_point(hit, tr) or place
            end.update(event="impact", x=hp[0], y=hp[1], z=hp[2], reason="hit",
                       salvoHit=1, other=target, hitOutcome=hit.get("hitOutcome") or "")
        elif at is not None:
            # Into the ground: where the path met it.
            s_ = at / hl
            t_ = flight(v0, k, s_)
            fall = 0.5 * GRAVITY * t_ * t_ if math.isfinite(t_) else 0.0
            end.update(event="impact", x=muzzle[0] + fx * at, y=muzzle[1] + d[1] * s_ - fall, z=muzzle[2] + fz * at,
                       reason="ground", salvoHit=0, other="")
        else:
            end.update(event="impact", reason="", salvoHit=0, other="")
        out.append(end)
    check["targets"] = dict(check["targets"])
    check["expected"] = round(check["expected"], 1)
    return out, check
