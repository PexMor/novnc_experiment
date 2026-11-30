"""Channel 0x0002 chunked file transfer stream reassembler with ACK and ABORT handling."""

from __future__ import annotations

import hashlib
import os
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable, BinaryIO

import structlog

from vncpxy.clipboard import ClipboardBridge
from vncpxy.protocol import (
    CHANNEL_FILE_TRANSFER,
    OP_ABORT,
    OP_ACK,
    OP_DATA_CHUNK,
    OP_EOF,
    OP_INIT,
    ExtensionFrame,
    ProtocolError,
    decode_abort_payload,
    decode_file_init,
    encode_abort_payload,
    encode_ack_payload,
    pack_extension_frame,
)

log = structlog.get_logger(__name__)

SendBytesCallback = Callable[[bytes], Awaitable[None]]


@dataclass(slots=True)
class ActiveFileStream:
    stream_id: int
    filename: str
    path: Path
    file_obj: BinaryIO
    bytes_written: int
    total_size: int
    mime_type: str
    hasher: hashlib._Hash
    started_at: str


@dataclass(slots=True)
class StagedFileRecord:
    stream_id: int
    filename: str
    path: str
    uri: str
    size: int
    total_size: int
    mime_type: str
    sha256: str
    completed_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "stream_id": self.stream_id,
            "filename": self.filename,
            "path": self.path,
            "uri": self.uri,
            "size": self.size,
            "total_size": self.total_size,
            "mime_type": self.mime_type,
            "sha256": self.sha256,
            "completed_at": self.completed_at,
        }


def sanitize_filename(raw_name: str, stream_id: int) -> str:
    """Strip any directory traversal components and ensure a safe base filename."""
    normalized = raw_name.replace("\\", "/").strip()
    base = os.path.basename(normalized).strip()
    # Reject empty, '.', '..', or hidden NUL characters
    base = base.replace("\x00", "")
    if not base or base in (".", ".."):
        return f"upload-{stream_id}.bin"
    return base


class VNCFileReassembler:
    """Reassembles chunked file transfers on Channel 0x0002 with ACK/ABORT and staging."""

    def __init__(
        self,
        staging_dir: str | Path,
        send_frame: SendBytesCallback | None = None,
        clipboard_bridge: ClipboardBridge | None = None,
        max_upload_bytes: int = 512 * 1024 * 1024,
    ) -> None:
        self.staging_dir = Path(staging_dir).resolve()
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        self._send_frame = send_frame
        self.clipboard_bridge = clipboard_bridge
        self.max_upload_bytes = max_upload_bytes
        self.active_streams: dict[int, ActiveFileStream] = {}
        self.completed_files: deque[StagedFileRecord] = deque(maxlen=50)
        self.aborted_streams: deque[dict[str, object]] = deque(maxlen=50)

    def set_sender(self, send_frame: SendBytesCallback | None) -> None:
        self._send_frame = send_frame

    async def handle_frame(self, frame: ExtensionFrame) -> None:
        if frame.channel_id != CHANNEL_FILE_TRANSFER:
            return
        await self.handle_packet(
            channel_id=frame.channel_id,
            opcode=frame.opcode,
            stream_id=frame.stream_id,
            payload=frame.payload,
        )

    async def handle_packet(
        self,
        channel_id: int,
        opcode: int,
        stream_id: int,
        payload: bytes,
    ) -> None:
        if channel_id != CHANNEL_FILE_TRANSFER:
            return

        if opcode == OP_INIT:
            await self._handle_init(stream_id, payload)
        elif opcode == OP_DATA_CHUNK:
            await self._handle_chunk(stream_id, payload)
        elif opcode == OP_EOF:
            await self._handle_eof(stream_id)
        elif opcode == OP_ABORT:
            reason = decode_abort_payload(payload) or "Aborted by client"
            log.info("client aborted file stream %d: %s", stream_id, reason)
            self._cleanup_stream(stream_id, remove_file=True, reason=reason, source="client")

    async def _handle_init(self, stream_id: int, payload: bytes) -> None:
        try:
            meta = decode_file_init(payload)
        except ProtocolError as exc:
            await self._send_abort_to_client(stream_id, f"Invalid OP_INIT: {exc}")
            return

        if meta.total_size > self.max_upload_bytes:
            msg = (
                f"File size {meta.total_size} exceeds maximum allowed "
                f"{self.max_upload_bytes} bytes"
            )
            log.warning("rejecting stream %d: %s", stream_id, msg)
            await self._send_abort_to_client(stream_id, msg)
            self.aborted_streams.appendleft(
                {"stream_id": stream_id, "reason": msg, "source": "server"}
            )
            return

        # Clean up any preexisting stream with the same ID
        if stream_id in self.active_streams:
            self._cleanup_stream(stream_id, remove_file=True, reason="Replaced by new OP_INIT")

        safe_name = sanitize_filename(meta.filename, stream_id)
        target_path = (self.staging_dir / safe_name).resolve()
        if self.staging_dir not in target_path.parents and target_path != self.staging_dir:
            await self._send_abort_to_client(stream_id, "Unsafe target path rejected")
            return

        try:
            self.staging_dir.mkdir(parents=True, exist_ok=True)
            file_obj = open(target_path, "wb")
        except OSError as exc:
            error_msg = f"Failed to open staging file: {exc}"
            log.error("stream %d open failed: %s", stream_id, error_msg)
            await self._send_abort_to_client(stream_id, error_msg)
            return

        self.active_streams[stream_id] = ActiveFileStream(
            stream_id=stream_id,
            filename=safe_name,
            path=target_path,
            file_obj=file_obj,
            bytes_written=0,
            total_size=meta.total_size,
            mime_type=meta.mime_type,
            hasher=hashlib.sha256(),
            started_at=datetime.now(timezone.utc).isoformat(),
        )
        log.info(
            "started file stream %d: %s (%d bytes)",
            stream_id,
            safe_name,
            meta.total_size,
        )

    async def _handle_chunk(self, stream_id: int, payload: bytes) -> None:
        stream = self.active_streams.get(stream_id)
        if stream is None:
            return

        if stream.bytes_written + len(payload) > self.max_upload_bytes:
            error_msg = (
                f"Upload exceeded max_upload_bytes ({self.max_upload_bytes} bytes)"
            )
            log.warning("aborting stream %d: %s", stream_id, error_msg)
            self._cleanup_stream(stream_id, remove_file=True, reason=error_msg, source="server")
            await self._send_abort_to_client(stream_id, error_msg)
            return

        try:
            stream.file_obj.write(payload)
            stream.file_obj.flush()
            stream.hasher.update(payload)
            stream.bytes_written += len(payload)
            await self._send_ack(stream_id, stream.bytes_written)
        except OSError as exc:
            error_msg = f"Disk write failed: {exc}"
            log.error("stream %d write failed: %s", stream_id, error_msg)
            self._cleanup_stream(stream_id, remove_file=True, reason=error_msg, source="server")
            await self._send_abort_to_client(stream_id, error_msg)

    async def _handle_eof(self, stream_id: int) -> None:
        stream = self.active_streams.pop(stream_id, None)
        if stream is None:
            return

        try:
            stream.file_obj.flush()
            stream.file_obj.close()
        except OSError as exc:
            error_msg = f"Disk close failed: {exc}"
            if stream.path.exists():
                stream.path.unlink(missing_ok=True)
            await self._send_abort_to_client(stream_id, error_msg)
            return

        abs_path = str(stream.path.resolve())
        file_uri = f"file://{abs_path}"
        record = StagedFileRecord(
            stream_id=stream_id,
            filename=stream.filename,
            path=abs_path,
            uri=file_uri,
            size=stream.bytes_written,
            total_size=stream.total_size,
            mime_type=stream.mime_type,
            sha256=stream.hasher.hexdigest(),
            completed_at=datetime.now(timezone.utc).isoformat(),
        )
        self.completed_files.appendleft(record)
        log.info(
            "completed file stream %d: %s (%d bytes, sha256=%s)",
            stream_id,
            abs_path,
            stream.bytes_written,
            record.sha256[:12],
        )

        if self.clipboard_bridge is not None:
            await self.clipboard_bridge.inject_file_uri(abs_path)

    def _cleanup_stream(
        self,
        stream_id: int,
        *,
        remove_file: bool = False,
        reason: str = "",
        source: str = "client",
    ) -> None:
        stream = self.active_streams.pop(stream_id, None)
        if stream is None:
            return
        try:
            stream.file_obj.close()
        except Exception:
            pass
        if remove_file and stream.path.exists():
            try:
                stream.path.unlink()
                log.info("cleaned up partial file for stream %d: %s", stream_id, stream.path)
            except OSError as exc:
                log.error("failed to delete partial file %s: %s", stream.path, exc)
        if reason:
            self.aborted_streams.appendleft(
                {
                    "stream_id": stream_id,
                    "filename": stream.filename,
                    "reason": reason,
                    "source": source,
                }
            )

    async def _send_ack(self, stream_id: int, bytes_written: int) -> None:
        if self._send_frame is None:
            return
        frame = pack_extension_frame(
            CHANNEL_FILE_TRANSFER,
            OP_ACK,
            stream_id,
            encode_ack_payload(bytes_written),
        )
        await self._send_frame(frame)

    async def _send_abort_to_client(self, stream_id: int, reason: str = "") -> None:
        if self._send_frame is None:
            return
        frame = pack_extension_frame(
            CHANNEL_FILE_TRANSFER,
            OP_ABORT,
            stream_id,
            encode_abort_payload(reason),
        )
        await self._send_frame(frame)
