"""Unit tests for Channel 0x0001 multi-MIME ClipboardBridge."""

from __future__ import annotations

import pytest

from vncpxy.clipboard import ClipboardBridge
from vncpxy.protocol import (
    CHANNEL_CLIPBOARD,
    OP_INIT,
    decode_clipboard_payload,
    encode_clipboard_payload,
    pack_extension_frame,
    unpack_extension_frame,
)


@pytest.mark.asyncio
async def test_clipboard_client_frames_for_text_html_and_png() -> None:
    helper_invocations: list[tuple[list[str], bytes]] = []

    async def fake_helper(cmd: list[str], data: bytes) -> tuple[bool, str]:
        helper_invocations.append((cmd, data))
        return True, "ok"

    bridge = ClipboardBridge(helper_runner=fake_helper)

    # 1. text/plain
    frame_txt = unpack_extension_frame(
        pack_extension_frame(
            CHANNEL_CLIPBOARD,
            OP_INIT,
            101,
            encode_clipboard_payload("text/plain", "Hello VNC Clipboard"),
        )
    )
    entry_txt = await bridge.handle_frame(frame_txt)
    assert entry_txt is not None
    assert entry_txt.mime_type == "text/plain"
    assert entry_txt.data == b"Hello VNC Clipboard"
    assert entry_txt.helper_ok is True

    # 2. text/html
    html_snippet = "<b>Rich HTML Content</b>"
    frame_html = unpack_extension_frame(
        pack_extension_frame(
            CHANNEL_CLIPBOARD,
            OP_INIT,
            102,
            encode_clipboard_payload("text/html", html_snippet),
        )
    )
    entry_html = await bridge.handle_frame(frame_html)
    assert entry_html is not None
    assert entry_html.mime_type == "text/html"
    assert entry_html.data == html_snippet.encode("utf-8")

    # 3. image/png
    png_data = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
    frame_png = unpack_extension_frame(
        pack_extension_frame(
            CHANNEL_CLIPBOARD,
            OP_INIT,
            103,
            encode_clipboard_payload("image/png", png_data),
        )
    )
    entry_png = await bridge.handle_frame(frame_png)
    assert entry_png is not None
    assert entry_png.mime_type == "image/png"
    assert entry_png.data == png_data
    assert len(helper_invocations) == 3
    assert helper_invocations[2][0] == ["wl-copy", "--type", "image/png"]


@pytest.mark.asyncio
async def test_server_to_client_clipboard_broadcast() -> None:
    sent_frames: list[bytes] = []

    async def send_cb(data: bytes) -> None:
        sent_frames.append(data)

    async def fake_helper(cmd: list[str], data: bytes) -> tuple[bool, str]:
        return True, "ok"

    bridge = ClipboardBridge(send_frame=send_cb, helper_runner=fake_helper)
    await bridge.set_selection(
        "text/plain",
        "Server-originated text",
        source="server",
        broadcast_to_client=True,
    )

    assert len(sent_frames) == 1
    frame = unpack_extension_frame(sent_frames[0])
    assert frame.channel_id == CHANNEL_CLIPBOARD
    assert frame.opcode == OP_INIT
    mime, raw = decode_clipboard_payload(frame.payload)
    assert mime == "text/plain"
    assert raw == b"Server-originated text"
