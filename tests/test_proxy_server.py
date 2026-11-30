"""Integration tests for RFB 3.8 backends, token authentication, and WebSocket 0xFE multiplexing."""

from __future__ import annotations

import asyncio
import json
import struct
from pathlib import Path

import pytest
from aiohttp import ClientSession, WSServerHandshakeError, web

from vncpxy.protocol import (
    CHANNEL_CLIPBOARD,
    CHANNEL_ECHO_DEMO,
    CHANNEL_FILE_TRANSFER,
    OP_ACK,
    OP_DATA_CHUNK,
    OP_EOF,
    OP_INIT,
    decode_ack_payload,
    decode_clipboard_payload,
    encode_clipboard_payload,
    encode_file_init,
    is_extension_frame,
    pack_extension_frame,
    unpack_extension_frame,
)
from vncpxy.server import VncProxyService, create_app


async def _start_test_server(
    tmp_path: Path,
    *,
    api_token: str = "secret-test-token",
    rfb_backend: str = "synthetic",
    vnc_target: str = "",
    vnc_password: str = "",
    no_resize: bool = False,
) -> tuple[web.AppRunner, str, VncProxyService]:
    svc = VncProxyService(
        api_token=api_token,
        staging_dir=tmp_path / "staging",
        rfb_backend=rfb_backend,
        vnc_target=vnc_target,
        vnc_password=vnc_password,
        no_resize=no_resize,
        plugin_sock=tmp_path / "broker.sock",
    )
    app = create_app(svc)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    return runner, f"http://127.0.0.1:{port}", svc


@pytest.mark.asyncio
async def test_token_authentication_rejects_unauthenticated_http_and_ws(
    tmp_path: Path,
) -> None:
    runner, base_url, _ = await _start_test_server(tmp_path, api_token="top-secret")
    try:
        async with ClientSession() as session:
            # 1. Missing token -> 401
            async with session.get(f"{base_url}/api/state") as resp:
                assert resp.status == 401

            # 2. Wrong Bearer token -> 401
            async with session.get(
                f"{base_url}/api/state",
                headers={"Authorization": "Bearer wrong-token"},
            ) as resp:
                assert resp.status == 401

            # 3. Unauthenticated WebSocket -> 401 handshake error
            with pytest.raises(WSServerHandshakeError) as exc_info:
                async with session.ws_connect(f"{base_url}/websockify"):
                    pass
            assert exc_info.value.status == 401

            # 4. Valid Bearer token -> 200
            async with session.get(
                f"{base_url}/api/state",
                headers={"Authorization": "Bearer top-secret"},
            ) as resp:
                assert resp.status == 200
                data = await resp.json()
                assert data["rfb_backend"] == "synthetic"
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_websocket_rfb_38_handshake_and_0xfe_multiplexing(tmp_path: Path) -> None:
    runner, base_url, _ = await _start_test_server(tmp_path, api_token="tok-123")
    ws_url = base_url.replace("http://", "ws://") + "/websockify?token=tok-123"
    try:
        async with ClientSession() as session:
            async with session.ws_connect(ws_url) as ws:
                # 1. Receive RFB 3.8 version banner
                ver = await ws.receive_bytes()
                assert ver == b"RFB 003.008\n"
                await ws.send_bytes(b"RFB 003.008\n")

                # 2. Security types -> select 1 (None)
                sec = await ws.receive_bytes()
                assert sec == b"\x01\x01"
                await ws.send_bytes(b"\x01")

                # 3. SecurityResult = 0 (OK)
                res = await ws.receive_bytes()
                assert res == b"\x00\x00\x00\x00"

                # 4. ClientInit (shared=1) -> ServerInit
                await ws.send_bytes(b"\x01")
                sinit = await ws.receive_bytes()
                width, height = struct.unpack_from("!HH", sinit, 0)
                assert (width, height) == (800, 600)

                # 5. Request initial FramebufferUpdate (non-incremental)
                await ws.send_bytes(struct.pack("!BBHHHH", 3, 0, 0, 0, 800, 600))
                fb_pkt = await ws.receive_bytes()
                assert fb_pkt[0] == 0  # FramebufferUpdate
                assert len(fb_pkt) == 4 + 12 + 800 * 600 * 4

                # 6. Interleave custom 0xFE file transfer over the same WebSocket!
                file_bytes = b"Synthetic VNC + 0xFE multiplexed payload!"
                await ws.send_bytes(
                    pack_extension_frame(
                        CHANNEL_FILE_TRANSFER,
                        OP_INIT,
                        301,
                        encode_file_init("test-drop.txt", len(file_bytes), "text/plain"),
                    )
                )
                await ws.send_bytes(
                    pack_extension_frame(
                        CHANNEL_FILE_TRANSFER, OP_DATA_CHUNK, 301, file_bytes
                    )
                )

                ack_raw = await ws.receive_bytes()
                assert is_extension_frame(ack_raw)
                ack_frame = unpack_extension_frame(ack_raw)
                assert ack_frame.channel_id == CHANNEL_FILE_TRANSFER
                assert ack_frame.opcode == OP_ACK
                assert decode_ack_payload(ack_frame.payload) == len(file_bytes)

                await ws.send_bytes(
                    pack_extension_frame(CHANNEL_FILE_TRANSFER, OP_EOF, 301, b"")
                )

                # EOF triggers text/uri-list broadcast on CHANNEL_CLIPBOARD
                clip_raw = await ws.receive_bytes()
                clip_frame = unpack_extension_frame(clip_raw)
                assert clip_frame.channel_id == CHANNEL_CLIPBOARD
                mime, uri_bytes = decode_clipboard_payload(clip_frame.payload)
                assert mime == "text/uri-list"
                assert "test-drop.txt" in uri_bytes.decode("utf-8")

                # 7. Interleave Channel 0x0020 companion plugin request
                await ws.send_bytes(
                    pack_extension_frame(
                        CHANNEL_ECHO_DEMO,
                        OP_INIT,
                        700,
                        json.dumps({"hello": "plugin"}).encode("utf-8"),
                    )
                )
                echo_raw = await ws.receive_bytes()
                echo_frame = unpack_extension_frame(echo_raw)
                assert echo_frame.channel_id == CHANNEL_ECHO_DEMO
                assert json.loads(echo_frame.payload.decode("utf-8"))["received"] == {
                    "hello": "plugin"
                }

            # Verify /api/state reflects staged file and clipboard
            async with session.get(
                f"{base_url}/api/state",
                headers={"Authorization": "Bearer tok-123"},
            ) as state_resp:
                state = await state_resp.json()
                assert len(state["staged_files"]) == 1
                assert state["staged_files"][0]["filename"] == "test-drop.txt"
                assert state["clipboard"]["mime_type"] == "text/uri-list"
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_upstream_tcp_rfb_proxy_forwards_non_0xfe_only(tmp_path: Path) -> None:
    upstream_received: list[bytes] = []
    upstream_got_data = asyncio.Event()

    async def handle_fake_vnc(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        writer.write(b"RFB 003.008\n")
        await writer.drain()
        data = await reader.read(1024)
        upstream_received.append(data)
        upstream_got_data.set()
        writer.close()

    tcp_server = await asyncio.start_server(handle_fake_vnc, "127.0.0.1", 0)
    tcp_port = tcp_server.sockets[0].getsockname()[1]

    runner, base_url, svc = await _start_test_server(
        tmp_path,
        api_token="tcp-tok",
        rfb_backend="tcp",
        vnc_target=f"127.0.0.1:{tcp_port}",
    )
    ws_url = base_url.replace("http://", "ws://") + "/websockify?token=tcp-tok"

    try:
        async with ClientSession() as session:
            async with session.ws_connect(ws_url) as ws:
                banner = await ws.receive_bytes()
                assert banner == b"RFB 003.008\n"

                # Send a 0xFE clipboard frame (must be intercepted, NOT sent to TCP upstream)
                await ws.send_bytes(
                    pack_extension_frame(
                        CHANNEL_CLIPBOARD,
                        OP_INIT,
                        1,
                        encode_clipboard_payload("text/plain", "Intercepted!"),
                    )
                )
                # Send standard RFB client version (must be forwarded to TCP upstream)
                await ws.send_bytes(b"RFB 003.008\n")

                await asyncio.wait_for(upstream_got_data.wait(), timeout=2.0)
                assert upstream_received == [b"RFB 003.008\n"]
                assert svc.clipboard.current is not None
                assert svc.clipboard.current.data == b"Intercepted!"
    finally:
        await runner.cleanup()
        tcp_server.close()
        await tcp_server.wait_closed()
