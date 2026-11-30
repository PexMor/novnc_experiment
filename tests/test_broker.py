"""Unit tests for PluginBroker in-process and Unix domain socket worker routing."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from vncpxy.broker import PluginBroker
from vncpxy.protocol import (
    CHANNEL_ECHO_DEMO,
    HEADER_SIZE,
    HEADER_STRUCT,
    OP_DATA_CHUNK,
    OP_INIT,
    OP_REGISTER,
    pack_extension_frame,
    unpack_extension_frame,
)


@pytest.mark.asyncio
async def test_builtin_echo_plugin_json_and_binary() -> None:
    sent_frames: list[bytes] = []

    async def send_cb(raw: bytes) -> None:
        sent_frames.append(raw)

    broker = PluginBroker(send_frame=send_cb)

    # JSON event on 0x0020
    req_json = json.dumps({"action": "ping", "value": 123}).encode("utf-8")
    handled = await broker.handle_frame(
        unpack_extension_frame(
            pack_extension_frame(CHANNEL_ECHO_DEMO, OP_INIT, 501, req_json)
        )
    )
    assert handled is True
    assert len(sent_frames) == 1
    reply_frame = unpack_extension_frame(sent_frames[0])
    assert reply_frame.channel_id == CHANNEL_ECHO_DEMO
    assert reply_frame.opcode == OP_INIT
    assert reply_frame.stream_id == 501
    reply_data = json.loads(reply_frame.payload.decode("utf-8"))
    assert reply_data["type"] == "echo_reply"
    assert reply_data["received"] == {"action": "ping", "value": 123}

    # Binary data chunk on 0x0020
    handled_bin = await broker.handle_frame(
        unpack_extension_frame(
            pack_extension_frame(CHANNEL_ECHO_DEMO, OP_DATA_CHUNK, 502, b"\x01\x02\x03")
        )
    )
    assert handled_bin is True
    reply_bin = unpack_extension_frame(sent_frames[1])
    assert reply_bin.opcode == OP_DATA_CHUNK
    assert reply_bin.payload == b"ECHO:\x01\x02\x03"


@pytest.mark.asyncio
async def test_unix_domain_socket_external_companion_plugin(tmp_path: Path) -> None:
    client_received: list[bytes] = []
    got_reply = asyncio.Event()

    async def send_cb(raw: bytes) -> None:
        client_received.append(raw)
        got_reply.set()

    sock_path = tmp_path / "broker.sock"
    broker = PluginBroker(send_frame=send_cb, sock_path=sock_path)
    await broker.start_unix_server()

    try:
        reader, writer = await asyncio.open_unix_connection(str(sock_path))
        custom_channel = 0x0030

        # 1. External worker registers for Channel 0x0030
        writer.write(
            pack_extension_frame(
                custom_channel, OP_REGISTER, 1, b"rust-audio-companion"
            )
        )
        await writer.drain()

        reg_hdr = await reader.readexactly(HEADER_SIZE)
        _, cid, op, sid, plen = HEADER_STRUCT.unpack(reg_hdr)
        reg_payload = await reader.readexactly(plen)
        assert cid == custom_channel
        assert op == OP_REGISTER
        assert reg_payload == b"registered"

        # Verify plugin appears in broker list
        plugins = broker.list_plugins()
        assert any(
            p["channel_id"] == custom_channel and p["transport"] == "unix-socket"
            for p in plugins
        )

        # 2. Browser client sends a frame on Channel 0x0030 -> broker forwards to Unix socket
        await broker.handle_frame(
            unpack_extension_frame(
                pack_extension_frame(custom_channel, OP_INIT, 900, b'{"cmd":"start"}')
            )
        )

        inc_hdr = await reader.readexactly(HEADER_SIZE)
        _, inc_cid, inc_op, inc_sid, inc_plen = HEADER_STRUCT.unpack(inc_hdr)
        inc_payload = await reader.readexactly(inc_plen)
        assert inc_cid == custom_channel
        assert inc_op == OP_INIT
        assert inc_sid == 900
        assert inc_payload == b'{"cmd":"start"}'

        # 3. External worker sends a frame back to browser client over Unix socket
        writer.write(
            pack_extension_frame(
                custom_channel, OP_DATA_CHUNK, 900, b"opus-audio-frame-bytes"
            )
        )
        await writer.drain()

        await asyncio.wait_for(got_reply.wait(), timeout=2.0)
        assert len(client_received) == 1
        out_frame = unpack_extension_frame(client_received[0])
        assert out_frame.channel_id == custom_channel
        assert out_frame.opcode == OP_DATA_CHUNK
        assert out_frame.stream_id == 900
        assert out_frame.payload == b"opus-audio-frame-bytes"

        writer.close()
        await writer.wait_closed()
    finally:
        await broker.stop_unix_server()
