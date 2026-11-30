"""Custom RFB Extension Protocol (MessageType = 0xFE) binary framing and payload codecs."""

from __future__ import annotations

import struct
from dataclasses import dataclass

MSG_TYPE_EXT = 0xFE
# Byte 0: MessageType (UInt8 = 0xFE)
# Bytes 1-2: AppChannelID (UInt16, big-endian)
# Byte 3: Opcode (UInt8)
# Bytes 4-7: StreamID (UInt32, big-endian)
# Bytes 8-11: PayloadLength (UInt32, big-endian)
HEADER_STRUCT = struct.Struct("!BHBII")
HEADER_SIZE = HEADER_STRUCT.size  # 12 bytes

# Well-known AppChannelIDs
CHANNEL_CLIPBOARD = 0x0001
CHANNEL_FILE_TRANSFER = 0x0002
CHANNEL_DYNAMIC_MIN = 0x0010
CHANNEL_ECHO_DEMO = 0x0020

# Opcodes
OP_REGISTER = 0x00    # Used over Unix socket IPC by external worker processes
OP_INIT = 0x01        # Metadata / Init / JSON Event
OP_DATA_CHUNK = 0x02  # Binary data chunk
OP_EOF = 0x03         # Stream EOF / close
OP_ABORT = 0x04       # Bidirectional cancellation or error
OP_ACK = 0x05         # Server-to-client progress ACK


class ProtocolError(ValueError):
    """Raised when an extension packet or payload is malformed."""


@dataclass(frozen=True, slots=True)
class ExtensionFrame:
    channel_id: int
    opcode: int
    stream_id: int
    payload: bytes

    def encode(self) -> bytes:
        header = HEADER_STRUCT.pack(
            MSG_TYPE_EXT,
            self.channel_id & 0xFFFF,
            self.opcode & 0xFF,
            self.stream_id & 0xFFFFFFFF,
            len(self.payload),
        )
        return header + self.payload


def pack_extension_frame(
    channel_id: int,
    opcode: int,
    stream_id: int,
    payload: bytes = b"",
) -> bytes:
    """Pack a 12-byte 0xFE extension header (!BHBII) + payload."""
    return HEADER_STRUCT.pack(
        MSG_TYPE_EXT,
        channel_id & 0xFFFF,
        opcode & 0xFF,
        stream_id & 0xFFFFFFFF,
        len(payload),
    ) + payload


def is_extension_frame(data: bytes | bytearray | memoryview) -> bool:
    """Return True if data begins with MessageType = 0xFE."""
    return len(data) > 0 and data[0] == MSG_TYPE_EXT


def unpack_extension_frame(data: bytes | bytearray | memoryview) -> ExtensionFrame:
    """Decode a single discrete 0xFE extension frame."""
    raw = bytes(data)
    if len(raw) < HEADER_SIZE:
        raise ProtocolError(
            f"Extension frame too short: expected >= {HEADER_SIZE} bytes, got {len(raw)}"
        )
    msg_type, channel_id, opcode, stream_id, payload_len = HEADER_STRUCT.unpack_from(
        raw, 0
    )
    if msg_type != MSG_TYPE_EXT:
        raise ProtocolError(
            f"Invalid MessageType: expected 0x{MSG_TYPE_EXT:02X}, got 0x{msg_type:02X}"
        )
    expected_total = HEADER_SIZE + payload_len
    if len(raw) != expected_total:
        raise ProtocolError(
            f"Payload length mismatch: header declares {payload_len} bytes "
            f"(total {expected_total}), got {len(raw)} bytes"
        )
    return ExtensionFrame(
        channel_id=channel_id,
        opcode=opcode,
        stream_id=stream_id,
        payload=raw[HEADER_SIZE:expected_total],
    )


@dataclass(frozen=True, slots=True)
class FileInitMeta:
    filename: str
    total_size: int
    mime_type: str = "application/octet-stream"


def encode_file_init(
    filename: str,
    total_size: int,
    mime_type: str = "application/octet-stream",
) -> bytes:
    """Encode OP_INIT payload: [name_len:H][filename][total_size:Q][mime_len:H][mime]."""
    if total_size < 0:
        raise ProtocolError("total_size must be non-negative")
    name_bytes = filename.encode("utf-8")
    mime_bytes = (mime_type or "application/octet-stream").encode("utf-8")
    if len(name_bytes) == 0 or len(name_bytes) > 65535:
        raise ProtocolError("filename UTF-8 byte length must be between 1 and 65535")
    if len(mime_bytes) > 65535:
        raise ProtocolError("mime_type UTF-8 byte length must be <= 65535")
    return (
        struct.pack("!H", len(name_bytes))
        + name_bytes
        + struct.pack("!Q", total_size)
        + struct.pack("!H", len(mime_bytes))
        + mime_bytes
    )


def decode_file_init(payload: bytes) -> FileInitMeta:
    """Decode OP_INIT payload; supports both [name][size][mime] and [name][size]."""
    if len(payload) < 2:
        raise ProtocolError("OP_INIT payload too short for filename length")
    (name_len,) = struct.unpack_from("!H", payload, 0)
    if name_len == 0:
        raise ProtocolError("OP_INIT filename cannot be empty")
    offset = 2 + name_len
    if len(payload) < offset + 8:
        raise ProtocolError("OP_INIT payload truncated before total_size")
    try:
        filename = payload[2:offset].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProtocolError(f"OP_INIT filename is not valid UTF-8: {exc}") from exc
    (total_size,) = struct.unpack_from("!Q", payload, offset)
    offset += 8
    mime_type = "application/octet-stream"
    if len(payload) >= offset + 2:
        (mime_len,) = struct.unpack_from("!H", payload, offset)
        offset += 2
        if len(payload) < offset + mime_len:
            raise ProtocolError("OP_INIT payload truncated in mime_type")
        try:
            decoded_mime = payload[offset:offset + mime_len].decode("utf-8")
            if decoded_mime:
                mime_type = decoded_mime
        except UnicodeDecodeError as exc:
            raise ProtocolError(f"OP_INIT mime_type is not valid UTF-8: {exc}") from exc
    return FileInitMeta(filename=filename, total_size=total_size, mime_type=mime_type)


def encode_ack_payload(bytes_written: int) -> bytes:
    """Encode 64-bit unsigned BytesWritten for OP_ACK (0x05)."""
    if bytes_written < 0:
        raise ProtocolError("bytes_written must be non-negative")
    return struct.pack("!Q", bytes_written)


def decode_ack_payload(payload: bytes) -> int:
    """Decode 64-bit unsigned BytesWritten from OP_ACK (0x05)."""
    if len(payload) != 8:
        raise ProtocolError(f"OP_ACK payload must be 8 bytes, got {len(payload)}")
    (bytes_written,) = struct.unpack("!Q", payload)
    return bytes_written


def encode_abort_payload(reason: str = "") -> bytes:
    """Encode UTF-8 error/cancellation reason for OP_ABORT (0x04)."""
    return reason.encode("utf-8")


def decode_abort_payload(payload: bytes) -> str:
    """Decode UTF-8 error/cancellation reason from OP_ABORT (0x04)."""
    if not payload:
        return ""
    return payload.decode("utf-8", errors="replace")


def encode_clipboard_payload(mime_type: str, data: bytes | str) -> bytes:
    """Encode Channel 0x0001 payload as `<mime_type>\\0<raw_bytes>`."""
    if not mime_type or "\x00" in mime_type:
        raise ProtocolError("mime_type must be non-empty and cannot contain NUL byte")
    raw_data = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    return mime_type.encode("utf-8") + b"\x00" + raw_data


def decode_clipboard_payload(payload: bytes) -> tuple[str, bytes]:
    """Decode Channel 0x0001 payload `<mime_type>\\0<raw_bytes>` into (mime_type, bytes)."""
    sep = payload.find(b"\x00")
    if sep <= 0:
        raise ProtocolError("Clipboard payload missing NUL-terminated MIME header")
    try:
        mime_type = payload[:sep].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProtocolError(f"Clipboard MIME type is not valid UTF-8: {exc}") from exc
    return mime_type, payload[sep + 1:]
