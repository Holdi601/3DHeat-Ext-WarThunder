"""Aim and shells rows (aiming.py), on synthetic shooters and targets only."""

import math

import numpy as np

from heat3d_ext_warthunder import aiming, convert


def _pos(track, t, x, z, team, life, user="", heading=0.0, turret=0.0, gun=0.0, y=0.0):
    return {"event": "position", "time": t, "track": track, "life": life, "team": team, "kind": "tank", "x": x,
            "y": y, "z": z, "heading": heading, "pitch": 0.0, "roll": 0.0, "turretYaw": turret, "gunPitch": gun,
            "Vehicle": "test_tank", "userId": user, "alive": 1}


def _battle(turret=0.0, gun=0.0, hit=False, target_z=500.0):
    """A shooter at the origin facing north, an enemy `target_z` m north, one main-gun shot at t=10."""
    data = []
    for t in np.arange(0.0, 20.0, 0.5):
        data.append(_pos("me", float(t), 0.0, 0.0, "1", "1#1", user="7", turret=turret, gun=gun))
        data.append(_pos("them", float(t), 0.0, target_z, "2", "2#1", heading=90.0))
    data.append({"event": "gun_shot", "time": 10.0, "track": "me", "kind": "tank", "userId": "7", "team": "1",
                 "life": "1#1"})
    if hit:
        data.append({"event": "shot", "time": 10.6, "track": "me", "kind": "tank", "otherLife": "2#1",
                     "targetX": 0.0, "targetY": 1.5, "targetZ": target_z, "calibre": 88.0})
    return data


def _salvo(rows):
    s = [r for r in rows if r["event"] == "salvo"]
    assert len(s) == 1
    return s[0]


def test_gun_line_turret_and_gun():
    north = aiming.gun_line(0.0, 0.0, 0.0, 0.0, 0.0)
    assert np.allclose(north, (0.0, 0.0, 1.0))
    east = aiming.gun_line(0.0, 0.0, 0.0, 90.0, 0.0)  # turret turned clockwise
    assert np.allclose(east, (1.0, 0.0, 0.0), atol=1e-9)
    up = aiming.gun_line(90.0, 0.0, 0.0, 0.0, 10.0)
    assert math.isclose(math.degrees(math.asin(up[1])), 10.0, abs_tol=1e-9)


def test_hit_chance_falls_off_with_the_aim():
    on = aiming.hit_chance(0.0, aiming.HIT_LIFT, 6.5, 2.4, 300.0)
    off_side = aiming.hit_chance(8.0, aiming.HIT_LIFT, 6.5, 2.4, 300.0)
    off_low = aiming.hit_chance(0.0, -15.0, 6.5, 2.4, 300.0)
    assert 0.6 < on <= 1.0
    assert off_side < 0.4 * on and off_low < 0.4 * on
    assert math.isclose(aiming.hit_chance(0.0, 0.0, 6.5, 2.4, 300.0, cover=True),
                        aiming.COVER_KEEP * aiming.hit_chance(0.0, 0.0, 6.5, 2.4, 300.0))


def test_blocked_by_a_hill_not_by_flat_ground():
    flat = lambda xs, zs: np.zeros_like(np.asarray(xs, float))  # noqa: E731
    hill = lambda xs, zs: np.where((np.asarray(zs) > 200) & (np.asarray(zs) < 220), 5.0, 0.0)  # noqa: E731
    muzzle, d = (0.0, 1.9, 0.0), (0.0, 0.0, 1.0)
    assert aiming.blocked(muzzle, d, 900.0, 0.0, 490.0, flat) is None
    at = aiming.blocked(muzzle, d, 900.0, 0.0, 490.0, hill)
    assert at is not None and 200.0 <= at <= 201.0


def test_a_hit_on_the_target():
    rows, check = aiming.salvo_rows(_battle(hit=True), own_user="7")
    s = _salvo(rows)
    assert s["targetHow"] == "hit" and s["hits"] == 1 and s["reason"] == ""
    assert s["own"] == 1 and s["other"] == "them"
    assert abs(s["aimSide"]) < 0.5 and abs(s["aimDistance"] - 500.0) < 1.0
    assert s["hitsExpected"] > 0.5
    imp = [r for r in rows if r["event"] == "impact"]
    assert imp and imp[0]["reason"] == "hit" and imp[0]["salvoHit"] == 1
    assert check["shots"] == 1 and check["hits"] == 1


def test_a_miss_off_to_the_side_is_the_aims():
    # 1.5 degrees right: 13 m off at 500 m, still the nearest enemy to the line.
    s = _salvo(aiming.salvo_rows(_battle(turret=1.5))[0])
    assert s["targetHow"] == "nearest" and s["hits"] == 0
    assert s["aimSide"] > 10.0 and s["reason"] == "aim"
    assert s["hitsExpected"] < aiming.AIM_OFF * s["hitsBest"]


def test_a_miss_on_the_target_is_not_the_aims():
    s = _salvo(aiming.salvo_rows(_battle())[0])
    assert s["hits"] == 0 and s["reason"] == "near"


def test_a_shell_into_a_hill_is_the_grounds():
    hill = lambda xs, zs: np.where((np.asarray(zs) > 200) & (np.asarray(zs) < 220), 5.0, 0.0)  # noqa: E731
    rows, check = aiming.salvo_rows(_battle(), ground=hill)
    s = _salvo(rows)
    assert s["cover"] == 1 and s["reason"] == "ground" and 199.0 < s["coverAt"] < 202.0
    imp = [r for r in rows if r["event"] == "impact"][0]
    assert imp["reason"] == "ground" and 199.0 < imp["z"] < 202.0
    assert check["cover"] == 1 and check["coverOnHits"] == 0


def test_the_table_takes_the_rows():
    rows, _ = aiming.salvo_rows(_battle(hit=True))
    names = {n for n, _ in convert.COLUMNS}
    assert {c for c, _ in aiming.AIM_COLUMNS} <= names
    t = convert.table(rows)
    assert t.num_rows == len(rows) and "hitsExpected" in t.column_names


def _near(rows):
    return [r for r in rows if r["event"] == "nearmiss"]


def test_a_shell_beside_the_tank():
    rows, check = aiming.salvo_rows(_battle(turret=0.5))  # 4.4 m right at 500 m; the tank shows its 6.5 m side
    m = _near(rows)
    assert len(m) == 1 and check["nearMisses"] == 1
    r = m[0]
    assert r["missKind"] == "beside" and r["missRole"] == "target" and r["track"] == "them" and r["other"] == "me"
    assert 0.9 < r["missDistance"] < 1.3 and r["missCalc"] == 1 and r["burst"] == 1
    # The tank faces east (heading 90): the shell passed east of it, so in front of it.
    assert abs(r["missFwd"] - 4.36) < 0.1 and abs(r["missRight"]) < 0.1


def test_a_shell_over_the_tank():
    r = _near(aiming.salvo_rows(_battle(gun=0.5))[0])[0]
    assert r["missKind"] == "over" and r["missUp"] > 3.0


def test_a_shell_short_of_the_tank():
    hill = lambda xs, zs: np.where((np.asarray(zs) > 485) & (np.asarray(zs) < 490), 5.0, 0.0)  # noqa: E731
    rows, check = aiming.salvo_rows(_battle(), ground=hill)
    r = _near(rows)[0]
    assert r["missKind"] == "short" and 12.0 < r["missDistance"] < 15.0
    assert 485.0 <= r["impactZ"] <= 486.0 and abs(r["missPassUp"] - 0.9) < 0.1  # muzzle 1.9 m over the 1.2 m middle
    assert _salvo(rows)["reason"] == "ground"


def test_hits_team_mates_and_far_misses_give_no_rows():
    assert not _near(aiming.salvo_rows(_battle(hit=True))[0])
    assert not _near(aiming.salvo_rows(_battle(turret=3.0))[0])  # 26 m off
    data = _battle(turret=0.5)
    for r in data:
        if r.get("track") == "them":
            r["team"] = "1"
    assert not _near(aiming.salvo_rows(data)[0])
