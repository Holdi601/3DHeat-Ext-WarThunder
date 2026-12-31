"""The health of a vehicle's parts over time (0xF09A): the message, its changes, and what the table says of a hit and
of a repair. Synthetic bytes only."""

from __future__ import annotations

import struct
from collections import Counter

import pyarrow.parquet as pq
import pytest

import synth
from heat3d_ext_warthunder import arsenal, convert, damage_parts, part_health
from test_ecs import battle_with_entities
from test_hits import _order

W = part_health.WHOLE


def snapshot(hp: list[int], there: list[bool] | None = None, count: int = 0) -> bytes:
    bits = ""
    for i, h in enumerate(hp):
        bits += f"{h & 255:08b}{h >> 8:08b}" + ("1" if there is None or there[i] else "0")
    bits += f"{count:08b}"
    bits += "0" * (-len(bits) % 8)
    return b"\x33" + synth.uleb(len(hp)) + b"\x00" + int(bits, 2).to_bytes(len(bits) // 8, "big")


def message(body: bytes, base: int, number: int, listed: bool = False, packed: bool = False) -> bytes:
    bits = len(body) * 8
    content = body + struct.pack("<iII", -bits if listed else bits, base, number)
    size = len(content) * 8
    inner = struct.pack("<i", size) + synth.lz4_literals(content) if packed else struct.pack("<i", -size) + content
    return synth.uleb(len(inner) * 8) + inner


def changed(a: bytes, b: bytes) -> bytes:
    return b"".join(struct.pack("<HB", i, y) for i, (x, y) in enumerate(zip(a, b)) if x != y)


def test_a_message_is_whole_a_list_of_changed_bytes_or_a_difference():
    """Three snapshots in the three ways the game sends them, plain and packed; parts beyond 127 need a longer count."""
    n = 130
    one = snapshot([W] * n)
    two = snapshot([W] * 5 + [0, 30000] + [W] * (n - 7), count=1)
    three = snapshot([W] * 5 + [W, 30000] + [W] * (n - 7), [i != 9 for i in range(n)], count=2)
    diff = bytes(x ^ y for x, y in zip(three, two))
    check: Counter = Counter()
    got = part_health.histories([
        ("a", 1.0, message(one, 0, 7, packed=True)),
        ("a", 2.0, message(changed(one, two), 7, 8, listed=True)),
        ("a", 3.0, message(diff, 8, 9)),
        ("a", 4.0, message(b"", 9, 10, listed=True)),
    ], check)["a"]
    assert [h.t for h in got] == [1.0, 2.0, 3.0, 4.0] and all(len(h.hp) == n for h in got)
    assert got[0].hp == (W,) * n
    assert got[1].hp[4:8] == (W, 0, 30000, W)
    assert got[2].hp[4:8] == (W, W, 30000, W) and [i for i, x in enumerate(got[2].there) if not x] == [9]
    assert got[3].hp == got[2].hp
    assert check["messages"] == 4 and not check["notRead"] and not check["withoutBase"]


def test_a_message_that_cannot_be_read_is_counted_not_guessed():
    check: Counter = Counter()
    one = snapshot([W] * 4)
    got = part_health.histories([
        ("a", 1.0, message(changed(one, one), 3, 4, listed=True)),      # its base was never sent
        ("a", 2.0, b"\x40\x01"),                                         # cut off
        ("a", 3.0, message(one + b"\x00\x00\x00", 0, 5)),                # does not fill
        ("a", 4.0, message(one, 0, 6)),
    ], check)
    assert [h.t for h in got["a"]] == [4.0]
    assert check["withoutBase"] == 1 and check["notRead"] == 2


def _history(*steps: tuple[float, list[float]]) -> list[part_health.Health]:
    return [part_health.Health(t, tuple(round(x * W) for x in hp), (True,) * len(hp)) for t, hp in steps]


def test_a_part_is_damaged_out_and_works_again():
    got = part_health.changes(_history((0, [1, 1]), (10, [0.6, 1]), (12, [0, 1]), (42, [1, 1])))
    assert [(c.t, c.part, c.state, round(c.health, 2)) for c in got] == [
        (10, 0, "damaged", 0.6), (12, 0, "out", 0.0), (42, 0, "repaired", 1.0)]


def test_a_recovery_in_steps_is_one_repair_and_a_scratch_is_none():
    rise = [(20 + i, [0.5 + 0.1 * i]) for i in range(1, 6)]
    got = part_health.changes(_history((0, [1]), (5, [0.995]), (20, [0.5]), *rise))
    assert [(c.t, c.state, round(c.health, 2)) for c in got] == [(20, "damaged", 0.5), (25, "repaired", 1.0)]


def test_a_hit_says_what_it_did_to_every_part_and_the_unit_when_it_worked_again(tmp_path, monkeypatch):
    """
    Two hits on the tank 177 (entity 3): the first knocks out its driver and its engine and hurts the gunner, the second
    does nothing to any part. The engine works again 8 s later. A third vehicle's hits stay "not known".
    """
    names = ["body_front_dm", "driver_dm", "gunner_dm", "engine_dm", "ammo_body_01_dm"]
    po = _order(set(names))
    po._parts["germ_flakpz_gepard"] = po.parts("test_tank")
    assert po.parts("test_tank") == names
    monkeypatch.setattr(damage_parts.PartOrder, "from_game", classmethod(lambda cls, game=None, archive=None: po))
    monkeypatch.setattr(arsenal.Arsenal, "from_game", classmethod(lambda cls, game=None: cls()))
    # The message names one part more than the install does: it is counted, never named.
    whole = snapshot([W] * 6)
    hurt = snapshot([W // 2, 0, W // 4, 0, W, 0])
    back = snapshot([W // 2, 0, W // 4, W, W, 0])

    def health(ms: int, body: bytes) -> bytes:
        return synth.packet(4, ms, synth.unit_message(3, 0xF09A, body))

    more = [health(1000, message(whole, 0, 1)),
            synth.packet(4, 10900, synth.unit_message(3, 0xF0E9, synth.hit_effect(344, 7, (983, 328, -197)))),
            health(10900, message(changed(whole, hurt), 1, 2, listed=True)),
            synth.packet(4, 14000, synth.unit_message(3, 0xF0E9, synth.hit_effect(344, 8, (983, 328, -197)))),
            health(18900, message(changed(hurt, back), 2, 3, listed=True)),
            health(20000, message(b"", 3, 4, listed=True)),
            synth.packet(4, 20500, synth.unit_message(2, 0xF0E9, synth.hit_effect(344, 9, (983, 328, -197))))]
    f = tmp_path / "h.wrpl"
    f.write_bytes(battle_with_entities(more, version=101421))
    tpath, _ = convert.convert([f], tmp_path / "out")
    rows = pq.read_table(tpath).to_pylist()
    first, second, other = [r for r in rows if r["event"] == "shot"]
    assert first["damagedParts"] == "driver_dm,gunner_dm,engine_dm" and first["damagedHealth"] == "0,25,0"
    assert first["damagedGroups"] == "crew,engine" and first["crewDamaged"] == 2
    assert first["damagedFrom"] == "health"
    assert second["damagedFrom"] == "health" and not second["damagedParts"]
    assert not other["damagedFrom"] and not other["damagedParts"]
    parts = [r for r in rows if r["event"] == "module"]
    assert [(round(r["time"], 1), r["partName"], r["partGroup"], r["moduleState"], round(r["partHealth"], 2))
            for r in parts] == [
        (10.9, "driver_dm", "crew", "out", 0.0), (10.9, "gunner_dm", "crew", "damaged", 0.25),
        (10.9, "engine_dm", "engine", "out", 0.0), (18.9, "engine_dm", "engine", "repaired", 1.0)]
    assert {r["other"] for r in parts[:3]} == {first["player"]} and not parts[3]["other"]


@pytest.mark.parametrize("later", [False, True])
def test_the_message_every_unit_gets_as_it_spawns_is_no_repair(tmp_path, later):
    """0xF033 comes once at every spawn; only one that comes later is a repair (an aircraft on an airfield)."""
    more = [synth.packet(4, 1100, synth.unit_message(3, 0xF033, b""))]
    if later:
        more.append(synth.packet(4, 15000, synth.unit_message(3, 0xF033, b"")))
    f = tmp_path / "r.wrpl"
    f.write_bytes(battle_with_entities(more))
    tpath, _ = convert.convert([f], tmp_path / "out")
    got = [round(r["time"], 1) for r in pq.read_table(tpath).to_pylist() if r["event"] == "repair"]
    assert got == ([15.0] if later else [])
