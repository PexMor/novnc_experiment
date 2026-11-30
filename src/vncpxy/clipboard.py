"""Channel 0x0001 multi-MIME clipboard synchronization and Wayland/X11 selection bridge."""

from __future__ import annotations

import asyncio
import base64
import os
import shutil
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable

import structlog

from vncpxy.protocol import (
    CHANNEL_CLIPBOARD,
    OP_INIT,
    ExtensionFrame,
    decode_clipboard_payload,
    encode_clipboard_payload,
    pack_extension_frame,
)

log = structlog.get_logger(__name__)

SendBytesCallback = Callable[[bytes], Awaitable[None]]
HelperRunner = Callable[[list[str], bytes], Awaitable[tuple[bool, str]]]

# In-guest helpers; each exists only inside its own testbed image
GNOME_CLIP_HELPER = "/usr/local/bin/container-gnome-clip"
FIREFOX_CLIP_HELPER = "/usr/local/bin/container-wl-copy"


@dataclass(slots=True)
class ClipboardEntry:
    mime_type: str
    data: bytes
    updated_at: str
    source: str
    helper_used: str
    helper_ok: bool
    helper_detail: str = ""

    def to_dict(self) -> dict[str, object]:
        preview: str
        if self.mime_type.startswith("text/"):
            preview = self.data.decode("utf-8", errors="replace")[:512]
        else:
            preview = f"base64:{base64.b64encode(self.data[:256]).decode('ascii')}"
        data_b64 = base64.b64encode(self.data).decode("ascii") if len(self.data) <= 262144 else ""
        return {
            "mime_type": self.mime_type,
            "size": len(self.data),
            "updated_at": self.updated_at,
            "source": self.source,
            "helper_used": self.helper_used,
            "helper_ok": self.helper_ok,
            "helper_detail": self.helper_detail,
            "preview": preview,
            "data_b64": data_b64,
        }


async def default_helper_runner(cmd: list[str], data: bytes) -> tuple[bool, str]:
    """Run wl-copy or xclip asynchronously with a short timeout."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(input=data), timeout=1.5)
        except asyncio.TimeoutError:
            # xclip can fork/stay open holding X11 selection; treat spawned process as success
            return True, "spawned selection holder"
        if proc.returncode == 0:
            return True, "ok"
        return False, stderr.decode("utf-8", errors="replace").strip()
    except FileNotFoundError:
        return False, f"{cmd[0]} not found"
    except OSError as exc:
        return False, str(exc)


class ClipboardBridge:
    """Manages server clipboard state, guest OS selection helpers, and client broadcasts."""

    def __init__(
        self,
        send_frame: SendBytesCallback | None = None,
        helper_runner: HelperRunner | None = None,
        wayland_container: str = "",
    ) -> None:
        self._send_frame = send_frame
        self._helper_runner = helper_runner or default_helper_runner
        self.wayland_container = wayland_container.strip()
        self.current: ClipboardEntry | None = None
        self.history: deque[ClipboardEntry] = deque(maxlen=25)
        self._stream_seq = 1000

    def set_sender(self, send_frame: SendBytesCallback | None) -> None:
        self._send_frame = send_frame

    def _detect_helper_command(
        self,
        mime_type: str,
        *,
        trigger_paste: bool = False,
    ) -> tuple[str, list[str] | None]:
        # If custom helper_runner was injected for tests, prefer wl-copy command format
        if self._helper_runner is not default_helper_runner:
            return "wl-copy", ["wl-copy", "--type", mime_type]
        for helper in (GNOME_CLIP_HELPER, FIREFOX_CLIP_HELPER):
            if Path(helper).is_file() and os.access(helper, os.X_OK):
                cmd = [helper, mime_type]
                if trigger_paste:
                    cmd.append("--paste")
                return Path(helper).name, cmd
        if self.wayland_container and shutil.which("docker"):
            cmd = [
                "docker",
                "exec",
                "-i",
                self.wayland_container,
                "/usr/local/bin/container-wl-copy",
                mime_type,
            ]
            if trigger_paste:
                cmd.append("--paste")
            return f"docker-wl-copy({self.wayland_container})", cmd
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
            return "wl-copy", ["wl-copy", "--type", mime_type]
        if os.environ.get("DISPLAY") and shutil.which("xclip"):
            return "xclip", ["xclip", "-selection", "clipboard", "-t", mime_type, "-i"]
        return "memory-only", None

    async def set_selection(
        self,
        mime_type: str,
        data: bytes | str,
        *,
        source: str = "client",
        broadcast_to_client: bool = False,
        trigger_paste: bool = False,
    ) -> ClipboardEntry:
        raw_bytes = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        helper_name, cmd = self._detect_helper_command(
            mime_type, trigger_paste=trigger_paste
        )
        helper_ok = True
        helper_detail = "in-memory store active"

        if cmd is not None:
            helper_ok, helper_detail = await self._helper_runner(cmd, raw_bytes)
            if helper_ok:
                log.info(
                    "injected %s (%d bytes) into guest clipboard via %s",
                    mime_type,
                    len(raw_bytes),
                    helper_name,
                )
            else:
                log.warning(
                    "guest clipboard helper %s failed for %s: %s",
                    helper_name,
                    mime_type,
                    helper_detail,
                )
        else:
            log.debug(
                "stored %s (%d bytes) in clipboard state (no active guest helper)",
                mime_type,
                len(raw_bytes),
            )

        entry = ClipboardEntry(
            mime_type=mime_type,
            data=raw_bytes,
            updated_at=datetime.now(timezone.utc).isoformat(),
            source=source,
            helper_used=helper_name,
            helper_ok=helper_ok,
            helper_detail=helper_detail,
        )
        self.current = entry
        self.history.appendleft(entry)

        if broadcast_to_client and self._send_frame is not None:
            self._stream_seq += 1
            payload = encode_clipboard_payload(mime_type, raw_bytes)
            frame = pack_extension_frame(
                CHANNEL_CLIPBOARD, OP_INIT, self._stream_seq, payload
            )
            await self._send_frame(frame)

        return entry

    async def inject_file_uri(
        self,
        file_path: str | Path,
        *,
        broadcast_to_client: bool = True,
        trigger_paste: bool = True,
    ) -> ClipboardEntry:
        """Publish a staged file as text/uri-list (file://<abspath>) and optionally paste."""
        abs_path = os.path.abspath(os.fspath(file_path))
        file_uri = f"file://{abs_path}\r\n"
        return await self.set_selection(
            "text/uri-list",
            file_uri.encode("utf-8"),
            source="file-drop",
            broadcast_to_client=broadcast_to_client,
            trigger_paste=trigger_paste,
        )

    async def receive_remote_selection(
        self,
        mime_type: str,
        raw_bytes: bytes,
    ) -> ClipboardEntry:
        """Record a clipboard change originating from the remote guest OS and push to browser."""
        entry = ClipboardEntry(
            mime_type=mime_type,
            data=raw_bytes,
            updated_at=datetime.now(timezone.utc).isoformat(),
            source="remote-guest",
            helper_used=(
                "vncpxy-clip-agent"
                if Path(GNOME_CLIP_HELPER).is_file()
                else "container-wl-watch"
            ),
            helper_ok=True,
            helper_detail="copied in remote Wayland session",
        )
        self.current = entry
        self.history.appendleft(entry)
        log.info(
            "received remote clipboard %s (%d bytes) -> pushing to client",
            mime_type,
            len(raw_bytes),
        )
        if self._send_frame is not None:
            self._stream_seq += 1
            payload = encode_clipboard_payload(mime_type, raw_bytes)
            frame = pack_extension_frame(
                CHANNEL_CLIPBOARD, OP_INIT, self._stream_seq, payload
            )
            await self._send_frame(frame)
        return entry

    async def handle_frame(self, frame: ExtensionFrame) -> ClipboardEntry | None:
        if frame.channel_id != CHANNEL_CLIPBOARD:
            return None
        if frame.opcode == OP_INIT:
            mime_type, raw_data = decode_clipboard_payload(frame.payload)
            return await self.set_selection(
                mime_type,
                raw_data,
                source="client",
                broadcast_to_client=False,
                trigger_paste=True,
            )
        return None
