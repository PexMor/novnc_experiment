"""Unit tests for VNCFileReassembler chunked upload, ACKs, path sanitization, and ABORT."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from vncpxy.clipboard import ClipboardBridge
from vncpxy.protocol import (
    CHANNEL_FILE_TRANSFER,
    OP_ABORT,
    OP_ACK,
    OP_DATA_CHUNK,
    OP_EOF,
    OP_INIT,
    decode_abort_payload,
    decode_ack_payload,
    encode_abort_payload,
    encode_file_init,
    pack_extension_frame,
    unpack_extension_frame,
)
from vncpxy.reassembler import VNCFileReassembler


@pytest.mark.asyncio
async def test_multi_chunk_reassembly_acks_and_wayland_uri(tmp_path: Path) -> None:
    sent_frames: list[bytes] = []

    async def send_cb(data: bytes) -> None:
        sent_frames.append(data)

    helper_calls: list[tuple[list[str], bytes]] = []

    async def fake_helper(cmd: list[str], data: bytes) -> tuple[bool, str]:
        helper_calls.append((cmd, data))
        return True, "ok"

    bridge = ClipboardBridge(send_frame=send_cb, helper_runner=fake_helper)
    reassembler = VNCFileReassembler(
        staging_dir=tmp_path,
        send_frame=send_cb,
        clipboard_bridge=bridge,
    )

    chunk1 = b"Hello chunked "
    chunk2 = b"VNC file transfer world!"
    full_data = chunk1 + chunk2
    stream_id = 77

    await reassembler.handle_frame(
        unpack_extension_frame(
            pack_extension_frame(
                CHANNEL_FILE_TRANSFER,
                OP_INIT,
                stream_id,
                encode_file_init("document.pdf", len(full_data), "application/pdf"),
            )
        )
    )
    await reassembler.handle_frame(
        unpack_extension_frame(
            pack_extension_frame(CHANNEL_FILE_TRANSFER, OP_DATA_CHUNK, stream_id, chunk1)
        )
    )
    await reassembler.handle_frame(
        unpack_extension_frame(
            pack_extension_frame(CHANNEL_FILE_TRANSFER, OP_DATA_CHUNK, stream_id, chunk2)
        )
    )
    await reassembler.handle_frame(
        unpack_extension_frame(
            pack_extension_frame(CHANNEL_FILE_TRANSFER, OP_EOF, stream_id, b"")
        )
    )

    staged = tmp_path / "document.pdf"
    assert staged.exists()
    assert staged.read_bytes() == full_data

    # Two ACK frames + one clipboard broadcast frame
    ack_frames = [
        unpack_extension_frame(raw)
        for raw in sent_frames
        if unpack_extension_frame(raw).channel_id == CHANNEL_FILE_TRANSFER
    ]
    assert len(ack_frames) == 2
    assert ack_frames[0].opcode == OP_ACK
    assert decode_ack_payload(ack_frames[0].payload) == len(chunk1)
    assert decode_ack_payload(ack_frames[1].payload) == len(full_data)

    assert len(reassembler.completed_files) == 1
    rec = reassembler.completed_files[0]
    assert rec.filename == "document.pdf"
    assert rec.size == len(full_data)
    assert rec.sha256 == hashlib.sha256(full_data).hexdigest()
    assert rec.uri == f"file://{staged.resolve()}"

    assert bridge.current is not None
    assert bridge.current.mime_type == "text/uri-list"
    assert f"file://{staged.resolve()}" in bridge.current.data.decode("utf-8")
    assert len(helper_calls) == 1
    assert helper_calls[0][0] == ["wl-copy", "--type", "text/uri-list"]


@pytest.mark.asyncio
async def test_path_traversal_sanitized(tmp_path: Path) -> None:
    reassembler = VNCFileReassembler(staging_dir=tmp_path)
    stream_id = 88

    await reassembler.handle_packet(
        CHANNEL_FILE_TRANSFER,
        OP_INIT,
        stream_id,
        encode_file_init("../../etc/passwd", 4, "text/plain"),
    )
    await reassembler.handle_packet(CHANNEL_FILE_TRANSFER, OP_DATA_CHUNK, stream_id, b"safe")
    await reassembler.handle_packet(CHANNEL_FILE_TRANSFER, OP_EOF, stream_id, b"")

    expected = tmp_path / "passwd"
    assert expected.exists()
    assert expected.read_bytes() == b"safe"
    assert expected.resolve().parent == tmp_path.resolve()


@pytest.mark.asyncio
async def test_client_abort_removes_partial_file(tmp_path: Path) -> None:
    reassembler = VNCFileReassembler(staging_dir=tmp_path)
    stream_id = 99

    await reassembler.handle_packet(
        CHANNEL_FILE_TRANSFER,
        OP_INIT,
        stream_id,
        encode_file_init("partial-video.mp4", 1000, "video/mp4"),
    )
    await reassembler.handle_packet(
        CHANNEL_FILE_TRANSFER, OP_DATA_CHUNK, stream_id, b"first-part"
    )
    assert (tmp_path / "partial-video.mp4").exists()

    await reassembler.handle_packet(
        CHANNEL_FILE_TRANSFER,
        OP_ABORT,
        stream_id,
        encode_abort_payload("Cancelled by user"),
    )
    assert not (tmp_path / "partial-video.mp4").exists()
    assert stream_id not in reassembler.active_streams
    assert reassembler.aborted_streams[0]["reason"] == "Cancelled by user"


@pytest.mark.asyncio
async def test_server_limit_exceeded_sends_abort_and_unlinks(tmp_path: Path) -> None:
    sent_frames: list[bytes] = []

    async def send_cb(data: bytes) -> None:
        sent_frames.append(data)

    reassembler = VNCFileReassembler(
        staging_dir=tmp_path,
        send_frame=send_cb,
        max_upload_bytes=10,
    )
    stream_id = 105

    await reassembler.handle_packet(
        CHANNEL_FILE_TRANSFER,
        OP_INIT,
        stream_id,
        encode_file_init("oversized.bin", 8, "application/octet-stream"),
    )
    await reassembler.handle_packet(
        CHANNEL_FILE_TRANSFER,
        OP_DATA_CHUNK,
        stream_id,
        b"0123456789ABCDEF",  # 16 bytes > max_upload_bytes (10)
    )

    assert not (tmp_path / "oversized.bin").exists()
    assert stream_id not in reassembler.active_streams
    assert len(sent_frames) == 1
    abort_frame = unpack_extension_frame(sent_frames[0])
    assert abort_frame.opcode == OP_ABORT
    assert abort_frame.stream_id == stream_id
    assert "exceeded max_upload_bytes" in decode_abort_payload(abort_frame.payload)
