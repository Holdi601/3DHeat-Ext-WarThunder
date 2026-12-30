"""The index over the game's packs is read once per run, and again when the packs change."""

from heat3d_ext_warthunder import collision
from levelsynth import grp_pack


def _pack(path, name):
    path.write_bytes(grp_pack({name: (collision.COLLISION_CLASS, b"shape")}))


def test_the_packs_are_read_once_until_they_change(tmp_path, monkeypatch):
    read = []
    table = collision.grp_table
    monkeypatch.setattr(collision, "grp_table", lambda p: read.append(p.name) or table(p))
    monkeypatch.setattr(collision, "_shared", {})
    _pack(tmp_path / "a.grp", "tank_collision")

    first = collision.shared_index(tmp_path)
    assert first.collision("tank") and collision.shared_index(tmp_path) is first
    assert read == ["a.grp"]

    _pack(tmp_path / "b.grp", "plane_collision")
    second = collision.shared_index(tmp_path)
    assert second is not first and second.collision("plane") and second.collision("tank")


def test_a_folder_that_is_not_there_is_an_empty_index(tmp_path):
    assert collision.shared_index(tmp_path / "none").collision("tank") is None
