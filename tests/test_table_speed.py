"""The fast table and sample lookup give exactly what the plain versions gave (synthetic rows only)."""

import bisect
import json
import random

import numpy as np
import pyarrow as pa

from heat3d_ext_warthunder import convert as c


def _plain_table(data):
    """The table as it was built before: every row asked for every column."""
    arrays, fields = [], []
    for name, kind in c.COLUMNS:
        values = [row.get(name) for row in data]
        if kind == "str":
            arr = pa.array(["" if v is None else str(v) for v in values], type=pa.string()).dictionary_encode()
            fields.append(pa.field(name, pa.dictionary(pa.int32(), pa.string())))
        elif kind == "bool":
            arr = pa.array([None if v is None else bool(v) for v in values], type=pa.bool_())
            fields.append(pa.field(name, pa.bool_()))
        elif kind == "i16":
            mask = np.array([v is None for v in values], dtype=bool)
            arr = pa.array(np.array([0 if v is None else v for v in values], dtype=np.int16), mask=mask)
            fields.append(pa.field(name, pa.int16()))
        else:
            t = pa.float64() if kind == "f64" else pa.float32()
            arr = pa.array(np.array([np.nan if v is None else v for v in values], dtype=float), type=t,
                           from_pandas=True)
            fields.append(pa.field(name, t))
        arrays.append(arr)
    return pa.Table.from_arrays(arrays, schema=pa.schema(fields, metadata={"heat3d": json.dumps(c.HINTS)}))


def _rows(n, seed=7):
    rnd = random.Random(seed)
    kinds = dict(c.COLUMNS)
    names = list(kinds)
    out = []
    for _ in range(n):
        row = {"unknownExtra": 1}
        for name in rnd.sample(names, 12):
            k = kinds[name]
            r = rnd.random()
            if r < 0.15:
                row[name] = None
            elif k == "str":
                row[name] = rnd.choice(["a", "b", "", 3, 2.5, True])
            elif k == "bool":
                row[name] = rnd.choice([True, False, 0, 1])
            elif k == "i16":
                row[name] = rnd.randint(-30000, 30000)
            else:
                row[name] = rnd.choice([rnd.uniform(-1e4, 1e4), rnd.randint(-5, 5), True, float("nan"),
                                        np.float32(1.25)])
        out.append(row)
    return out


def test_table_same_as_plain():
    for data in ([], _rows(1), _rows(500)):
        assert c.table(data).equals(_plain_table(data), check_metadata=True)


def _plain_where(life, t):
    """`_where` as it was: the samples' times listed on every call."""
    ts = [s.t for s in life.samples]
    i = bisect.bisect_right(ts, t) - 1
    if i < 0:
        first = life.samples[0]
        return first if first.t - t <= 0.05 else None
    a = life.samples[i]
    if t - a.t > c.wrpl.NEAR[life.kind]:
        return None
    if i + 1 < len(life.samples) and a.t < t:
        b = life.samples[i + 1]
        f = (t - a.t) / (b.t - a.t) if b.t > a.t else 0.0
        f = max(0.0, min(1.0, f))
        return c.Sample(t, a.x + (b.x - a.x) * f, a.y + (b.y - a.y) * f, a.z + (b.z - a.z) * f, a.attitude, a.angles,
                        smooth_angles=a.smooth_angles)
    return a


def test_where_same_as_plain():
    samples = [c.Sample(t, t, 0.0, -t) for t in (0.0, 0.5, 0.5, 1.0, 4.0, 4.2, 30.0)]
    for kind in ("ground", "air"):
        life = c.Life(uid=1, kind=kind, n=0, samples=samples)
        for t in (-1.0, -0.03, 0.0, 0.25, 0.5, 0.75, 1.0, 2.0, 3.5, 4.0, 4.1, 4.2, 9.0, 20.0, 30.0, 31.0, 100.0):
            assert c._where(life, t) == _plain_where(life, t)


def test_flag_same_as_one_bit():
    from heat3d_ext_warthunder import wrpl

    rnd = random.Random(3)
    data = bytes(rnd.randrange(256) for _ in range(64))
    a, b = wrpl.Bits(data), wrpl.Bits(data)
    while a.pos < a.n:
        assert a.flag() == (b.bits(1) == 1)
        assert a.pos == b.pos
        if rnd.random() < 0.2:
            n = rnd.randint(1, 9)
            if a.pos + n <= a.n:
                assert a.bits(n) == b.bits(n)
    for r in (a, b):
        try:
            r.flag()
        except EOFError as e:
            assert "past" in str(e)
        else:
            raise AssertionError("read past the end")


def test_rle_cached_same_as_uncached():
    from heat3d_ext_warthunder import wrpl

    rnd = random.Random(5)
    for _ in range(300):
        src = bytes(rnd.randrange(256) for _ in range(rnd.randint(1, 12))) + bytes([rnd.choice([111, 222])])
        first = wrpl._rle(src)
        assert wrpl._rle(src) == first == wrpl._rle.__wrapped__(src)
