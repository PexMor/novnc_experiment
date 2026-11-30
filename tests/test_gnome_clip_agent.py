"""Pure logic of the GNOME guest clipboard agent (no GNOME or D-Bus needed)."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
from pathlib import Path

import pytest

AGENT = Path(__file__).parents[1] / "docker/gnome/rootfs/usr/local/bin/vncpxy-clip-agent"


@pytest.fixture(scope="module")
def agent():
    loader = importlib.machinery.SourceFileLoader("clip_agent", str(AGENT))
    spec = importlib.util.spec_from_loader("clip_agent", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_offered_and_forwarded_types(agent) -> None:
    assert "UTF8_STRING" in agent.offered_types("text/plain")
    assert agent.offered_types("text/html") == ["text/html"]
    assert agent.choose_type(["text/html", "image/png"]) == ("image/png", "image/png")
    assert agent.choose_type(["text/plain", "text/html"]) == ("text/html", "text/html")
    assert agent.choose_type(["text/plain", "text/plain;charset=utf-8"]) == (
        "text/plain",
        "text/plain;charset=utf-8",
    )
    assert agent.choose_type(["application/x-private"]) is None


@pytest.fixture
def dirs(tmp_path: Path) -> tuple[Path, Path]:
    staging, downloads = tmp_path / "staging", tmp_path / "Downloads"
    staging.mkdir()
    downloads.mkdir()
    return staging, downloads


def test_dropped_file_uri_is_encoded_and_linked(agent, dirs) -> None:
    staging, downloads = dirs
    dropped = staging / "my report #1.txt"
    dropped.write_text("x")
    out = agent.prepare_dropped_files(
        f"file://{dropped}\r\n".encode(), staging, downloads, None
    )
    assert out == f"{dropped.as_uri()}\r\n".encode()
    assert "%20" in out.decode() and "%23" in out.decode()
    assert os.readlink(downloads / dropped.name) == str(dropped)
    # Dropping the same file again reuses the link
    agent.prepare_dropped_files(out, staging, downloads, None)
    assert [p.name for p in downloads.iterdir()] == [dropped.name]


def test_existing_download_is_never_replaced(agent, dirs) -> None:
    staging, downloads = dirs
    (staging / "a.txt").write_text("new")
    (downloads / "a.txt").write_text("precious")
    (downloads / "a (1).txt").symlink_to("/somewhere/else")
    agent.prepare_dropped_files(
        f"file://{staging / 'a.txt'}\r\n".encode(), staging, downloads, None
    )
    assert (downloads / "a.txt").read_text() == "precious"
    assert os.readlink(downloads / "a (1).txt") == "/somewhere/else"
    assert os.readlink(downloads / "a (2).txt") == str(staging / "a.txt")


def test_link_uses_the_host_spelling_when_it_resolves(agent, dirs, tmp_path) -> None:
    staging, downloads = dirs
    (staging / "b.txt").write_text("x")
    host = tmp_path / "run" / "vnc-drop-gnome"
    agent.alias_host_staging(staging, host)
    agent.prepare_dropped_files(
        f"file://{staging / 'b.txt'}\r\n".encode(), staging, downloads, host
    )
    assert os.readlink(downloads / "b.txt") == str(host / "b.txt")


def test_other_uris_pass_through_without_links(agent, dirs) -> None:
    staging, downloads = dirs
    data = b"file:///etc/passwd\r\nhttps://example.org/x\r\n"
    assert agent.prepare_dropped_files(data, staging, downloads, None) == data
    assert not list(downloads.iterdir())
