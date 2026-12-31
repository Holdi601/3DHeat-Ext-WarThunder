"""
The health of every part of a vehicle over time (message 0xF09A, DvmUnreliableHpReflectionData, to a unit): what each
hit really damaged, which part was knocked out when, and when it worked again (a repaired track, a replaced gunner).

Server replays carry it for nearly every vehicle a player drives, a client's own replay for its recording player's
vehicles.

One message, as read here:

* a varint: the number of bits that follow it;
* an int32 `size`: below 0 the content is as it is (-size bits, counted from after the int32), above 0 an LZ4 block
  of `size` bits;
* the content: the body, an int32 with the body's own bits (its sign as above), a u32 `base` and a u32 `number`.

The body is a snapshot of the parts' state, or its change against snapshot `base` (0: none, the body is whole):

* packed as it is (int32 below 0): entries of a u16 place and a u8 value: the snapshot's byte at that place is now
  that value (no entry: nothing changed);
* else as many bytes as the snapshot, to XOR with it.

A snapshot: a byte (two equal half bytes, not read), the number of parts (a varint), a byte 0, then per part 17 bits,
the first bit the highest: its health (u16, low byte first; 65535 whole, 0 out) and whether it is there (an
ammunition rack that was used up is not); then a byte that counts up about twice a minute (not read).

The parts are the vehicle's own list (damage_parts.py, as 0xF13A numbers them); the message goes on past its end with
some the install's list does not name.

Checked on 45 server and 104 client battles: all 210,069 messages decode against the snapshot they name; of 8,765
parts the server reported damaged on their own (0xF13A) 8,759 lost health in the same moment. In a dozen of them,
tanks with a track at 0 moved a median 0 m until it came back and 26 m in the 25 s after.
"""

from __future__ import annotations

import struct
from collections import Counter
from typing import Any, Iterable, NamedTuple

import numpy as np

from .ecs import FormatError, lz4_block

MESSAGE = 0xF09A
WHOLE = 65535
#: A change of less than this share of a part's health is not reported (rounding, a scratch).
LEAST = 0.01
#: Seconds between two steps of a part getting better that still are one recovery (a crew member's in steps of 2.5 %).
STEP_GAP = 5.0
#: Kinds of parts (damage_parts.part_group) whose changes are not written: plates and what lines them.
PLATES = ("armour",)
PLATE_NAMES = ("spall_liner", "composite_armor", "ex_decor", "ex_armor", "era_")


class Health(NamedTuple):
    """A unit's parts at a moment: each one's health (0..65535) and whether it is there."""

    t: float
    hp: tuple[int, ...]
    there: tuple[bool, ...]


class Change(NamedTuple):
    """A part's change: `state` damaged, out (health 0) or repaired; `health` 0..1 after it."""

    t: float
    part: int
    state: str
    health: float


def _varint(b: bytes, at: int) -> tuple[int, int]:
    v = shift = 0
    while True:
        if at >= len(b) or shift > 28:
            raise FormatError("a varint that does not end")
        c = b[at]
        at += 1
        v |= (c & 0x7F) << shift
        shift += 7
        if c < 0x80:
            return v, at


def read_message(body: bytes) -> tuple[int, int, bool, bytes]:
    """(base, number, whether the body is a list of changed bytes, the body)."""
    bits, at = _varint(body, 0)
    if len(body) - at < (bits + 7) // 8 or bits < 32:
        raise FormatError("part health: shorter than it says")
    size = struct.unpack_from("<i", body, at)[0]
    raw = body[at + 4 : at + (bits + 7) // 8]
    if size > 0:
        raw = lz4_block(raw, limit=1 << 16)
        if len(raw) != (size + 7) // 8:
            raise FormatError("part health: another length unpacked than it says")
    if len(raw) < 12:
        raise FormatError("part health: no room for its numbers")
    inner, base, number = struct.unpack("<iII", raw[-12:])
    return base, number, inner <= 0, raw[:-12]  # 0 bits: nothing changed


def patch(snapshot: bytes, listed: bool, body: bytes) -> bytes:
    """The snapshot a change makes of the one it builds on."""
    if listed:
        if len(body) % 3:
            raise FormatError("part health: a list of changes with a rest")
        out = bytearray(snapshot)
        for k in range(0, len(body), 3):
            i = body[k] | body[k + 1] << 8
            if i >= len(out):
                raise FormatError("part health: a change past the end")
            out[i] = body[k + 2]
        return bytes(out)
    if len(body) != len(snapshot):
        raise FormatError("part health: a change of another length")
    return bytes(a ^ b for a, b in zip(body, snapshot))


def read_snapshot(s: bytes, t: float = 0.0) -> Health:
    n, at = _varint(s, 1)
    at += 1
    bits = (len(s) - at) * 8
    rest = bits - 17 * n - 8
    if n == 0 or not 0 <= rest < 8:
        raise FormatError("part health: the parts do not fill it")
    each = np.unpackbits(np.frombuffer(s, np.uint8, offset=at))[: 17 * n].reshape(n, 17)
    bytes_ = np.packbits(each[:, :16], axis=1).astype(np.int64)
    return Health(t, tuple((bytes_[:, 0] | bytes_[:, 1] << 8).tolist()), tuple((each[:, 16] == 1).tolist()))


def histories(messages: Iterable[tuple[Any, float, bytes]], check: Counter | None = None) -> dict[Any, list[Health]]:
    """Each unit's health over time from its messages (key, time, body), in the order they came."""
    check = check if check is not None else Counter()
    kept: dict[Any, dict[int, bytes]] = {}
    out: dict[Any, list[Health]] = {}
    for key, t, body in messages:
        check["messages"] += 1
        try:
            base, number, listed, raw = read_message(body)
            had = kept.setdefault(key, {})
            if base == 0 and not listed:
                snap = raw
            elif base in had:
                snap = patch(had[base], listed, raw)
            else:
                check["withoutBase"] += 1
                continue
            health = read_snapshot(snap, t)
        except (FormatError, IndexError, struct.error):
            check["notRead"] += 1
            continue
        had[number] = snap
        out.setdefault(key, []).append(health)
    check["units"] = len(out)
    return out


def changes(history: list[Health]) -> list[Change]:
    """
    What happened to each part, in time order. A part that gets better in steps (a crew member's health) is one
    `repaired`, at the last step with the health it reached; a part back from 0 is `repaired` at once (from then on it
    works), and once more where its health goes on rising.
    """
    out: list[Change] = []
    rising: dict[int, tuple[float, int]] = {}
    step = LEAST * WHOLE

    def settle(i: int) -> None:
        r = rising.pop(i, None)
        if r is not None:
            out.append(Change(r[0], i, "repaired", r[1] / WHOLE))

    # A scratch below LEAST is not lost: it counts with the ones after it.
    seen: list[int] = list(history[0].hp) if history else []
    for h in history[1:]:
        if len(h.hp) != len(seen):
            seen = list(h.hp)
            rising.clear()
            continue
        for i, now in enumerate(h.hp):
            was = seen[i]
            r = rising.get(i)
            if r is not None and h.t - r[0] > STEP_GAP:
                settle(i)
            if now == was or (abs(now - was) < step and now not in (0, WHOLE)):
                continue
            seen[i] = now
            if now < was:
                settle(i)
                out.append(Change(h.t, i, "out" if now == 0 else "damaged", now / WHOLE))
            elif was == 0:
                out.append(Change(h.t, i, "repaired", now / WHOLE))
            else:
                rising[i] = (h.t, now)
    for i in list(rising):
        settle(i)
    out.sort(key=lambda c: (c.t, c.part))
    return out


def is_plate(name: str, group: str) -> bool:
    """Armour and what lines it: not a part that stops working."""
    return group in PLATES or name.startswith(PLATE_NAMES)
