"""Scroll steps received by the built-in synthetic RFB backend."""

from __future__ import annotations

import struct

import pytest

from vncpxy.rfb_backend import SyntheticRfbSession


@pytest.mark.asyncio
async def test_synthetic_backend_counts_scroll_steps() -> None:
    async def send(_data: bytes) -> None:
        pass

    session = SyntheticRfbSession(send)
    # Version, security choice and ClientInit
    for chunk in (b"RFB 003.008\n", b"\x01", b"\x01"):
        await session.feed_client_bytes(chunk)
    session.status.dirty = False

    for _ in range(3):
        for mask in (16, 0):
            await session.feed_client_bytes(struct.pack("!BBHH", 5, mask, 400, 300))

    assert session.status.scroll_counts == [0, 3, 0, 0]
    assert session.status.dirty
