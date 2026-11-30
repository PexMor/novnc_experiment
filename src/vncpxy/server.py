"""aiohttp HTTP workbench + WebSocket RFB/0xFE sidecar proxy server with token auth."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import secrets
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import structlog
from aiohttp import WSMsgType, web

from vncpxy.broker import PluginBroker
from vncpxy.clipboard import ClipboardBridge
from vncpxy.protocol import (
    CHANNEL_CLIPBOARD,
    CHANNEL_FILE_TRANSFER,
    OP_INIT,
    ExtensionFrame,
    ProtocolError,
    decode_clipboard_payload,
    is_extension_frame,
    unpack_extension_frame,
)
from vncpxy.reassembler import VNCFileReassembler
from vncpxy.rfb_backend import (
    DesktopStatus,
    RfbHandshakeError,
    SyntheticRfbSession,
    TcpRfbSession,
)

log = structlog.get_logger(__name__)

COOKIE_NAME = "vncpxy_token"
STATIC_DIR = Path(__file__).parent / "static"


def parse_host_port(target: str) -> tuple[str, int]:
    host, _, port_str = target.rpartition(":")
    if not host or not port_str:
        raise ValueError(f"Expected host:port for --vnc-target, got {target!r}")
    return host, int(port_str)


class VncProxyService:
    """Holds shared state for the workbench, RFB sessions, file staging, clipboard, and plugins."""

    def __init__(
        self,
        *,
        api_token: str,
        staging_dir: str | Path,
        rfb_backend: str = "synthetic",
        vnc_target: str = "",
        plugin_sock: str | Path | None = None,
        max_upload_bytes: int = 512 * 1024 * 1024,
        wayland_container: str = "",
        no_auth: bool = False,
        vnc_password: str = "",
        no_resize: bool = False,
    ) -> None:
        if not api_token and not no_auth:
            raise ValueError("api_token is required")
        self.api_token = api_token
        self.no_auth = no_auth
        self.staging_dir = Path(staging_dir).resolve()
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        self.rfb_backend = rfb_backend
        self.vnc_target = vnc_target
        # Secret: must never reach logs, events, or /api/state
        self._vnc_password = vnc_password
        self.no_resize = no_resize
        self.max_upload_bytes = max_upload_bytes

        self.desktop_status = DesktopStatus()
        self.active_ws: set[web.WebSocketResponse] = set()
        self.protocol_events: deque[dict[str, object]] = deque(maxlen=60)

        self.clipboard = ClipboardBridge(
            send_frame=self.broadcast_extension_frame,
            wayland_container=wayland_container,
        )
        self.reassembler = VNCFileReassembler(
            staging_dir=self.staging_dir,
            send_frame=self.broadcast_extension_frame,
            clipboard_bridge=self.clipboard,
            max_upload_bytes=self.max_upload_bytes,
        )
        self.broker = PluginBroker(
            send_frame=self.broadcast_extension_frame,
            sock_path=plugin_sock,
            register_builtin_demo=True,
            on_system_frame=self._handle_unix_system_frame,
        )

    async def _handle_unix_system_frame(self, frame: ExtensionFrame) -> None:
        if frame.channel_id == CHANNEL_CLIPBOARD and frame.opcode == OP_INIT:
            try:
                mime_type, raw_data = decode_clipboard_payload(frame.payload)
            except ProtocolError:
                return
            entry = await self.clipboard.receive_remote_selection(mime_type, raw_data)
            self.desktop_status.last_clipboard_mime = entry.mime_type
            self.desktop_status.last_clipboard_preview = str(entry.to_dict()["preview"])[:48]
            self.desktop_status.mark_dirty()
            self.record_event(
                "remote_clipboard_sync",
                mime_type=mime_type,
                size=len(raw_data),
            )
    async def broadcast_extension_frame(self, raw_frame: bytes) -> None:
        dead: list[web.WebSocketResponse] = []
        for ws in list(self.active_ws):
            if ws.closed:
                dead.append(ws)
                continue
            try:
                await ws.send_bytes(raw_frame)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.active_ws.discard(ws)

    def record_event(self, kind: str, **details: object) -> None:
        self.protocol_events.appendleft(
            {
                "kind": kind,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                **details,
            }
        )

    def extract_token(self, request: web.Request) -> tuple[str, str]:
        """Return (candidate_token, source) from Bearer header, ?token= query, or cookie."""
        auth = request.headers.get("Authorization", "")
        scheme, _, token = auth.partition(" ")
        if scheme.lower() == "bearer" and token:
            return token.strip(), "header"
        q_token = request.query.get("token", "")
        if q_token:
            return q_token, "query"
        c_token = request.cookies.get(COOKIE_NAME, "")
        if c_token:
            return c_token, "cookie"
        return "", "none"

    def is_authorized(self, request: web.Request) -> tuple[bool, str]:
        if self.no_auth:
            return True, "no-auth"
        candidate, source = self.extract_token(request)
        if not candidate:
            return False, "none"
        return secrets.compare_digest(candidate, self.api_token), source
    async def route_extension_frame(self, raw: bytes) -> None:
        try:
            frame = unpack_extension_frame(raw)
        except ProtocolError as exc:
            log.warning("dropping malformed 0xFE frame: %s", exc)
            self.record_event("malformed_frame", error=str(exc))
            return

        self.record_event(
            "rx_frame",
            channel_id=frame.channel_id,
            channel_hex=f"0x{frame.channel_id:04X}",
            opcode=frame.opcode,
            stream_id=frame.stream_id,
            payload_len=len(frame.payload),
        )

        if frame.channel_id == CHANNEL_CLIPBOARD:
            entry = await self.clipboard.handle_frame(frame)
            if entry is not None:
                self.desktop_status.last_clipboard_mime = entry.mime_type
                preview = str(entry.to_dict()["preview"])
                self.desktop_status.last_clipboard_preview = preview[:48]
                self.desktop_status.mark_dirty()

        elif frame.channel_id == CHANNEL_FILE_TRANSFER:
            prev_completed = len(self.reassembler.completed_files)
            await self.reassembler.handle_frame(frame)
            if len(self.reassembler.completed_files) > prev_completed:
                latest = self.reassembler.completed_files[0]
                self.desktop_status.last_file = f"{latest.filename} ({latest.size} B)"
                self.desktop_status.last_file_uri = latest.uri
                self.desktop_status.last_clipboard_mime = "text/uri-list"
                self.desktop_status.last_clipboard_preview = latest.uri
                self.desktop_status.mark_dirty()

        else:
            handled = await self.broker.handle_frame(frame)
            if handled and self.broker.recent_events:
                ev = self.broker.recent_events[0]
                self.desktop_status.last_plugin_event = (
                    f"0x{ev.channel_id:04X} op={ev.opcode} {ev.preview[:32]}"
                )
                self.desktop_status.mark_dirty()

    def build_state_snapshot(self) -> dict[str, object]:
        return {
            "rfb_backend": self.rfb_backend,
            "vnc_target": self.vnc_target,
            "staging_dir": str(self.staging_dir),
            "active_ws_clients": len(self.active_ws),
            "active_streams": [
                {
                    "stream_id": s.stream_id,
                    "filename": s.filename,
                    "bytes_written": s.bytes_written,
                    "total_size": s.total_size,
                    "mime_type": s.mime_type,
                }
                for s in self.reassembler.active_streams.values()
            ],
            "staged_files": [f.to_dict() for f in self.reassembler.completed_files],
            "aborted_streams": list(self.reassembler.aborted_streams),
            "clipboard": self.clipboard.current.to_dict() if self.clipboard.current else None,
            "clipboard_history": [c.to_dict() for c in self.clipboard.history],
            "plugins": self.broker.list_plugins(),
            "plugin_events": [e.to_dict() for e in self.broker.recent_events],
            "protocol_events": list(self.protocol_events),
            "desktop": {
                "pointer_x": self.desktop_status.pointer_x,
                "pointer_y": self.desktop_status.pointer_y,
                "pointer_buttons": self.desktop_status.pointer_buttons,
                "key_count": self.desktop_status.key_count,
                "last_file": self.desktop_status.last_file,
                "last_file_uri": self.desktop_status.last_file_uri,
            },
        }


SERVICE_KEY = web.AppKey("service", VncProxyService)


def create_app(service: VncProxyService) -> web.Application:
    @web.middleware
    async def auth_middleware(
        request: web.Request,
        handler: Any,
    ) -> web.StreamResponse:
        ok, source = service.is_authorized(request)
        if not ok:
            raise web.HTTPUnauthorized(
                text=json.dumps({"error": "invalid or missing token"}),
                content_type="application/json",
                headers={"WWW-Authenticate": 'Bearer realm="vncpxy"'},
            )
        response = await handler(request)
        if not isinstance(response, web.WebSocketResponse):
            response.headers["Cache-Control"] = (
                "no-store, no-cache, must-revalidate, max-age=0"
            )
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
            if source in ("query", "header"):
                response.set_cookie(
                    COOKIE_NAME,
                    service.api_token,
                    httponly=True,
                    samesite="Lax",
                    path="/",
                )
        return response

    app = web.Application(middlewares=[auth_middleware])
    app[SERVICE_KEY] = service

    async def on_startup(app_instance: web.Application) -> None:
        svc = app_instance[SERVICE_KEY]
        if svc.broker.sock_path is not None:
            await svc.broker.start_unix_server()

    async def on_cleanup(app_instance: web.Application) -> None:
        svc = app_instance[SERVICE_KEY]
        await svc.broker.stop_unix_server()
        for ws in list(svc.active_ws):
            await ws.close()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    async def handle_index(_request: web.Request) -> web.StreamResponse:
        index_file = STATIC_DIR / "index.html"
        if not index_file.exists():
            return web.Response(
                text="<!doctype html><title>vncpxy</title><h1>vncpxy workbench</h1>",
                content_type="text/html",
            )
        return web.Response(
            text=index_file.read_text(encoding="utf-8"),
            content_type="text/html",
        )
    async def handle_state(_request: web.Request) -> web.Response:
        return web.json_response(service.build_state_snapshot())

    async def handle_post_clipboard(request: web.Request) -> web.Response:
        body = await request.json()
        mime_type = str(body.get("mime_type", "text/plain"))
        if "data_b64" in body:
            raw_data = base64.b64decode(body["data_b64"])
        else:
            raw_data = str(body.get("text", "")).encode("utf-8")
        entry = await service.clipboard.set_selection(
            mime_type,
            raw_data,
            source="server-api",
            broadcast_to_client=True,
        )
        service.desktop_status.last_clipboard_mime = entry.mime_type
        service.desktop_status.last_clipboard_preview = str(entry.to_dict()["preview"])[:48]
        service.desktop_status.mark_dirty()
        return web.json_response(entry.to_dict())

    async def handle_get_staged_file(request: web.Request) -> web.StreamResponse:
        name = Path(request.match_info["filename"]).name
        target = (service.staging_dir / name).resolve()
        if not target.exists() or target.parent != service.staging_dir:
            raise web.HTTPNotFound(text="Staged file not found")
        return web.FileResponse(target)

    async def handle_post_plugin_send(request: web.Request) -> web.Response:
        body = await request.json()
        channel_id = int(body.get("channel_id", 0x0020))
        opcode = int(body.get("opcode", OP_INIT))
        stream_id = int(body.get("stream_id", 1))
        if "payload_b64" in body:
            payload = base64.b64decode(body["payload_b64"])
        elif "json" in body:
            payload = json.dumps(body["json"]).encode("utf-8")
        else:
            payload = str(body.get("text", "")).encode("utf-8")
        await service.broker.emit_from_server_plugin(
            channel_id, opcode, stream_id, payload
        )
        return web.json_response({"ok": True, "channel_id": channel_id, "size": len(payload)})

    async def handle_post_resize(request: web.Request) -> web.Response:
        if service.no_resize:
            return web.json_response(
                {"ok": False, "error": "resizing is not supported by this instance"},
                status=501,
            )
        body = await request.json()
        raw_w = int(body.get("width", 1280))
        raw_h = int(body.get("height", 800))
        # Clamp to reasonable even dimensions
        width = max(640, min(2560, raw_w - (raw_w % 2)))
        height = max(480, min(1600, raw_h - (raw_h % 2)))
        container = service.clipboard.wayland_container
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wlr-randr"):
            try:
                proc = await asyncio.create_subprocess_exec(
                    "wlr-randr",
                    "--output",
                    "HEADLESS-1",
                    "--custom-mode",
                    f"{width}x{height}",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception as exc:
                log.warning("local resize command failed: %s", exc)
        elif container:
            try:
                proc = await asyncio.create_subprocess_exec(
                    "docker",
                    "exec",
                    container,
                    "s6-setuidgid",
                    "abc",
                    "env",
                    "XDG_RUNTIME_DIR=/config/.XDG",
                    "WAYLAND_DISPLAY=wayland-0",
                    "wlr-randr",
                    "--output",
                    "HEADLESS-1",
                    "--custom-mode",
                    f"{width}x{height}",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception as exc:
                log.warning("resize command failed: %s", exc)
        return web.json_response({"ok": True, "width": width, "height": height})

    async def handle_websockify(request: web.Request) -> web.WebSocketResponse:
        if service.rfb_backend == "tcp" and service.active_ws:
            for old_ws in list(service.active_ws):
                await old_ws.close()
            await asyncio.sleep(0.05)

        ws = web.WebSocketResponse(
            protocols=("binary",),
            max_msg_size=16 * 1024 * 1024,
        )
        await ws.prepare(request)
        service.active_ws.add(ws)
        service.record_event("ws_connect", remote=request.remote or "unknown")
        async def send_rfb_to_ws(data: bytes) -> None:
            if not ws.closed:
                await ws.send_bytes(data)

        if service.rfb_backend == "tcp" and service.vnc_target:
            host, port = parse_host_port(service.vnc_target)
            rfb_session: SyntheticRfbSession | TcpRfbSession = TcpRfbSession(
                host, port, send_rfb_to_ws, password=service._vnc_password
            )
        else:
            rfb_session = SyntheticRfbSession(
                send_rfb_to_ws, status=service.desktop_status
            )

        try:
            await rfb_session.start()
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    raw = bytes(msg.data)
                    if is_extension_frame(raw):
                        await service.route_extension_frame(raw)
                    else:
                        await rfb_session.feed_client_bytes(raw)
                elif msg.type == WSMsgType.ERROR:
                    break
        except RfbHandshakeError as exc:
            log.error("upstream VNC authentication failed: %s", exc)
            service.record_event("upstream_auth_failed", reason=str(exc))
            await ws.close(code=1011, message=b"VNC handshake failed")
        finally:
            await rfb_session.close()
            service.active_ws.discard(ws)
            service.record_event("ws_disconnect")

        return ws

    app.router.add_get("/", handle_index)
    app.router.add_get("/websockify", handle_websockify)
    app.router.add_get("/api/state", handle_state)
    app.router.add_post("/api/clipboard", handle_post_clipboard)
    app.router.add_get("/api/staging/{filename}", handle_get_staged_file)
    app.router.add_post("/api/plugin-send", handle_post_plugin_send)
    app.router.add_post("/api/resize", handle_post_resize)
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    app.router.add_static("/static", STATIC_DIR, show_index=False)
    return app


async def run_server(args: Any) -> None:
    service = VncProxyService(
        api_token=args.api_token or "",
        staging_dir=args.staging_dir,
        rfb_backend=args.rfb_backend,
        vnc_target=args.vnc_target,
        plugin_sock=args.plugin_sock,
        max_upload_bytes=args.max_upload_bytes,
        wayland_container=getattr(args, "wayland_container", ""),
        no_auth=getattr(args, "no_auth", False),
        vnc_password=getattr(args, "vnc_password", None) or "",
        no_resize=getattr(args, "no_resize", False),
    )
    app = create_app(service)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host=args.host, port=args.port)
    await site.start()
    log.info(
        "vncpxy listening on http://%s:%d (rfb_backend=%s, staging_dir=%s)",
        args.host,
        args.port,
        args.rfb_backend,
        args.staging_dir,
    )
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
