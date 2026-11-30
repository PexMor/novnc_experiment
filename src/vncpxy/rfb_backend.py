"""RFB 3.8 backends: built-in synthetic interactive framebuffer and upstream TCP VNC proxy."""

from __future__ import annotations

import asyncio
import struct
from dataclasses import dataclass, field
from typing import Awaitable, Callable

import structlog

log = structlog.get_logger(__name__)

SendBytesCallback = Callable[[bytes], Awaitable[None]]

RFB_VERSION_3_8 = b"RFB 003.008\n"
SECURITY_NONE = 1
SECURITY_VNC_AUTH = 2
UPSTREAM_HANDSHAKE_TIMEOUT = 10.0


class RfbHandshakeError(Exception):
    """The RFB handshake failed; the message never contains the password."""


def vnc_auth_response(password: str | bytes, challenge: bytes) -> bytes:
    """Answer a VNC authentication challenge (DES with bit-mirrored key bytes).

    Only the first 8 password bytes count; shorter passwords are NUL padded.
    DES is weak: it is used solely because the VNC protocol requires it.
    """
    # Imported lazily: guests without upstream passwords need no DES library.
    try:
        from Crypto.Cipher import DES  # PyPI pycryptodome
    except ImportError:
        from Cryptodome.Cipher import DES  # Debian python3-pycryptodome

    raw = password.encode("utf-8") if isinstance(password, str) else bytes(password)
    key = bytes(int(f"{b:08b}"[::-1], 2) for b in raw[:8].ljust(8, b"\x00"))
    return DES.new(key, DES.MODE_ECB).encrypt(challenge)

# Minimal 5x7 ASCII bitmap font (columns encoded as 7-bit integers) for rendering
# crisp diagnostic text directly into the synthetic VNC framebuffer.
_FONT_5X7: dict[str, tuple[int, int, int, int, int]] = {
    " ": (0x00, 0x00, 0x00, 0x00, 0x00),
    "!": (0x00, 0x00, 0x5F, 0x00, 0x00),
    '"': (0x00, 0x07, 0x00, 0x07, 0x00),
    "#": (0x14, 0x7F, 0x14, 0x7F, 0x14),
    "$": (0x24, 0x2A, 0x7F, 0x2A, 0x12),
    "%": (0x23, 0x13, 0x08, 0x64, 0x62),
    "&": (0x36, 0x49, 0x55, 0x22, 0x50),
    "'": (0x00, 0x05, 0x03, 0x00, 0x00),
    "(": (0x00, 0x1C, 0x22, 0x41, 0x00),
    ")": (0x00, 0x41, 0x22, 0x1C, 0x00),
    "*": (0x14, 0x08, 0x3E, 0x08, 0x14),
    "+": (0x08, 0x08, 0x3E, 0x08, 0x08),
    ",": (0x00, 0x50, 0x30, 0x00, 0x00),
    "-": (0x08, 0x08, 0x08, 0x08, 0x08),
    ".": (0x00, 0x60, 0x60, 0x00, 0x00),
    "/": (0x20, 0x10, 0x08, 0x04, 0x02),
    "0": (0x3E, 0x51, 0x49, 0x45, 0x3E),
    "1": (0x00, 0x42, 0x7F, 0x40, 0x00),
    "2": (0x42, 0x61, 0x51, 0x49, 0x46),
    "3": (0x21, 0x41, 0x45, 0x4B, 0x31),
    "4": (0x18, 0x14, 0x12, 0x7F, 0x10),
    "5": (0x27, 0x45, 0x45, 0x45, 0x39),
    "6": (0x3C, 0x4A, 0x49, 0x49, 0x30),
    "7": (0x01, 0x71, 0x09, 0x05, 0x03),
    "8": (0x36, 0x49, 0x49, 0x49, 0x36),
    "9": (0x06, 0x49, 0x49, 0x29, 0x1E),
    ":": (0x00, 0x36, 0x36, 0x00, 0x00),
    ";": (0x00, 0x56, 0x36, 0x00, 0x00),
    "<": (0x08, 0x14, 0x22, 0x41, 0x00),
    "=": (0x14, 0x14, 0x14, 0x14, 0x14),
    ">": (0x00, 0x41, 0x22, 0x14, 0x08),
    "?": (0x02, 0x01, 0x51, 0x09, 0x06),
    "@": (0x32, 0x49, 0x79, 0x41, 0x3E),
    "A": (0x7E, 0x11, 0x11, 0x11, 0x7E),
    "B": (0x7F, 0x49, 0x49, 0x49, 0x36),
    "C": (0x3E, 0x41, 0x41, 0x41, 0x22),
    "D": (0x7F, 0x41, 0x41, 0x22, 0x1C),
    "E": (0x7F, 0x49, 0x49, 0x49, 0x41),
    "F": (0x7F, 0x09, 0x09, 0x09, 0x01),
    "G": (0x3E, 0x41, 0x49, 0x49, 0x7A),
    "H": (0x7F, 0x08, 0x08, 0x08, 0x7F),
    "I": (0x00, 0x41, 0x7F, 0x41, 0x00),
    "J": (0x20, 0x40, 0x41, 0x3F, 0x01),
    "K": (0x7F, 0x08, 0x14, 0x22, 0x41),
    "L": (0x7F, 0x40, 0x40, 0x40, 0x40),
    "M": (0x7F, 0x02, 0x0C, 0x02, 0x7F),
    "N": (0x7F, 0x04, 0x08, 0x10, 0x7F),
    "O": (0x3E, 0x41, 0x41, 0x41, 0x3E),
    "P": (0x7F, 0x09, 0x09, 0x09, 0x06),
    "Q": (0x3E, 0x41, 0x51, 0x21, 0x5E),
    "R": (0x7F, 0x09, 0x19, 0x29, 0x46),
    "S": (0x46, 0x49, 0x49, 0x49, 0x31),
    "T": (0x01, 0x01, 0x7F, 0x01, 0x01),
    "U": (0x3F, 0x40, 0x40, 0x40, 0x3F),
    "V": (0x1F, 0x20, 0x40, 0x20, 0x1F),
    "W": (0x3F, 0x40, 0x38, 0x40, 0x3F),
    "X": (0x63, 0x14, 0x08, 0x14, 0x63),
    "Y": (0x07, 0x08, 0x70, 0x08, 0x07),
    "Z": (0x61, 0x51, 0x49, 0x45, 0x43),
    "[": (0x00, 0x7F, 0x41, 0x41, 0x00),
    "\\": (0x02, 0x04, 0x08, 0x10, 0x20),
    "]": (0x00, 0x41, 0x41, 0x7F, 0x00),
    "_": (0x40, 0x40, 0x40, 0x40, 0x40),
}


@dataclass(slots=True)
class DesktopStatus:
    last_file: str = "None (drag & drop a file onto canvas)"
    last_file_uri: str = "-"
    last_clipboard_mime: str = "text/plain"
    last_clipboard_preview: str = "Ready for copy & paste"
    last_plugin_event: str = "Channel 0x0020 echo-telemetry active"
    pointer_x: int = 400
    pointer_y: int = 300
    pointer_buttons: int = 0
    # Scroll steps received, in RFB button order 4-7: up, down, left, right
    scroll_counts: list[int] = field(default_factory=lambda: [0, 0, 0, 0])
    key_count: int = 0
    last_key: int = 0
    dirty: bool = True
    update_event: asyncio.Event = field(default_factory=asyncio.Event)

    def mark_dirty(self) -> None:
        self.dirty = True
        self.update_event.set()


class SyntheticRfbSession:
    """Built-in async RFB 3.8 server rendering an interactive 800x600 desktop framebuffer."""

    WIDTH = 800
    HEIGHT = 600
    DESKTOP_NAME = b"vncpxy-wayland-ext-workbench"

    def __init__(
        self,
        send_to_client: SendBytesCallback,
        status: DesktopStatus | None = None,
    ) -> None:
        self._send = send_to_client
        self.status = status or DesktopStatus()
        self._state = "PROTOCOL_VERSION"
        self._buf = bytearray()
        self._fb = bytearray(self.WIDTH * self.HEIGHT * 4)
        self._closed = False
        self._pending_incremental = False
        self._watcher_task: asyncio.Task[None] | None = None
        self._render_desktop()

    async def start(self) -> None:
        """Initiate RFB 3.8 handshake by sending Server ProtocolVersion."""
        await self._send(RFB_VERSION_3_8)
        self._watcher_task = asyncio.create_task(self._watch_dirty_updates())

    async def close(self) -> None:
        self._closed = True
        if self._watcher_task is not None:
            self._watcher_task.cancel()
            self._watcher_task = None

    async def _watch_dirty_updates(self) -> None:
        try:
            while not self._closed:
                await self.status.update_event.wait()
                self.status.update_event.clear()
                if self._state == "NORMAL" and self._pending_incremental:
                    self._pending_incremental = False
                    await self._send_full_framebuffer()
        except asyncio.CancelledError:
            pass

    async def feed_client_bytes(self, data: bytes) -> None:
        """Process incoming standard RFB bytes from the WebSocket client."""
        self._buf.extend(data)

        while not self._closed and self._buf:
            if self._state == "PROTOCOL_VERSION":
                if len(self._buf) < 12:
                    return
                del self._buf[:12]
                # Offer SecurityType 1 (None)
                await self._send(b"\x01\x01")
                self._state = "SECURITY_CHOICE"

            elif self._state == "SECURITY_CHOICE":
                if len(self._buf) < 1:
                    return
                del self._buf[:1]
                # Send SecurityResult = 0 (OK)
                await self._send(struct.pack("!I", 0))
                self._state = "CLIENT_INIT"

            elif self._state == "CLIENT_INIT":
                if len(self._buf) < 1:
                    return
                del self._buf[:1]
                await self._send(self._build_server_init())
                self._state = "NORMAL"

            elif self._state == "NORMAL":
                msg_type = self._buf[0]
                if msg_type == 0:  # SetPixelFormat (20 bytes)
                    if len(self._buf) < 20:
                        return
                    del self._buf[:20]
                elif msg_type == 2:  # SetEncodings
                    if len(self._buf) < 4:
                        return
                    (_, num_enc) = struct.unpack_from("!BBH", self._buf, 0)[1:]
                    total = 4 + 4 * num_enc
                    if len(self._buf) < total:
                        return
                    del self._buf[:total]
                elif msg_type == 3:  # FramebufferUpdateRequest (10 bytes)
                    if len(self._buf) < 10:
                        return
                    _, incremental, _x, _y, _w, _h = struct.unpack_from(
                        "!BBHHHH", self._buf, 0
                    )
                    del self._buf[:10]
                    if incremental == 0 or self.status.dirty:
                        await self._send_full_framebuffer()
                    else:
                        self._pending_incremental = True
                elif msg_type == 4:  # KeyEvent (8 bytes)
                    if len(self._buf) < 8:
                        return
                    _, down_flag, _, key = struct.unpack_from("!BBHI", self._buf, 0)
                    del self._buf[:8]
                    if down_flag:
                        self.status.key_count += 1
                        self.status.last_key = key
                        self.status.mark_dirty()
                elif msg_type == 5:  # PointerEvent (6 bytes)
                    if len(self._buf) < 6:
                        return
                    _, mask, px, py = struct.unpack_from("!BBHH", self._buf, 0)
                    del self._buf[:6]
                    changed = (
                        mask != self.status.pointer_buttons
                        or abs(px - self.status.pointer_x) >= 16
                        or abs(py - self.status.pointer_y) >= 16
                    )
                    # A scroll step is one press of button 4-7 (mask bits 3-6)
                    pressed = mask & ~self.status.pointer_buttons
                    for index in range(4):
                        if pressed & (8 << index):
                            self.status.scroll_counts[index] += 1
                    self.status.pointer_buttons = mask
                    self.status.pointer_x = min(max(px, 0), self.WIDTH - 1)
                    self.status.pointer_y = min(max(py, 0), self.HEIGHT - 1)
                    if changed:
                        self.status.mark_dirty()
                elif msg_type == 6:  # ClientCutText
                    if len(self._buf) < 8:
                        return
                    (length,) = struct.unpack_from("!I", self._buf, 4)
                    total = 8 + length
                    if len(self._buf) < total:
                        return
                    cut_bytes = bytes(self._buf[8:total])
                    del self._buf[:total]
                    self.status.last_clipboard_mime = "text/plain (RFB CutText)"
                    self.status.last_clipboard_preview = cut_bytes.decode(
                        " latin-1", errors="replace"
                    )[:60]
                    self.status.mark_dirty()
                else:
                    # Unknown standard message byte: consume 1 byte to avoid infinite loop
                    del self._buf[:1]

    def _build_server_init(self) -> bytes:
        pixel_format = struct.pack(
            "!BBBBHHHBBBxxx",
            32,   # bits-per-pixel
            24,   # depth
            0,    # big-endian-flag (0 = little-endian BGRA in 32-bit word)
            1,    # true-color-flag
            255,  # red-max
            255,  # green-max
            255,  # blue-max
            16,   # red-shift
            8,    # green-shift
            0,    # blue-shift
        )
        return (
            struct.pack("!HH", self.WIDTH, self.HEIGHT)
            + pixel_format
            + struct.pack("!I", len(self.DESKTOP_NAME))
            + self.DESKTOP_NAME
        )

    async def _send_full_framebuffer(self) -> None:
        self.status.dirty = False
        self._render_desktop()
        # FramebufferUpdate header (type=0, padding=0, num_rects=1) + Raw rect (encoding=0)
        rect_hdr = struct.pack(
            "!BxHHHHHi",
            0,
            1,
            0,
            0,
            self.WIDTH,
            self.HEIGHT,
            0,  # Raw encoding
        )
        await self._send(rect_hdr + bytes(self._fb))

    def _fill_rect(
        self, x: int, y: int, w: int, h: int, r: int, g: int, b: int
    ) -> None:
        x0 = max(0, min(self.WIDTH, x))
        y0 = max(0, min(self.HEIGHT, y))
        x1 = max(0, min(self.WIDTH, x + w))
        y1 = max(0, min(self.HEIGHT, y + h))
        if x1 <= x0 or y1 <= y0:
            return
        # Little-endian 32-bit pixel with red_shift=16, green_shift=8, blue_shift=0 -> [B, G, R, 0]
        pixel = bytes((b & 0xFF, g & 0xFF, r & 0xFF, 0xFF))
        row_bytes = pixel * (x1 - x0)
        stride = self.WIDTH * 4
        for row in range(y0, y1):
            start = row * stride + x0 * 4
            self._fb[start : start + len(row_bytes)] = row_bytes

    def _draw_text(
        self,
        x: int,
        y: int,
        text: str,
        r: int = 240,
        g: int = 246,
        b: int = 252,
        scale: int = 2,
    ) -> None:
        cx = x
        for ch in text.upper():
            glyph = _FONT_5X7.get(ch, _FONT_5X7["?"])
            for col_idx, col_bits in enumerate(glyph):
                for row_idx in range(7):
                    if (col_bits >> row_idx) & 1:
                        self._fill_rect(
                            cx + col_idx * scale,
                            y + row_idx * scale,
                            scale,
                            scale,
                            r,
                            g,
                            b,
                        )
            cx += 6 * scale

    def _render_desktop(self) -> None:
        # Deep slate desktop background
        self._fill_rect(0, 0, self.WIDTH, self.HEIGHT, 15, 23, 42)
        # Top Wayland panel bar
        self._fill_rect(0, 0, self.WIDTH, 44, 30, 41, 59)
        self._fill_rect(0, 44, self.WIDTH, 2, 56, 189, 248)
        self._draw_text(
            18,
            15,
            "VNCPXY WAYLAND / RFB 0XFE EXTENSION WORKBENCH",
            56,
            189,
            248,
            scale=2,
        )

        # Window 1: Wayland Drop Target & Staging Area
        self._fill_rect(36, 72, 728, 220, 30, 41, 59)
        self._fill_rect(36, 72, 728, 32, 51, 65, 85)
        self._draw_text(52, 81, "WAYLAND STAGING & DND TARGET (/RUN/USER/VNC-DROP)", 255, 255, 255, 2)
        self._draw_text(56, 124, f"LAST FILE : {self.status.last_file[:48]}", 74, 222, 128, 2)
        self._draw_text(56, 156, f"STAGE URI : {self.status.last_file_uri[:48]}", 203, 213, 225, 2)
        self._draw_text(
            56,
            196,
            "DROP ANY FILE ON THIS CANVAS TO STREAM CHUNKS ON CHANNEL 0X0002",
            148,
            163,
            184,
            2,
        )
        self._draw_text(
            56,
            224,
            "AUTO-INJECTS FILE:// URI INTO WAYLAND SELECTION (TEXT/URI-LIST)",
            148,
            163,
            184,
            2,
        )

        # Window 2: Clipboard & Plugin Bus Monitor
        self._fill_rect(36, 316, 728, 240, 30, 41, 59)
        self._fill_rect(36, 316, 728, 32, 51, 65, 85)
        self._draw_text(52, 325, "CLIPBOARD (0X0001) & PLUGIN BUS (0X0010-0XFFFF)", 255, 255, 255, 2)
        self._draw_text(
            56,
            368,
            f"CLIP MIME : {self.status.last_clipboard_mime[:48]}",
            250,
            204,
            21,
            2,
        )
        self._draw_text(
            56,
            400,
            f"CLIP DATA : {self.status.last_clipboard_preview[:48]}",
            226,
            232,
            240,
            2,
        )
        self._draw_text(
            56,
            440,
            f"PLUGIN BUS: {self.status.last_plugin_event[:48]}",
            192,
            132,
            252,
            2,
        )
        self._draw_text(
            56,
            488,
            f"POINTER   : X={self.status.pointer_x} Y={self.status.pointer_y} BTN={self.status.pointer_buttons} KEYS={self.status.key_count}",
            148,
            163,
            184,
            2,
        )

        up, down, left, right = self.status.scroll_counts
        self._draw_text(
            56,
            520,
            f"SCROLL    : UP={up} DOWN={down} LEFT={left} RIGHT={right}",
            148,
            163,
            184,
            2,
        )

        # Render live cursor crosshair at pointer_x, pointer_y
        px, py = self.status.pointer_x, self.status.pointer_y
        color = (244, 63, 94) if self.status.pointer_buttons else (56, 189, 248)
        self._fill_rect(px - 8, py - 1, 17, 3, *color)
        self._fill_rect(px - 1, py - 8, 3, 17, *color)


class TcpRfbSession:
    """Upstream TCP VNC proxy session forwarding raw RFB bytes between WebSocket and TCP."""

    def __init__(
        self,
        host: str,
        port: int,
        send_to_client: SendBytesCallback,
        password: str = "",
    ) -> None:
        self._password = password
        # Set only while we, not the upstream server, answer the client's handshake
        self._client_step: str | None = None
        self._client_buf = bytearray()
        self.host = host
        self.port = port
        self._send = send_to_client
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._pump_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._reader, self._writer = await asyncio.open_connection(self.host, self.port)
        if not self._password:
            self._pump_task = asyncio.create_task(self._pump_upstream())
            return
        try:
            await asyncio.wait_for(
                self._authenticate_upstream(), timeout=UPSTREAM_HANDSHAKE_TIMEOUT
            )
        except asyncio.TimeoutError as exc:
            raise RfbHandshakeError("upstream VNC handshake timed out") from exc
        except (asyncio.IncompleteReadError, ConnectionError) as exc:
            raise RfbHandshakeError("upstream closed during the VNC handshake") from exc
        self._client_step = "version"
        await self._send(RFB_VERSION_3_8)

    async def _authenticate_upstream(self) -> None:
        assert self._reader is not None and self._writer is not None
        version = await self._reader.readexactly(12)
        if not version.startswith(b"RFB ") or version < b"RFB 003.007\n":
            raise RfbHandshakeError("upstream RFB version is older than 3.7")
        # 3.8 is the newest version we speak; Apple-style 3.889 also accepts it
        reply = min(version, RFB_VERSION_3_8)
        self._writer.write(reply)
        count = (await self._reader.readexactly(1))[0]
        if count == 0:
            raise RfbHandshakeError("upstream rejected the connection")
        if SECURITY_VNC_AUTH not in await self._reader.readexactly(count):
            raise RfbHandshakeError("upstream does not offer VNC password authentication")
        self._writer.write(bytes([SECURITY_VNC_AUTH]))
        challenge = await self._reader.readexactly(16)
        self._writer.write(vnc_auth_response(self._password, challenge))
        await self._writer.drain()
        if await self._reader.readexactly(4) != b"\x00\x00\x00\x00":
            raise RfbHandshakeError("upstream rejected the VNC password")

    async def _pump_upstream(self) -> None:
        assert self._reader is not None
        try:
            while True:
                chunk = await self._reader.read(262144)
                if not chunk:
                    break
                await self._send(chunk)
        except (asyncio.CancelledError, ConnectionError):
            pass

    async def feed_client_bytes(self, data: bytes) -> None:
        if self._client_step is not None:
            data = await self._answer_client_handshake(data)
        if data and self._writer is not None:
            self._writer.write(data)
            await self._writer.drain()

    async def _answer_client_handshake(self, data: bytes) -> bytes:
        """Play an unprotected RFB 3.8 server; return bytes meant for upstream."""
        self._client_buf += data
        if self._client_step == "version":
            if len(self._client_buf) < 12:
                return b""
            if bytes(self._client_buf[:12]) != RFB_VERSION_3_8:
                raise RfbHandshakeError("client does not speak RFB 3.8")
            del self._client_buf[:12]
            self._client_step = "security"
            await self._send(bytes([1, SECURITY_NONE]))
        if self._client_step == "security":
            if not self._client_buf:
                return b""
            if self._client_buf[0] != SECURITY_NONE:
                raise RfbHandshakeError("client did not select security type None")
            del self._client_buf[:1]
            self._client_step = None
            await self._send(b"\x00\x00\x00\x00")
            self._pump_task = asyncio.create_task(self._pump_upstream())
        rest = bytes(self._client_buf)
        self._client_buf.clear()
        return rest

    async def close(self) -> None:
        if self._pump_task is not None:
            self._pump_task.cancel()
            self._pump_task = None
        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except Exception:
                pass
            self._writer = None
