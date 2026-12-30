"""A whole battle built in code, converted: the table, its hints, who is who, the match document."""

from __future__ import annotations

import json
import math
import os
import struct
import zipfile
from pathlib import Path

import pyarrow.parquet as pq
import pytest

import synth
from heat3d_ext_warthunder import cli, convert, names, wrpl

NAMES = names.Names({"f_15a_0": "◄F-15A Eagle", "f_15a_1": "F-15A"}, "test")

RESULTS = {
    "status": "success",
    "timePlayed": 30.0,
    "author": "Pilot One",
    "authorUserId": "111",
    "player": [
        {"name": "Pilot One", "userId": "111", "team": 1, "kills": 1, "deaths": 0, "score": 500},
        {"name": "Pilot Two", "userId": "222", "team": 2, "kills": 0, "deaths": 1, "score": 100},
    ],
    "uiScriptsData": {"playersInfo": {
        "__int_111": {"name": "Pilot One", "id": 111, "team": 1, "crafts": {"0": "f_15a", "1": "us_m1_abrams"},
                      "crafts_info": {"array0": {"slot": 0, "type": "fighter"},
                                      "array1": {"slot": 1, "type": "tank"}}},
        "__int_222": {"name": "Pilot Two", "id": 222, "team": 2, "crafts": {"0": "mig_29smt_9_19"},
                      "crafts_info": {"array0": {"slot": 0, "type": "fighter"}}},
    }},
}


def battle(compress: str = "zstd") -> bytes:
    """Two fighters fly north for 20 s at 4 Hz; One kills Two at 10 s, whose wreck falls; a tank sits still."""
    packets = [synth.packet(1, 0, b""),
               synth.packet(4, 100, synth.slots({0: (111, "Pilot One", 1), 1: (222, "Pilot Two", 2)}))]
    for i in range(81):
        ms = 1000 + i * 250
        t = i * 0.25
        two_y = 3000.0 if t <= 10 else 3000.0 - (t - 10) * 50  # falling after the kill
        packets.append(synth.packet(2, ms, synth.flight([
            (344, 0.0, 3000.0, 1000.0 + 200 * t, synth.attitude(0)),
            (345, 50.0, two_y, 1300.0 + 200 * t, synth.attitude(0)),
        ])))
        if i % 4 == 0:
            packets.append(synth.packet(4, None, synth.ground({177: (500.0, 120.0, 800.0 + t)}, number=i // 4)))
        if ms == 11000:
            packets.append(synth.packet(4, None, synth.damage(345, 344, 0, "f_15a")))
            packets.append(synth.packet(4, None, synth.kill(344, 0, "f_15a", 345, 1, "us_aim9l_sidewinder")))
    packets += [synth.packet(3, 15000, synth.chat("Pilot One", "gg")), synth.packet(0, 21000, b"")]
    return synth.replay(packets, RESULTS, compress=compress)


@pytest.fixture
def converted(tmp_path):
    f = tmp_path / "2026.11.07 12.00.00.wrpl"
    f.write_bytes(battle())
    table, doc = convert.convert([f], tmp_path / "out", names=NAMES)
    return pq.read_table(table), json.loads(doc.read_text(encoding="utf-8")), table


def test_writes_map_folder_and_hints(converted):
    t, doc, path = converted
    assert path.parent.name == "99_testmap"
    hints = json.loads(t.schema.metadata[b"heat3d"])
    assert hints["axes"] == {"up": "y", "flipX": False, "flipY": False, "flipZ": True, "scale": 1}
    assert hints["columns"]["personId"] == "track" and hints["columns"]["lookMode"] == "vector"
    assert hints["columns"]["sessionId"] == "match"  # one match per file: two loaded replays never join tracks
    assert hints["conventions"]["roll"].startswith("degrees, right wing down positive")
    assert all(c in t.schema.names for c in hints["columns"]["extra"])
    assert "Vehicle" in t.schema.names


def test_tracks_and_identity(converted):
    t, doc, _ = converted
    rows = t.to_pylist()
    one = [r for r in rows if r["player"] == "Pilot One" and r["event"] == "position"]
    assert len(one) == 81 and {r["Vehicle"] for r in one} == {"f_15a"} and {r["team"] for r in one} == {"1"}
    assert one[0]["kind"] == "aircraft" and one[0]["life"] == "344#1"
    # The game's own name, without its font's country mark; a player is never AI.
    assert {(r["VehicleName"], r["VehicleShortName"], r["VehicleNameKey"]) for r in one} == {("F-15A Eagle", "F-15A", "f_15a_0")}
    assert {(r["ai"], r["isPlayer"]) for r in one} == {(False, True)}
    assert {r["match"] for r in rows} == {doc["match"]}
    # Flying north: the look vector points +z, the heading is about 0.
    assert one[0]["dirZ"] == pytest.approx(1, abs=0.01) and min(one[0]["heading"], 360 - one[0]["heading"]) < 0.5
    # Without an entity stream nothing names uid 345: a kill's "victim pid" is not the victim's slot.
    two = [r for r in rows if r["player"] == "uid 345"]
    assert {r["event"] for r in two} >= {"position", "death", "hit_critical"}
    assert {r["alive"] for r in two if r["event"] == "position" and r["time"] > 11} == {0.0}  # the falling wreck
    tank = [r for r in rows if r["kind"] == "ground"]
    assert len(tank) == 21 and tank[0]["player"] == "uid 177" and tank[0]["Vehicle"] == ""
    assert {r["ai"] for r in tank} == {True} and tank[0]["VehicleName"] == ""
    assert tank[0]["heading"] == pytest.approx(90.0) and tank[0]["speed"] == pytest.approx(1.0, abs=0.01)


def test_kill_rows_where_it_happened(converted):
    t, doc, _ = converted
    rows = t.to_pylist()
    kill = next(r for r in rows if r["event"] == "kill")
    death = next(r for r in rows if r["event"] == "death")
    assert kill["player"] == "Pilot One" and kill["other"] == "uid 345" and kill["weapon"] == "us_aim9l_sidewinder"
    assert kill["time"] == pytest.approx(11.0)
    assert (death["x"], death["z"]) == pytest.approx((50.0, 1300.0 + 200 * 10))
    assert (kill["x"], kill["z"]) == pytest.approx((0.0, 1000.0 + 200 * 10))


def test_match_document(converted):
    _, doc, _ = converted
    assert doc["format"] == "heat3d-wt-replay-match" and doc["map"] == "99_testmap"
    assert doc["kills"][0]["killer"] == "Pilot One" and doc["kills"][0]["victim"] == "uid 345"
    assert doc["chat"] == [{"time": 15.0, "sender": "Pilot One", "text": "gg"}]
    c = doc["counts"]
    assert c["aircraftUids"] == 2 and c["groundUids"] == 1
    assert c["aircraftHz"] == pytest.approx(4.0) and c["groundHz"] == pytest.approx(1.0)
    assert c["unreadPackets"] == {}
    one = next(p for p in doc["players"] if p["name"] == "Pilot One")
    assert one["uids"] == [344] and one["vehicles"] == ["f_15a", "us_m1_abrams"]
    assert doc["selfCheck"]["lifeVehicleNotInPlayersCrafts"] == 0


def test_a_reused_uid_is_a_new_life(tmp_path):
    packets = [synth.packet(4, 0, synth.slots({0: (111, "Pilot One", 1)}))]
    for i in range(40):
        x = 0.0 if i < 20 else 20000.0  # spawned again far away
        packets.append(synth.packet(2, 1000 + i * 250, synth.flight([(344, x + i, 1000.0, 0.0, 0)])))
    f = tmp_path / "a.wrpl"
    f.write_bytes(synth.replay(packets, compress="zlib"))
    lives = convert.lives(convert.read([f]))
    assert [life.id for life in lives] == ["344#1", "344#2"]


def test_cli(tmp_path, capsys):
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "a.wrpl").write_bytes(battle("zlib"))
    (tmp_path / "in" / "bad.wrpl").write_bytes(b"not a replay" * 200)
    code = cli.main([str(tmp_path / "in"), "-o", str(tmp_path / "out")])
    out = capsys.readouterr().out
    assert code == 1  # the bad one
    assert "failed" in out and out.count("ok ") == 1
    # One file a battle by default; --loose keeps the table, the document and the sidecars apart.
    packed = list((tmp_path / "out" / "99-Testmap").iterdir())  # <Map>/<Map>_<Mode>_<Type>_<date>-<id>
    assert [p.suffix for p in packed] == [".3dheat"]
    with zipfile.ZipFile(packed[0]) as z:
        assert any(n.endswith(".match.json") for n in z.namelist())
    assert cli.main([str(tmp_path / "in" / "a.wrpl"), "-o", str(tmp_path / "loose"), "--loose"]) == 0
    assert list((tmp_path / "loose" / "99-Testmap").glob("*.match.json"))
    assert cli.main([str(tmp_path / "empty-folder-that-is-missing"), "-o", str(tmp_path / "o2")]) in (1, 2)


def test_parts_of_different_battles_are_refused(tmp_path):
    a, b = tmp_path / "a.wrpl", tmp_path / "b.wrpl"
    a.write_bytes(synth.replay([synth.packet(1, 0, b"")], session=1))
    b.write_bytes(synth.replay([synth.packet(1, 0, b"")], session=2))
    with pytest.raises(wrpl.FormatError):
        convert.read([a, b])


#: A folder with the public sample replays of github.com/llama-for3ver/wt_replay_decoder (tests/replays),
#: kept outside the repository; set HEAT3D_WT_SAMPLES to it.
SAMPLES = Path(os.environ["HEAT3D_WT_SAMPLES"]) if os.environ.get("HEAT3D_WT_SAMPLES") else None


@pytest.mark.local
@pytest.mark.skipif(SAMPLES is None or not (SAMPLES / "client_2.wrpl").exists(), reason="HEAT3D_WT_SAMPLES not set")
def test_real_2025_air_battle(tmp_path):
    """A client replay of a 2025 air battle (version 101301): what was checked by hand stays true."""
    _, doc = convert.convert([SAMPLES / "client_2.wrpl"], tmp_path)
    d = json.loads(doc.read_text(encoding="utf-8"))
    c = d["counts"]
    assert d["flightLayout"] == "2025"
    assert c["aircraftUids"] >= 30 and c["aircraftSamples"] > 38000
    assert 3.5 < c["aircraftHz"] < 4.5
    assert len(d["kills"]) == 29 and len(d["chat"]) == 11
    assert d["selfCheck"]["lifeVehicleInPlayersCrafts"] >= 10
    assert d["selfCheck"]["lifeVehicleNotInPlayersCrafts"] == 0


def test_names_from_a_localisation_table():
    raw = ('"<ID|readonly|noverify>";"<English>";"<German>"\r\n'
           '"la-7_0";"La-7";"La-7"\r\n"la-7_1";"La-7";"La-7"\r\n'
           '"yak-3_france_0";"▄Yak-3";"▄Jak-3"\r\n'
           '"ships/fishboat1_0";"Boat";"Boot"\r\n').encode("utf-8")
    n = names.Names(names.read_table(raw))
    assert n.lookup("la-7") == ("La-7", "La-7", "la-7_0")
    assert n.lookup("yak-3_france") == ("Yak-3", "Yak-3", "yak-3_france_0")  # the font's mark is dropped
    assert n.lookup("fishboat1", "ships")[0] == "Boat"
    assert n.lookup("no_such_plane") == ("", "", "")
    assert names.Names(names.read_table(raw, "<German>")).lookup("yak-3_france")[0] == "Jak-3"


def test_battle_mode_from_header_and_mission():
    raw = ('"<ID|readonly|noverify>";"<English>"\r\n"missions/_Dom";"[Domination]"\r\n'
           '"missions/_NDom2";"[┚ Domination #2]"\r\n').encode("utf-8")
    m = names.Missions(names.read_table(raw))
    assert m.lookup("missions/_Dom") == ("Domination", "") and m.lookup("missions/_NDom2")[0] == "Domination #2"
    r = convert.Replay([], {"difficulty": 0xBA, "locName": "missions/_NDom2;test_islands/name"}, {}, {}, {}, [],
                       [], [], 0, "", settings={"allowedUnitTypes": {"isTanksAllowed": False, "isShipsAllowed": True}})
    mode = convert.battle_mode(r, m)
    assert (mode["difficulty"], mode["difficultyName"], mode["gameMode"]) == ("SB", "simulator", "naval")
    assert (mode["missionMode"], mode["missionModeName"]) == ("NDom2", "Domination #2")
    h = {"map": "99_testmap", "startTime": 1793000000, "sessionId": "01123a9d00049d35", "difficulty": 0x30}
    assert convert.match_name(h) == "99_testmap_AB_2026-10-26_07-33-20_01123a9d00049d35"
    assert convert.match_name({**h, "difficulty": 0x77}) == "99_testmap_2026-10-26_07-33-20_01123a9d00049d35"


def _remote_battle() -> bytes:
    """
    The author flies north; uid 346 (another player) flies a steady left circle, but like a client replay the
    file has it as the client saw it: a received state every 1 s, and in between straight on at that state's
    velocity, rolled on at a constant rate, and snapped back at the next state.
    """
    packets = [synth.packet(4, 100, synth.slots({0: (111, "Pilot One", 1), 1: (222, "Pilot Two", 2)}))]
    radius, speed = 1000.0, 150.0
    w = speed / radius

    def truth(t):
        return radius * math.cos(w * t), 3000.0, radius * math.sin(w * t)

    for i in range(161):
        t = i * 0.25
        k = t - t % 1.0  # the last received state
        x0, y0, z0 = truth(k)
        vx, vz = -speed * math.sin(w * k), speed * math.cos(w * k)
        dt = t - k
        pos = (x0 + vx * dt, y0, z0 + vz * dt)
        compass = math.degrees(math.atan2(vx, vz))
        roll = 20.0 + 40.0 * dt  # spinning on between updates (packed sign)
        packets.append(synth.packet(2, 1000 + i * 250, synth.flight([
            (344, 0.0, 3000.0, 5000.0 + 200 * t, synth.attitude(0)),
            (346, *pos, synth.attitude(compass, 0.0, roll)),
        ])))
    return synth.replay(packets, RESULTS)


def test_dead_reckoning_is_marked_and_put_back_on_the_path(tmp_path):
    f = tmp_path / "r.wrpl"
    f.write_bytes(_remote_battle())
    table, _ = convert.convert([f], tmp_path / "out", names=NAMES)
    rows = [r for r in pq.read_table(table).to_pylist() if r["event"] == "position" and r["uid"] == 346]
    assert len(rows) == 161
    ext = [r for r in rows if r["extrapolated"]]
    assert 100 <= len(ext) <= 125  # three of every four samples, less the first run
    radius = 1000.0
    off_raw = max(abs(math.hypot(r["xRaw"], r["zRaw"]) - radius) for r in ext)
    # (the last second ends on the track's last sample, whose velocity is only the chord's)
    off = max(abs(math.hypot(r["x"], r["z"]) - radius) for r in ext if r["time"] < 40)
    assert off_raw > 6 and off < 0.1  # the straight line leaves the circle by 6.3 m; the cubic stays on it
    assert max(r["moved"] for r in ext) == pytest.approx(off_raw, abs=2)
    # The attitude between received states turns evenly instead of spinning on: the packed roll goes 20 to 50
    # deg (left wing down) and back each second; the table holds about -20 (right wing down positive).
    assert all(abs(r["roll"] + 20) < 1.5 for r in rows[4:-4] if r["extrapolated"])
    assert {round(r["rollRaw"]) for r in ext} >= {-30, -40}
    # The recording player's own aircraft is never moved.
    own = [r for r in pq.read_table(table).to_pylist() if r["uid"] == 344 and r["event"] == "position"]
    assert {r["moved"] for r in own} == {0.0}


def test_smoothing_can_be_switched_off(tmp_path):
    f = tmp_path / "r.wrpl"
    f.write_bytes(_remote_battle())
    table, doc = convert.convert([f], tmp_path / "out", smoothing=False, names=NAMES)
    rows = [r for r in pq.read_table(table).to_pylist() if r["event"] == "position" and r["uid"] == 346]
    assert any(r["extrapolated"] for r in rows)
    assert all((r["x"], r["z"]) == (r["xRaw"], r["zRaw"]) and r["moved"] == 0 for r in rows)
    assert json.loads(doc.read_text(encoding="utf-8"))["selfCheck"]["deadReckoning"]["on"] is False


def test_hit_rows_name_the_attacker_from_the_slot(tmp_path):
    """A hit whose attacker uid has no track at that moment is still put down to the slot's player."""
    packets = [synth.packet(4, 100, synth.slots({0: (111, "Pilot One", 1), 1: (222, "Pilot Two", 2)}))]
    for i in range(20):
        packets.append(synth.packet(2, 1000 + i * 250, synth.flight([(345, 50.0 * i, 3000.0, 0.0, 0)])))
        if i == 10:
            packets.append(synth.packet(4, None, synth.damage(345, 600, 1, "mig_29smt_9_19")))
    f = tmp_path / "h.wrpl"
    f.write_bytes(synth.replay(packets, RESULTS))
    table, _ = convert.convert([f], tmp_path / "out", names=NAMES)
    hit = next(r for r in pq.read_table(table).to_pylist() if r["event"].startswith("hit"))
    assert hit["other"] == "Pilot Two" and hit["weapon"] == "mig_29smt_9_19"


def test_weapon_and_ammunition_names():
    w = names.Weapons({"weapons/cannonshvaks": "20 mm ShVAK cannon", "weapons/cannonshvaks/short": "ShVAK",
                       "frag_i_t/name": "Fragmentation shell", "frag_i_t/name/short": "FI-T",
                       "weapons/us_aim9l_sidewinder": "AIM-9L"}, "test")
    assert w.lookup("gameData/Weapons/cannonShVAKS.blk") == ("20 mm ShVAK cannon", "ShVAK")
    assert w.lookup("frag_i_t") == ("Fragmentation shell", "FI-T")
    assert w.lookup("us_aim9l_sidewinder_default") == ("AIM-9L", "AIM-9L")
    assert w.lookup("nothing") == ("", "") and names.Weapons().lookup("frag_i_t") == ("", "")


def test_flight_entries_and_the_recording_players_instruments(tmp_path):
    word = synth.velocity_word(0.0, 0.0, 200.0)
    extras = {344: {"word": word, "seven": bytes([0x0B, 0x58, 0, 0, 0, 0x0F, 0]), "ammo": [250, 140],
                    "engines": [(7, None, None)]},
              345: {"word": word, "ammo": [100], "engines": [(8, None, 0)]}}
    packets = [synth.packet(1, 0, b""),
               synth.packet(4, 100, synth.slots({0: (111, "Pilot One", 1), 1: (222, "Pilot Two", 2)}))]
    for i in range(41):
        ms, t = 1000 + i * 250, i * 0.25
        packets.append(synth.packet(4, ms - 100, b"\x03\x58\x4a\xd0\x80\x02\x02\x00"
                                    + struct.pack("<Hf", 0, 150.0 + i) + struct.pack("<Hf", 240, 1.1)))
        packets.append(synth.packet(2, ms, synth.flight([
            (344, 0.0, 3000.0, 1000.0 + 200 * t, synth.attitude(0)),
            (345, 50.0, 3000.0, 1300.0 + 200 * t, synth.attitude(0))], extras=extras)))
    # The kill record's killer slot names 344 Pilot One, the recording player (no entity stream here).
    packets.append(synth.packet(4, None, synth.kill(344, 0, "f_15a", 345, 1, "us_aim9l_sidewinder")))
    packets.append(synth.packet(0, 12000, b""))
    f = tmp_path / "flight.wrpl"
    f.write_bytes(synth.replay(packets, RESULTS))
    table, doc = convert.convert([f], tmp_path / "out", names=NAMES, weapon_names=names.Weapons())
    rows = [r for r in pq.read_table(table).to_pylist() if r["event"] == "position" and r["kind"] == "aircraft"]
    one = [r for r in rows if r["player"] == "Pilot One"]
    two = [r for r in rows if r["player"] == "uid 345"]
    assert one and two
    assert all(r["vz"] == pytest.approx(200.0, abs=0.3) and abs(r["vx"]) < 0.5 for r in one + two)
    assert {r["engine"] for r in one} == {"running"} and {r["engine"] for r in two} == {"dead"}
    # The recording player's own: controls and rounds from its entry, airspeed and throttle from its cockpit.
    assert {r["ammo"] for r in one} == {"250 140"} and not any(r["ammo"] for r in two)
    assert one[5]["elevator"] == pytest.approx(3 / 7) and one[5]["aileron"] == pytest.approx(-3 / 7)
    assert one[5]["throttle"] == pytest.approx(1.1) and one[5]["ias"] == pytest.approx(155.0, abs=1.01)
    assert two[5]["ias"] is None or math.isnan(two[5]["ias"])
    d = json.loads(doc.read_text(encoding="utf-8"))
    assert d["authorInstruments"]["known"]["0"]["name"] == "ias"
    assert d["selfCheck"]["flightEntries"]["engineDead"]["lives"] == 1
    side = pq.read_table(table.with_name(table.name.replace(".parquet", ".flight.parquet"))).to_pylist()
    assert {r["ammo"] for r in side if r["uid"] == 345} == {"100"}


def server_battle(part: int = 0) -> bytes:
    """
    A server replay: its results name the players but leave their user ids empty (the slots
    hold them; the line-ups are in matchingInfo), and an aircraft turns right, banked 30 deg.
    """
    results = {
        "status": "success",
        "timePlayed": 30.0,
        "player": [
            {"name": "Pilot One", "userId": "", "team": 1, "kills": 1, "deaths": 0, "score": 500},
            {"name": "Driver Two", "userId": "", "team": 2, "kills": 0, "deaths": 1, "score": 100},
        ],
        "matchingInfo": {
            "111": {"crafts_info": {"__array": True, "array0": {"name": "us_m1_abrams"}, "array1": {"name": "f_15a"}}},
            "222": {"crafts_info": {"__array": True, "array0": {"name": "ussr_t_72"}}},
        },
    }
    packets = [synth.packet(1, 0, b""),
               synth.packet(4, 100, synth.slots({0: (111, "Pilot One", 1), 1: (222, "Driver Two", 2)}))]
    x = z = 0.0
    for i in range(81):
        compass = 10.0 * i * 0.25  # 10 deg/s to the right
        packets.append(synth.packet(2, 1000 + i * 250, synth.flight([(344, x, 2000.0, z, synth.attitude(compass, 0, -30))])))
        x += 200 * 0.25 * math.sin(math.radians(compass))
        z += 200 * 0.25 * math.cos(math.radians(compass))
    packets.append(synth.packet(0, 21000, b""))
    return synth.replay(packets, results, compress="zlib", server=True, part=part)


def test_server_replay_players_and_every_aircraft_checked(tmp_path):
    f = tmp_path / "0000.wrpl"
    f.write_bytes(server_battle())
    _, path = convert.convert([f], tmp_path / "out", names=NAMES)
    doc = json.loads(path.read_text(encoding="utf-8"))
    by_name = {p["name"]: p for p in doc["players"]}
    assert set(by_name) == {"Pilot One", "Driver Two"}
    assert by_name["Pilot One"]["userId"] == "111" and by_name["Pilot One"]["vehicles"] == ["us_m1_abrams", "f_15a"]
    assert by_name["Driver Two"]["userId"] == "222" and by_name["Driver Two"]["score"] == 100
    check = doc["selfCheck"]
    assert check["players"] == {"inResults": 2, "inSlots": 2, "roster": 2, "notInResults": 0, "resultsWithoutUserId": 2}
    att = check["aircraftAttitude"]
    assert att["checked"].startswith("every aircraft") and att["samples"] > 50
    assert att["headingVsTravelMedianDeg"] < 5 and att["turnsRollRightWingDownAgrees"] > 50
    assert att["turnsRollDisagrees"] == 0


def test_cli_reads_a_server_replay_zip(tmp_path, capsys):
    import zipfile

    z = tmp_path / "battle.zip"
    with zipfile.ZipFile(z, "w") as w:
        w.writestr("battle/0000.wrpl", server_battle(0))
        w.writestr("battle/0001.wrpl", server_battle(1))
        w.writestr("battle/readme.txt", "not a replay")
        w.writestr("../escape.wrpl", server_battle(2))  # read by its name only, never written outside
    empty = tmp_path / "empty.zip"
    with zipfile.ZipFile(empty, "w") as w:
        w.writestr("a.txt", "x")
    code = cli.main([str(z), str(empty), "-o", str(tmp_path / "out"), "--loose"])
    out = capsys.readouterr().out
    assert code == 1 and out.count("ok ") == 1 and "no .wrpl file in the zip" in out
    doc = json.loads(next((tmp_path / "out" / "99-Testmap").glob("*.match.json")).read_text(encoding="utf-8"))
    assert doc["files"] == ["0000.wrpl", "0001.wrpl", "escape.wrpl"]
    assert not (tmp_path / "escape.wrpl").exists()


def test_bomb_without_flight_records_falls_from_its_release_to_its_removal():
    from heat3d_ext_warthunder.convert import ballistic_fall

    rel = {"pos": [100.0, 3000.0, -50.0], "vel": [65.0, -1.0, 65.0]}
    fall = ballistic_fall(rel, 10.0, 35.0)
    assert fall[0][:4] == (10.0, 100.0, 3000.0, -50.0)
    assert abs(fall[-1][0] - 35.0) < 1e-9
    # Falling all the way, slowed by drag but not stopped: 25 s from 3 km ends low but above the sea.
    ys = [p[2] for p in fall]
    assert all(b < a for a, b in zip(ys, ys[1:]))
    assert 0 < ys[-1] < 3000 - 0.5 * 9.81 * 25 ** 2 + 400
    xs = [p[1] for p in fall]
    assert 100 + 65 * 20 < xs[-1] < 100 + 65 * 25
    assert all(abs(b[0] - a[0] - 0.1) < 1e-6 for a, b in zip(fall, fall[1:]))
    # A glide bomb's minutes, no velocity, no removal: no fall.
    assert ballistic_fall(rel, 10.0, 200.0) == []
    assert ballistic_fall({"pos": [0, 3000, 0]}, 10.0, 30.0) == []
    assert ballistic_fall(rel, 10.0, None) == []


def test_battle_result_from_the_authors_status():
    from types import SimpleNamespace
    roster = {"7": {"team": 1}, "8": {"team": 2}}
    lost = SimpleNamespace(results={"status": "fail", "authorUserId": "7"})
    assert convert.battle_result(lost, roster)["winner"] == "2"
    won = SimpleNamespace(results={"status": "success", "authorUserId": "8"})
    assert convert.battle_result(won, roster)["winner"] == "2"
    # A server replay: always `success`, no author - no winner.
    server = SimpleNamespace(results={"status": "success"})
    assert convert.battle_result(server, roster)["winner"] is None


def _board(loser_tail, winner_tickets=13600, winner_zones=2):
    """Two teams' scoreboard series: team 2 ends at `winner_tickets`, team 1's tickets run `loser_tail`."""
    one = [[10.0 + i, 0.0, v, 0] for i, v in enumerate([14000, *loser_tail])]
    two = [[10.0, 0.0, 14000, 0], [300.0, 900.0, winner_tickets, winner_zones]]
    return {"teams": {"1": one, "2": two}}


def test_the_battle_end_from_the_tickets():
    # Bled out while the other team held zones; lost to kills; all lost at once.
    assert convert.ticket_end(_board([900, 120, 60, 0]))["endReason"] == "capture"
    assert convert.ticket_end(_board([900, 120, 60, 0], winner_zones=0))["endReason"] == "tickets"
    assert convert.ticket_end(_board([9000, 6000, 0]))["endReason"] == "destruction"
    assert convert.ticket_end(_board([900, 0]))["winner"] == "2"
    # Both above 0: no winner from the tickets.
    end = convert.ticket_end(_board([900, 500]))
    assert end["winner"] is None and end["tickets"] == {"1": 500, "2": 13600}
    assert convert.ticket_end({"teams": {}}) is None


def test_a_server_replay_is_decided_by_the_tickets():
    from types import SimpleNamespace
    roster = {"7": {"team": 1}, "8": {"team": 2}}
    server = SimpleNamespace(results={"status": "success"})
    res = convert.battle_result(server, roster, _board([900, 120, 60, 0]))
    assert (res["winner"], res["source"], res["endReason"]) == ("2", "tickets", "capture")
    # A client replay's own status wins; the tickets still say how it ended where they agree.
    lost = SimpleNamespace(results={"status": "fail", "authorUserId": "7"})
    assert convert.battle_result(lost, roster, _board([900, 0]))["endReason"] == "capture"
    # Decided with both teams' tickets left, the winner holding more: time.
    won = SimpleNamespace(results={"status": "success", "authorUserId": "8"})
    assert convert.battle_result(won, roster, _board([900, 500]))["endReason"] == "time"
    # Left before the end: neither.
    left = SimpleNamespace(results={"authorUserId": "8"})
    res = convert.battle_result(left, roster, _board([900, 500]))
    assert res["winner"] is None and res["endReason"] is None


def test_the_verdict_and_what_was_not_read(converted):
    table, doc, _path = converted
    verdict = json.loads(table.schema.metadata[b"heat3d_check"])
    assert verdict["game"] == "warthunder" and doc["selfCheck"]["check"] == verdict
    whole = doc["selfCheck"]["completeness"]
    assert whole["lost"] == 0 and whole["types"]["chat"]["decoded"] == 1
    for t in whole["types"].values():
        assert t["seen"] == t["decoded"] + t["partial"] + t["raw"] + t["lost"] and min(t.values()) >= 0


def test_a_chat_line_that_does_not_parse_is_kept_whole(tmp_path, monkeypatch):
    def broken(_payload):
        raise wrpl.FormatError("new layout")

    monkeypatch.setattr(convert.wrpl, "read_chat", broken)
    f = tmp_path / "a.wrpl"
    f.write_bytes(battle())
    r = convert.read([f])
    assert not r.chat and [x[1] for x in r.raw].count(3) == 1
    assert convert.completeness(r, [])["types"]["chat"] == {"seen": 1, "decoded": 0, "partial": 0, "raw": 1, "lost": 0}
