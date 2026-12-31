"""Influences from the parts' health: synthetic `module` rows, no replay or install needed."""

from heat3d_ext_warthunder import influence as infl


def mod(t, part, group, state, life=1, track="t1"):
    return {"time": t, "event": "module", "track": track, "player": "P", "team": "1", "life": life, "uid": 7,
            "Vehicle": "tank", "partName": part, "partGroup": group, "moduleState": state, "partHealth": 0.5}


def test_a_hurt_gunner_and_a_knocked_out_one_are_spans_until_the_next_change():
    rows = infl.rows([mod(10, "gunner_dm", "crew", "damaged"), mod(20, "gunner_dm", "crew", "out"),
                      mod(35, "gunner_dm", "crew", "repaired")])
    assert [(r["inflId"], r["inflName"], r["inflFrom"], r.get("inflTo"), r["inflWhat"], r["inflEffect"]) for r in rows] == [
        ("gunner_dm:damaged", "Gunner hurt", 10.0, 20.0, "", -1),
        ("gunner_dm:out", "Gunner knocked out", 20.0, 35.0, "noAttack", -1),
    ]
    # The direction of a knocked-out gunner is the makers' statement, with no size.
    assert rows[1]["inflSizeSource"] == "developer" and rows[1].get("inflFactor") is None
    assert rows[0].get("inflSizeSource", "") == ""


def test_parts_that_do_not_change_the_guns_give_no_row():
    assert infl.rows([mod(1, "driver_dm", "crew", "out"), mod(2, "engine_dm", "engine", "damaged"),
                      mod(3, "track_l_dm", "tracks", "out")]) == []


def test_loader_turret_drive_and_optics():
    rows = infl.rows([mod(1, "loader_02_dm", "crew", "out"), mod(2, "turret_h_dm", "turret_drive", "damaged"),
                      mod(3, "optic_gun_dm", "optics", "out"), mod(4, "barrel_dm", "gun", "out")])
    assert [(r["inflName"], r["inflWhat"], r.get("inflTo")) for r in rows] == [
        ("Loader 2 knocked out", "reload", None), ("Turret drive damaged", "traverse", None),
        ("Optics knocked out", "sight", None), ("Gun knocked out", "noAttack", None)]


def test_each_life_is_its_own_vehicle():
    rows = infl.rows([mod(5, "gunner_dm", "crew", "out", life=1), mod(50, "gunner_dm", "crew", "damaged", life=2)])
    # The first life's span is not ended by the second vehicle's change: it stays open (ended by the death).
    assert [(r["life"], r.get("inflTo")) for r in rows] == [(1, None), (2, None)]


def test_the_side_file_has_the_format_and_the_tables_keys():
    rows = infl.rows([mod(10, "gunner_dm", "crew", "out")])
    t = infl.table_of(rows)
    assert t.schema.metadata[infl.FORMAT_KEY] == b"4"
    assert {"time", "track", "player", "life", "inflId", "inflFrom", "inflTo"} <= set(t.column_names)
    assert t.column("track").to_pylist() == ["t1"]
    c = infl.check(rows, "m.influences.parquet")
    assert c["count"] == 1 and "crew-skill" in c["notRecorded"] and c["sidecar"] == "m.influences.parquet"


def test_a_battle_with_nothing_wrong_still_gets_its_side_file_empty():
    # The empty file says the battle was read for influences: 3DHeat says "nothing affected this shot".
    t = infl.table_of([])
    assert t.num_rows == 0 and t.schema.metadata[infl.FORMAT_KEY] == infl.FORMAT
    assert infl.check([], "m.influences.parquet")["sidecar"] == "m.influences.parquet"
