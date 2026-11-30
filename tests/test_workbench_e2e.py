"""End-to-end workbench tests covering subpath static assets, DND, ACKs, ABORT, clipboard, and plugins."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest
from aiohttp import ClientSession, CookieJar, web

from vncpxy.protocol import (
    CHANNEL_CLIPBOARD,
    CHANNEL_ECHO_DEMO,
    CHANNEL_FILE_TRANSFER,
    OP_ABORT,
    OP_ACK,
    OP_DATA_CHUNK,
    OP_EOF,
    OP_INIT,
    decode_abort_payload,
    decode_ack_payload,
    decode_clipboard_payload,
    encode_abort_payload,
    encode_clipboard_payload,
    encode_file_init,
    pack_extension_frame,
    unpack_extension_frame,
)
from vncpxy.server import VncProxyService, create_app


async def _start_workbench(
    tmp_path: Path,
    *,
    api_token: str = "wb-token",
    max_upload_bytes: int = 1024 * 1024,
) -> tuple[web.AppRunner, str, VncProxyService]:
    svc = VncProxyService(
        api_token=api_token,
        staging_dir=tmp_path / "staging",
        rfb_backend="synthetic",
        plugin_sock=tmp_path / "broker.sock",
        max_upload_bytes=max_upload_bytes,
    )
    app = create_app(svc)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    return runner, f"http://127.0.0.1:{port}", svc


@pytest.mark.asyncio
async def test_workbench_static_assets_and_cookie_auth(tmp_path: Path) -> None:
    runner, base_url, _ = await _start_workbench(tmp_path, api_token="wb-secret")
    try:
        async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as session:
            # 1. Initial load with ?token= sets HttpOnly session cookie
            async with session.get(f"{base_url}/?token=wb-secret") as resp:
                assert resp.status == 200
                html = await resp.text()
                assert 'id="noVNC_canvas"' in html
                assert 'id="drop-overlay"' in html
                assert './static/rfb_client.js' in html
                assert './static/app.js' in html
                assert "vncpxy_token" in resp.cookies

            # 2. Subsequent asset & API loads succeed via session cookie without ?token=
            for path in ("/static/styles.css", "/static/rfb_client.js", "/static/app.js", "/api/state"):
                async with session.get(f"{base_url}{path}") as asset_resp:
                    assert asset_resp.status == 200, f"Failed to load {path}"

            # 3. Verify app.js contains required DND, ACK, ABORT, clipboard, and VNCPluginManager hooks
            async with session.get(f"{base_url}/static/app.js") as js_resp:
                js_code = await js_resp.text()
                assert "dragenter" in js_code
                assert "dragover" in js_code
                assert "drop" in js_code
                assert "cancelFileTransfer" in js_code
                assert "sendCustomRfbClipboardData" in js_code
                assert "VNCPluginManager" in js_code
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_workbench_e2e_file_drop_abort_clipboard_and_plugin_api(tmp_path: Path) -> None:
    runner, base_url, _ = await _start_workbench(
        tmp_path, api_token="e2e-tok", max_upload_bytes=4096
    )
    ws_url = base_url.replace("http://", "ws://") + "/websockify?token=e2e-tok"
    headers = {"Authorization": "Bearer e2e-tok"}

    try:
        async with ClientSession() as session:
            async with session.ws_connect(ws_url) as ws:
                # Consume initial RFB version banner
                banner = await ws.receive_bytes()
                assert banner == b"RFB 003.008\n"

                # A. Multi-chunk file upload + ACK + staged file download
                part1 = b"First chunk of dropped file. "
                part2 = b"Second chunk of dropped file."
                full = part1 + part2
                await ws.send_bytes(
                    pack_extension_frame(
                        CHANNEL_FILE_TRANSFER,
                        OP_INIT,
                        401,
                        encode_file_init("dropped-note.txt", len(full), "text/plain"),
                    )
                )
                await ws.send_bytes(
                    pack_extension_frame(CHANNEL_FILE_TRANSFER, OP_DATA_CHUNK, 401, part1)
                )
                ack1 = unpack_extension_frame(await ws.receive_bytes())
                assert ack1.opcode == OP_ACK
                assert decode_ack_payload(ack1.payload) == len(part1)

                await ws.send_bytes(
                    pack_extension_frame(CHANNEL_FILE_TRANSFER, OP_DATA_CHUNK, 401, part2)
                )
                ack2 = unpack_extension_frame(await ws.receive_bytes())
                assert ack2.opcode == OP_ACK
                assert decode_ack_payload(ack2.payload) == len(full)

                await ws.send_bytes(
                    pack_extension_frame(CHANNEL_FILE_TRANSFER, OP_EOF, 401, b"")
                )
                uri_clip = unpack_extension_frame(await ws.receive_bytes())
                assert uri_clip.channel_id == CHANNEL_CLIPBOARD
                mime, uri_payload = decode_clipboard_payload(uri_clip.payload)
                assert mime == "text/uri-list"
                assert "dropped-note.txt" in uri_payload.decode("utf-8")

                # Download staged file via /api/staging/{filename}
                async with session.get(
                    f"{base_url}/api/staging/dropped-note.txt", headers=headers
                ) as dl_resp:
                    assert dl_resp.status == 200
                    assert await dl_resp.read() == full

                # B. Client-initiated OP_ABORT cleans up partial file
                await ws.send_bytes(
                    pack_extension_frame(
                        CHANNEL_FILE_TRANSFER,
                        OP_INIT,
                        402,
                        encode_file_init("cancelled.bin", 2000, "application/octet-stream"),
                    )
                )
                await ws.send_bytes(
                    pack_extension_frame(
                        CHANNEL_FILE_TRANSFER, OP_DATA_CHUNK, 402, b"partial-bytes"
                    )
                )
                _ = await ws.receive_bytes()  # ACK for chunk
                await ws.send_bytes(
                    pack_extension_frame(
                        CHANNEL_FILE_TRANSFER,
                        OP_ABORT,
                        402,
                        encode_abort_payload("User clicked cancel"),
                    )
                )
                async with session.get(
                    f"{base_url}/api/staging/cancelled.bin", headers=headers
                ) as missing_resp:
                    assert missing_resp.status == 404

                # C. Server-initiated OP_ABORT when upload exceeds max_upload_bytes (4096)
                await ws.send_bytes(
                    pack_extension_frame(
                        CHANNEL_FILE_TRANSFER,
                        OP_INIT,
                        403,
                        encode_file_init("huge.iso", 999999, "application/octet-stream"),
                    )
                )
                srv_abort = unpack_extension_frame(await ws.receive_bytes())
                assert srv_abort.channel_id == CHANNEL_FILE_TRANSFER
                assert srv_abort.opcode == OP_ABORT
                assert srv_abort.stream_id == 403
                assert "exceeds maximum" in decode_abort_payload(srv_abort.payload)

                # D. Multi-MIME clipboard (image/png client->server and server->client API push)
                png_sample = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR-fake-png"
                await ws.send_bytes(
                    pack_extension_frame(
                        CHANNEL_CLIPBOARD,
                        OP_INIT,
                        501,
                        encode_clipboard_payload("image/png", png_sample),
                    )
                )

                async with session.post(
                    f"{base_url}/api/clipboard",
                    headers=headers,
                    json={"mime_type": "text/html", "text": "<b>Server HTML Push</b>"},
                ) as push_resp:
                    assert push_resp.status == 200

                pushed_clip = unpack_extension_frame(await ws.receive_bytes())
                assert pushed_clip.channel_id == CHANNEL_CLIPBOARD
                pushed_mime, pushed_data = decode_clipboard_payload(pushed_clip.payload)
                assert pushed_mime == "text/html"
                assert pushed_data == b"<b>Server HTML Push</b>"

                # E. Server plugin-send endpoint pushes frame to client plugin on 0x0020
                async with session.post(
                    f"{base_url}/api/plugin-send",
                    headers=headers,
                    json={
                        "channel_id": CHANNEL_ECHO_DEMO,
                        "opcode": OP_INIT,
                        "stream_id": 888,
                        "json": {"telemetry": "cpu_ok"},
                    },
                ) as plug_resp:
                    assert plug_resp.status == 200

                plug_frame = unpack_extension_frame(await ws.receive_bytes())
                assert plug_frame.channel_id == CHANNEL_ECHO_DEMO
                assert plug_frame.stream_id == 888
                assert json.loads(plug_frame.payload.decode("utf-8")) == {
                    "telemetry": "cpu_ok"
                }
                # F. Remote Wayland clipboard watcher sends CHANNEL_CLIPBOARD frame over broker.sock
                _, unix_writer = await asyncio.open_unix_connection(
                    str(tmp_path / "broker.sock")
                )
                unix_writer.write(
                    pack_extension_frame(
                        CHANNEL_CLIPBOARD,
                        OP_INIT,
                        999,
                        encode_clipboard_payload("text/plain", "Copied in remote Firefox!"),
                    )
                )
                await unix_writer.drain()
                unix_writer.close()

                remote_clip = unpack_extension_frame(await ws.receive_bytes())
                assert remote_clip.channel_id == CHANNEL_CLIPBOARD
                rem_mime, rem_bytes = decode_clipboard_payload(remote_clip.payload)
                assert rem_mime == "text/plain"
                assert rem_bytes == b"Copied in remote Firefox!"

                # Verify /api/state has all expected records
                async with session.get(f"{base_url}/api/state", headers=headers) as st_resp:
                    state = await st_resp.json()
                    assert state["staged_files"][0]["sha256"] == hashlib.sha256(full).hexdigest()
                    assert len(state["aborted_streams"]) >= 2
                    assert state["clipboard"]["source"] == "remote-guest"
                    assert state["clipboard"]["preview"] == "Copied in remote Firefox!"
                    assert any(p["channel_id"] == CHANNEL_ECHO_DEMO for p in state["plugins"])
    finally:
        await runner.cleanup()
