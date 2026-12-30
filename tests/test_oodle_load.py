"""The game's Oodle library is opened without its own folder in the search (Arm runtimes lie beside it)."""

import ctypes
from pathlib import Path

import pytest
from heat3d_ext_warthunder import oodle

LOAD_WITH_ALTERED_SEARCH_PATH, SEARCH_DLL_LOAD_DIR = 0x8, 0x100


@pytest.mark.parametrize("first_fails", [False, True])
def test_its_own_folder_is_not_searched(monkeypatch, first_fails):
    modes = []

    def cdll(name, winmode=None):
        modes.append(winmode)
        if first_fails and len(modes) == 1:
            raise OSError("a dependency is missing")
        return "library"

    monkeypatch.setattr(oodle.sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "CDLL", cdll)
    assert oodle._open(Path("game/win-arm64ec/oo2core_9_win64.dll")) == "library"
    assert len(modes) == (2 if first_fails else 1)
    for mode in modes:
        # None is ctypes' default, which searches the library's own folder.
        assert mode is not None and not mode & (LOAD_WITH_ALTERED_SEARCH_PATH | SEARCH_DLL_LOAD_DIR)


def test_other_systems_open_it_plainly(monkeypatch):
    calls = []
    monkeypatch.setattr(oodle.sys, "platform", "linux")
    monkeypatch.setattr(ctypes, "CDLL", lambda name, **kw: calls.append(kw) or "library")
    assert oodle._open(Path("liboo2corelinux64.so.9")) == "library"
    assert calls == [{}]
