"""Explosions (0xD08E): each once, what burst, and of what calibre. All made up."""

from __future__ import annotations

import math
import struct

import pytest
import synth

from heat3d_ext_warthunder import arsenal, convert, wrpl


def boom(number: int, pos: tuple[float, float, float], way: tuple[float, float, float]) -> bytes:
    return b"\x02\x58" + synth.le(wrpl.EXPLOSION, 2) + synth.id_fields({
        1: (32, synth.le(number, 4)), 2: (96, struct.pack("<3f", *pos)), 3: (32, struct.pack("<f", 1.0)),
        4: (96, struct.pack("<3f", *way))})


def test_a_burst_sent_twice_is_one(tmp_path):
    a = boom(551, (1.0, 2.0, 3.0), (1.0, 0.0, 0.0))
    b = boom(551, (1.0, 2.0, 4.0), (1.0, 0.0, 0.0))
    path = tmp_path / "x.wrpl"
    # Twice in a row at one time; another place; the first again, later: a burst of its own.
    path.write_bytes(synth.replay([synth.packet(4, 1000, a), synth.packet(4, 1000, a), synth.packet(4, 1000, b),
                                   synth.packet(4, 2000, a)]))
    r = convert.read([path])
    assert [(e["t"], e["pos"][2]) for e in r.explosions] == [(1.0, 3.0), (1.0, 4.0), (2.0, 3.0)]
    assert r.packets["explosions"] == 4 and r.packets["explosions sent twice"] == 1
    assert [x["effect"] for x in convert._effects(r)] == ["autocannon"] * 3


@pytest.mark.parametrize("number, down, effect", [
    (550, 0.2, "autocannon"), (552, -0.9, "autocannon"), (396, -0.85, "artillery"), (396, 0.0, "autocannon"),
    (8, -0.8, "artillery_ranging"), (8, 0.1, "autocannon"), (9, 0.0, "shell"), (815, 0.0, "heat"),
    (0xFFFFFFFF, 0.0, ""), (12, 0.0, "")])
def test_what_burst(number, down, effect):
    assert convert.burst_effect(synth.le(number, 4).hex(), down) == effect


def test_the_calibre_is_the_guns_on_the_shells_line():
    arms = arsenal.Arsenal()
    arms.archive = object()
    arms._guns = {
        "tank_a": [arsenal.Gun("a", 88.0, {"he": ("HE", None), "ap": ("AP", None)}), arsenal.Gun("m", 7.92, {"b": ("AP", None)})],
        "tank_b": [arsenal.Gun("b", 75.0, {"he": ("HE", None)}), arsenal.Gun("c", 105.0, {"he": ("HE", None)})],
    }

    def stands(life: str, vehicle: str, x: float) -> list[dict]:
        return [{"event": "position", "life": life, "Vehicle": vehicle, "time": t, "x": x, "y": 0.0, "z": 0.0}
                for t in (0.0, 10.0)]

    def burst(x: float, z: float, way: tuple[float, float, float]) -> dict:
        n = math.sqrt(sum(c * c for c in way))
        return {"event": "explosion", "effect": "shell", "time": 5.0, "x": x, "y": 1.5, "z": z,
                "dirX": way[0] / n, "dirY": way[1] / n, "dirZ": way[2] / n}

    one, two, none = burst(0, 100, (0, 0, 1)), burst(500, 100, (0, 0, 1)), burst(250, 100, (0, 0, 1))
    done = convert.burst_calibres(stands("1", "tank_a", 0.0) + stands("2", "tank_b", 500.0) + [one, two, none], arms)
    assert one["calibre"] == 88.0
    # Two calibres could have fired it; nobody on the line: not said.
    assert "calibre" not in two and "calibre" not in none
    assert done == {"bursts": 3, "onALine": 2, "calibre": 1}
