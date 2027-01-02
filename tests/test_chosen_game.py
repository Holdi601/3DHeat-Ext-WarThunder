"""The game folder the user chose in the window reaches every program that reads the game."""

from __future__ import annotations

from pathlib import Path

from heat3d_ext_warthunder import standalone_spec as s


def _argvs(tmp_path):
    values = {"src": str(tmp_path), "out": str(tmp_path / "out")}
    for t in s.SPEC.tasks:
        if t.id in ("replays",):
            yield t.id, t.argv(values, tmp_path)
    if s.SPEC.replays:
        yield "replays of the app", s.SPEC.replays.convert(tmp_path / "a", tmp_path / "out")


def test_the_chosen_game_folder_reaches_the_converter(tmp_path, monkeypatch):
    chosen = tmp_path / "My games" / "The game"
    monkeypatch.setattr(s, "game_folders", lambda spec: {"warthunder": chosen})
    seen = dict(_argvs(tmp_path))
    assert len(seen) == 2
    for what, argv in seen.items():
        assert argv[argv.index("--game") + 1] == str(chosen), what
    monkeypatch.setattr(s, "game_folders", lambda spec: {"warthunder": None})
    for what, argv in _argvs(tmp_path):
        assert "--game" not in argv, what


def test_the_replay_command_reads_the_game_it_was_given(tmp_path, monkeypatch):
    from heat3d_ext_warthunder import cli

    got = {}

    def convert(files, out, **kw):
        got.update(kw)
        raise ValueError("seen")

    monkeypatch.setattr(cli, "battles", lambda paths, scratch: ({"b": [Path("b.wrpl")]}, []))
    monkeypatch.setattr(cli.names, "load", lambda game: {"a": 1})
    monkeypatch.setattr(cli.names, "load_weapons", lambda game: {})
    monkeypatch.setattr(cli, "convert", convert)
    assert cli.main(["b.wrpl", "-o", str(tmp_path), "--game", "G"]) == 1
    assert got["game"] == "G"
