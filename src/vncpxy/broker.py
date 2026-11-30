"""Dynamic AppChannelID (0x0010-0xFFFF) plugin broker with in-process and Unix socket IPC."""

from __future__ import annotations

import asyncio
import json
import os
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable

import structlog

from vncpxy.protocol import (
    CHANNEL_DYNAMIC_MIN,
    CHANNEL_ECHO_DEMO,
    HEADER_SIZE,
    HEADER_STRUCT,
    MSG_TYPE_EXT,
    OP_DATA_CHUNK,
    OP_INIT,
    OP_REGISTER,
    ExtensionFrame,
    pack_extension_frame,
)

log = structlog.get_logger(__name__)

SendBytesCallback = Callable[[bytes], Awaitable[None]]
InProcessHandler = Callable[[ExtensionFrame, SendBytesCallback], Awaitable[None]]


@dataclass(slots=True)
class PluginEventRecord:
    channel_id: int
    direction: str  # "client->plugin" | "plugin->client"
    opcode: int
    stream_id: int
    size: int
    preview: str
    timestamp: str

    def to_dict(self) -> dict[str, object]:
        return {
            "channel_id": self.channel_id,
            "direction": self.direction,
            "opcode": self.opcode,
            "stream_id": self.stream_id,
            "size": self.size,
            "preview": self.preview,
            "timestamp": self.timestamp,
        }


def _preview_payload(payload: bytes) -> str:
    try:
        return payload.decode("utf-8")[:200]
    except UnicodeDecodeError:
        return payload[:32].hex()


class PluginBroker:
    """Routes custom 0xFE frames on channels 0x0010-0xFFFF to in-process or Unix socket workers."""

    def __init__(
        self,
        send_frame: SendBytesCallback | None = None,
        sock_path: str | Path | None = None,
        register_builtin_demo: bool = True,
        on_system_frame: Callable[[ExtensionFrame], Awaitable[None]] | None = None,
    ) -> None:
        self._send_frame = send_frame
        self._on_system_frame = on_system_frame
        self.sock_path = Path(sock_path) if sock_path else None
        self._inprocess: dict[int, tuple[str, InProcessHandler]] = {}
        self._unix_workers: dict[int, tuple[str, asyncio.StreamWriter]] = {}
        self._server: asyncio.AbstractServer | None = None
        self._client_tasks: set[asyncio.Task[None]] = set()
        self.recent_events: deque[PluginEventRecord] = deque(maxlen=50)
        self._echo_seq = 0

        if register_builtin_demo:
            self.register_inprocess_plugin(
                CHANNEL_ECHO_DEMO,
                "echo-telemetry",
                self._builtin_echo_plugin,
            )

    def set_sender(self, send_frame: SendBytesCallback | None) -> None:
        self._send_frame = send_frame

    def register_inprocess_plugin(
        self,
        channel_id: int,
        name: str,
        handler: InProcessHandler,
    ) -> None:
        if channel_id < CHANNEL_DYNAMIC_MIN or channel_id > 0xFFFF:
            raise ValueError(
                f"Dynamic plugin channel_id must be in 0x0010..0xFFFF, got 0x{channel_id:04X}"
            )
        self._inprocess[channel_id] = (name, handler)

    def list_plugins(self) -> list[dict[str, object]]:
        items: list[dict[str, object]] = []
        for cid, (name, _) in sorted(self._inprocess.items()):
            if cid not in self._unix_workers:
                items.append(
                    {
                        "channel_id": cid,
                        "channel_hex": f"0x{cid:04X}",
                        "name": name,
                        "transport": "in-process",
                    }
                )
        for cid, (name, _) in sorted(self._unix_workers.items()):
            items.append(
                {
                    "channel_id": cid,
                    "channel_hex": f"0x{cid:04X}",
                    "name": name,
                    "transport": "unix-socket",
                }
            )
        return items

    async def start_unix_server(self, sock_path: str | Path | None = None) -> Path | None:
        target = Path(sock_path) if sock_path else self.sock_path
        if target is None:
            return None
        self.sock_path = target
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            target.unlink()
        self._server = await asyncio.start_unix_server(
            self._handle_unix_client, path=os.fspath(target)
        )
        log.info("started plugin broker Unix socket at %s", target)
        return target

    async def stop_unix_server(self) -> None:
        for _, writer in list(self._unix_workers.values()):
            writer.close()
        self._unix_workers.clear()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        for task in list(self._client_tasks):
            task.cancel()
        self._client_tasks.clear()
        if self.sock_path and self.sock_path.exists():
            try:
                self.sock_path.unlink()
            except OSError:
                pass

    async def _send_to_client_tracked(
        self,
        channel_id: int,
        opcode: int,
        stream_id: int,
        payload: bytes,
    ) -> None:
        self.recent_events.appendleft(
            PluginEventRecord(
                channel_id=channel_id,
                direction="plugin->client",
                opcode=opcode,
                stream_id=stream_id,
                size=len(payload),
                preview=_preview_payload(payload),
                timestamp=datetime.now(timezone.utc).isoformat(),
            )
        )
        if self._send_frame is not None:
            raw = pack_extension_frame(channel_id, opcode, stream_id, payload)
            await self._send_frame(raw)

    async def emit_from_server_plugin(
        self,
        channel_id: int,
        opcode: int,
        stream_id: int,
        payload: bytes,
    ) -> None:
        """Push a frame from a server plugin to the connected browser client."""
        await self._send_to_client_tracked(channel_id, opcode, stream_id, payload)

    async def handle_frame(self, frame: ExtensionFrame) -> bool:
        """Route a 0xFE frame from the browser client to the matching plugin."""
        if frame.channel_id < CHANNEL_DYNAMIC_MIN:
            return False

        self.recent_events.appendleft(
            PluginEventRecord(
                channel_id=frame.channel_id,
                direction="client->plugin",
                opcode=frame.opcode,
                stream_id=frame.stream_id,
                size=len(frame.payload),
                preview=_preview_payload(frame.payload),
                timestamp=datetime.now(timezone.utc).isoformat(),
            )
        )

        # Prefer external Unix socket worker if registered on that channel
        worker = self._unix_workers.get(frame.channel_id)
        if worker is not None:
            _, writer = worker
            try:
                writer.write(frame.encode())
                await writer.drain()
                return True
            except OSError as exc:
                log.warning(
                    "unix plugin worker on 0x%04X disconnected: %s",
                    frame.channel_id,
                    exc,
                )
                self._unix_workers.pop(frame.channel_id, None)

        inproc = self._inprocess.get(frame.channel_id)
        if inproc is not None:
            _, handler = inproc

            async def reply_sender(raw_frame: bytes) -> None:
                msg_type, cid, op, sid, plen = HEADER_STRUCT.unpack_from(raw_frame, 0)
                payload = raw_frame[HEADER_SIZE : HEADER_SIZE + plen]
                await self._send_to_client_tracked(cid, op, sid, payload)

            await handler(frame, reply_sender)
            return True

        log.debug("no plugin registered for channel 0x%04X", frame.channel_id)
        return False

    async def _builtin_echo_plugin(
        self,
        frame: ExtensionFrame,
        send_to_client: SendBytesCallback,
    ) -> None:
        self._echo_seq += 1
        if frame.opcode == OP_INIT:
            try:
                parsed: object = json.loads(frame.payload.decode("utf-8"))
            except Exception:
                parsed = frame.payload.decode("utf-8", errors="replace")
            reply_obj = {
                "type": "echo_reply",
                "channel_id": frame.channel_id,
                "seq": self._echo_seq,
                "received": parsed,
                "server_ts": datetime.now(timezone.utc).isoformat(),
            }
            reply_bytes = json.dumps(reply_obj).encode("utf-8")
            await send_to_client(
                pack_extension_frame(
                    frame.channel_id, OP_INIT, frame.stream_id, reply_bytes
                )
            )
        else:
            reply_bytes = b"ECHO:" + frame.payload
            await send_to_client(
                pack_extension_frame(
                    frame.channel_id, OP_DATA_CHUNK, frame.stream_id, reply_bytes
                )
            )

    async def _handle_unix_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._client_tasks.add(task)
        registered_channels: set[int] = set()
        try:
            while True:
                header_bytes = await reader.readexactly(HEADER_SIZE)
                msg_type, channel_id, opcode, stream_id, payload_len = (
                    HEADER_STRUCT.unpack(header_bytes)
                )
                if msg_type != MSG_TYPE_EXT:
                    break
                payload = (
                    await reader.readexactly(payload_len) if payload_len > 0 else b""
                )
                if opcode == OP_REGISTER:
                    name = (
                        payload.decode("utf-8", errors="replace").strip()
                        or f"worker-0x{channel_id:04x}"
                    )
                    self._unix_workers[channel_id] = (name, writer)
                    registered_channels.add(channel_id)
                    log.info(
                        "registered external Unix socket plugin '%s' on channel 0x%04X",
                        name,
                        channel_id,
                    )
                    # Send OP_REGISTER acknowledgement back to worker
                    writer.write(
                        pack_extension_frame(
                            channel_id, OP_REGISTER, stream_id, b"registered"
                        )
                    )
                    await writer.drain()
                elif channel_id < CHANNEL_DYNAMIC_MIN and self._on_system_frame is not None:
                    await self._on_system_frame(
                        ExtensionFrame(
                            channel_id=channel_id,
                            opcode=opcode,
                            stream_id=stream_id,
                            payload=payload,
                        )
                    )
                else:
                    await self._send_to_client_tracked(
                        channel_id, opcode, stream_id, payload
                    )
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            for cid in registered_channels:
                current = self._unix_workers.get(cid)
                if current is not None and current[1] is writer:
                    self._unix_workers.pop(cid, None)
            writer.close()
            if task is not None:
                self._client_tasks.discard(task)
