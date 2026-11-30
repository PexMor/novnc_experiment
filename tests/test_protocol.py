"""Unit tests for vncpxy custom RFB 0xFE protocol framing and codecs."""

from __future__ import annotations

import struct
import pytest

from vncpxy.protocol import (
    CHANNEL_CLIPBOARD,
    CHANNEL_ECHO_DEMO,
    CHANNEL_FILE_TRANSFER,
    HEADER_SIZE,
    MSG_TYPE_EXT,
    OP_DATA_CHUNK,
    OP_INIT,
    ProtocolError,
    decode_abort_payload,
    decode_ack_payload,
    decode_clipboard_payload,
    decode_file_init,
    encode_abort_payload,
    encode_ack_payload,
    encode_clipboard_payload,
    encode_file_init,
    is_extension_frame,
    pack_extension_frame,
    unpack_extension_frame,
)


def test_pack_and_unpack_extension_frame_roundtrip() -> None:
    payload = b"hello-extension-world"
    raw = pack_extension_frame(
        channel_id=CHANNEL_ECHO_DEMO,
        opcode=OP_INIT,
        stream_id=4242,
        payload=payload,
    )
    assert len(raw) == HEADER_SIZE + len(payload)
    assert is_extension_frame(raw)
    assert raw[0] == MSG_TYPE_EXT
    # Bytes 1-2: AppChannelID (UInt16), Byte 3: Opcode (UInt8), Bytes 4-7: StreamID, Bytes 8-11: Length
    assert struct.unpack("!H", raw[1:3])[0] == CHANNEL_ECHO_DEMO
    assert raw[3] == OP_INIT
    assert struct.unpack("!I", raw[4:8])[0] == 4242
    assert struct.unpack("!I", raw[8:12])[0] == len(payload)

    frame = unpack_extension_frame(raw)
    assert frame.channel_id == CHANNEL_ECHO_DEMO
    assert frame.opcode == OP_INIT
    assert frame.stream_id == 4242
    assert frame.payload == payload
    assert frame.encode() == raw


def test_malformed_extension_frames_rejected() -> None:
    assert not is_extension_frame(b"")
    assert not is_extension_frame(b"\x00\x01\x02")

    # Too short
    with pytest.raises(ProtocolError, match="too short"):
        unpack_extension_frame(b"\xfe\x01\x02")

    # Wrong message type
    bad_type = bytearray(pack_extension_frame(CHANNEL_CLIPBOARD, OP_INIT, 1, b"abc"))
    bad_type[0] = 0x04
    with pytest.raises(ProtocolError, match="Invalid MessageType"):
        unpack_extension_frame(bytes(bad_type))

    # Declared payload length mismatch
    valid = pack_extension_frame(CHANNEL_FILE_TRANSFER, OP_DATA_CHUNK, 9, b"12345")
    with pytest.raises(ProtocolError, match="Payload length mismatch"):
        unpack_extension_frame(valid[:-1])


def test_file_init_ack_and_abort_codecs() -> None:
    init_bytes = encode_file_init("report-final.pdf", 1048576, "application/pdf")
    meta = decode_file_init(init_bytes)
    assert meta.filename == "report-final.pdf"
    assert meta.total_size == 1048576
    assert meta.mime_type == "application/pdf"

    ack_bytes = encode_ack_payload(65536)
    assert decode_ack_payload(ack_bytes) == 65536

    with pytest.raises(ProtocolError):
        decode_ack_payload(b"\x00\x01")

    abort_bytes = encode_abort_payload("No space left on device")
    assert decode_abort_payload(abort_bytes) == "No space left on device"
    assert decode_abort_payload(b"") == ""


def test_clipboard_payload_codec_text_and_binary() -> None:
    txt_payload = encode_clipboard_payload("text/plain", "Hello Wayland Clipboard!")
    mime, data = decode_clipboard_payload(txt_payload)
    assert mime == "text/plain"
    assert data.decode("utf-8") == "Hello Wayland Clipboard!"

    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    img_payload = encode_clipboard_payload("image/png", png_bytes)
    img_mime, img_data = decode_clipboard_payload(img_payload)
    assert img_mime == "image/png"
    assert img_data == png_bytes

    with pytest.raises(ProtocolError, match="missing NUL-terminated"):
        decode_clipboard_payload(b"text/plain-without-nul")
