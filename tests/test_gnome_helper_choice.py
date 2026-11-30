"""Which guest clipboard helper vncpxy picks."""

from __future__ import annotations

from pathlib import Path

import pytest

from vncpxy import clipboard
from vncpxy.clipboard import ClipboardBridge


def _executable(path: Path) -> str:
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return str(path)


def test_gnome_helper_is_used_when_present(tmp_path: Path, monkeypatch) -> None:
    helper = _executable(tmp_path / "container-gnome-clip")
    monkeypatch.setattr(clipboard, "GNOME_CLIP_HELPER", helper)
    bridge = ClipboardBridge()
    assert bridge._detect_helper_command("text/html") == (
        "container-gnome-clip",
        [helper, "text/html"],
    )


@pytest.mark.asyncio
async def test_file_drop_asks_the_gnome_helper_to_paste(tmp_path: Path, monkeypatch) -> None:
    helper = _executable(tmp_path / "container-gnome-clip")
    monkeypatch.setattr(clipboard, "GNOME_CLIP_HELPER", helper)
    calls: list[list[str]] = []

    async def fake_runner(cmd: list[str], data: bytes) -> tuple[bool, str]:
        calls.append(cmd)
        return True, "ok"

    monkeypatch.setattr(clipboard, "default_helper_runner", fake_runner)
    await ClipboardBridge().inject_file_uri("/srv/vnc-drop/a.txt")
    assert calls == [[helper, "text/uri-list", "--paste"]]


def test_firefox_choice_is_unchanged_without_gnome_helper(tmp_path: Path, monkeypatch) -> None:
    firefox = _executable(tmp_path / "container-wl-copy")
    monkeypatch.setattr(clipboard, "GNOME_CLIP_HELPER", str(tmp_path / "missing"))
    monkeypatch.setattr(clipboard, "FIREFOX_CLIP_HELPER", firefox)
    assert ClipboardBridge()._detect_helper_command("text/plain", trigger_paste=True) == (
        "container-wl-copy",
        [firefox, "text/plain", "--paste"],
    )


@pytest.mark.asyncio
async def test_guest_copies_name_the_watcher_that_sent_them(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(clipboard, "GNOME_CLIP_HELPER", str(tmp_path / "missing"))
    entry = await ClipboardBridge().receive_remote_selection("text/plain", b"x")
    assert entry.helper_used == "container-wl-watch"
    helper = _executable(tmp_path / "container-gnome-clip")
    monkeypatch.setattr(clipboard, "GNOME_CLIP_HELPER", helper)
    entry = await ClipboardBridge().receive_remote_selection("text/plain", b"x")
    assert entry.helper_used == "vncpxy-clip-agent"
