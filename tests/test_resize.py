"""The resize endpoint, with and without resize support."""

from __future__ import annotations

from pathlib import Path

import pytest
from aiohttp import ClientSession

from test_proxy_server import _start_test_server
from vncpxy.cli import parse_args


async def _resize(base_url: str) -> tuple[int, dict]:
    async with ClientSession() as session:
        async with session.post(
            f"{base_url}/api/resize?token=tok", json={"width": 1601, "height": 900}
        ) as resp:
            return resp.status, await resp.json()


@pytest.mark.asyncio
async def test_resize_unsupported_is_not_reported_as_success(tmp_path: Path) -> None:
    runner, base_url, _ = await _start_test_server(tmp_path, api_token="tok", no_resize=True)
    try:
        status, body = await _resize(base_url)
        assert status == 501
        assert body == {"ok": False, "error": "resizing is not supported by this instance"}
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_resize_default_behaviour_is_unchanged(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    runner, base_url, _ = await _start_test_server(tmp_path, api_token="tok")
    try:
        assert await _resize(base_url) == (200, {"ok": True, "width": 1600, "height": 900})
    finally:
        await runner.cleanup()


def test_no_resize_flag_and_env(monkeypatch) -> None:
    monkeypatch.delenv("VNCPXY_NO_RESIZE", raising=False)
    assert parse_args(["--api-token", "t"], default_config_files=[]).no_resize is False
    assert parse_args(["--api-token", "t", "--no-resize"], default_config_files=[]).no_resize
