"""Upstream VNC password authentication: DES response, configuration, and handshake termination."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest
from aiohttp import ClientSession, WSMsgType

from test_proxy_server import _start_test_server
from vncpxy.cli import main, parse_args
from vncpxy.protocol import (
    CHANNEL_CLIPBOARD,
    OP_INIT,
    encode_clipboard_payload,
    pack_extension_frame,
)
from vncpxy.rfb_backend import vnc_auth_response

PASSWORD = "s3cretpw"
CHALLENGE = bytes(range(16))
VERSION = b"RFB 003.008\n"


def _reverse_bits(data: bytes) -> bytes:
    return bytes(int(f"{b:08b}"[::-1], 2) for b in data)


def test_response_matches_textbook_des_vector() -> None:
    # Textbook DES: key 133457799BBCDFF1, plain 0123456789ABCDEF -> 85E813540F0AB405.
    # VNC mirrors the bits of every password byte to form the DES key.
    password = _reverse_bits(bytes.fromhex("133457799BBCDFF1"))
    challenge = bytes.fromhex("0123456789ABCDEF") * 2
    assert vnc_auth_response(password, challenge) == bytes.fromhex("85E813540F0AB405") * 2


def test_password_is_padded_and_truncated_to_eight_bytes() -> None:
    assert vnc_auth_response("abc", CHALLENGE) == vnc_auth_response(
        b"abc\x00\x00\x00\x00\x00", CHALLENGE
    )
    assert vnc_auth_response("abcdefgh-ignored", CHALLENGE) == vnc_auth_response(
        "abcdefgh", CHALLENGE
    )
    assert vnc_auth_response("abcdefgh", CHALLENGE) != vnc_auth_response("abc", CHALLENGE)


def test_vnc_password_precedence_cli_env_config(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text('[vncpxy]\nvnc-password = "from-cfg"\napi-token = "t"\n')
    files = [str(cfg)]
    monkeypatch.delenv("VNCPXY_VNC_PASSWORD", raising=False)
    assert parse_args([], default_config_files=files).vnc_password == "from-cfg"
    monkeypatch.setenv("VNCPXY_VNC_PASSWORD", "from-env")
    assert parse_args([], default_config_files=files).vnc_password == "from-env"
    args = parse_args(["--vnc-password", "from-cli"], default_config_files=files)
    assert args.vnc_password == "from-cli"


def test_print_config_never_shows_the_password(monkeypatch, capsys) -> None:
    monkeypatch.setenv("VNCPXY_VNC_PASSWORD", PASSWORD)
    main(["--api-token", "t", "--print-config", "--verbose"])
    captured = capsys.readouterr()
    assert PASSWORD not in captured.out + captured.err
    assert json.loads(captured.out)["vnc_password_set"] is True


class FakeVncServer:
    """Minimal RFB 3.8 server demanding VNC auth; can dribble bytes one at a time."""

    def __init__(self, *, security: bytes = b"\x01\x02", dribble: bool = False) -> None:
        self.security = security
        self.dribble = dribble
        self.after_auth = bytearray()
        self.got_client_init = asyncio.Event()

    async def _write(self, writer: asyncio.StreamWriter, data: bytes) -> None:
        pieces = [data[i : i + 1] for i in range(len(data))] if self.dribble else [data]
        for piece in pieces:
            writer.write(piece)
            await writer.drain()
            if self.dribble:
                await asyncio.sleep(0.002)

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await self._write(writer, VERSION)
            await reader.readexactly(12)
            await self._write(writer, self.security)
            if await reader.readexactly(1) != b"\x02":
                return
            await self._write(writer, CHALLENGE)
            if await reader.readexactly(16) != vnc_auth_response(PASSWORD, CHALLENGE):
                await self._write(writer, b"\x00\x00\x00\x01\x00\x00\x00\x02no")
                return
            await self._write(writer, b"\x00\x00\x00\x00")
            self.after_auth += await reader.readexactly(1)
            self.got_client_init.set()
            await self._write(writer, b"SERVER-INIT")
            while chunk := await reader.read(1024):
                self.after_auth += chunk
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


async def _proxy_to(tmp_path: Path, fake: FakeVncServer, password: str):
    upstream = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
    port = upstream.sockets[0].getsockname()[1]
    runner, base_url, svc = await _start_test_server(
        tmp_path,
        api_token="tok",
        rfb_backend="tcp",
        vnc_target=f"127.0.0.1:{port}",
        vnc_password=password,
    )
    ws_url = base_url.replace("http://", "ws://") + "/websockify?token=tok"
    return upstream, runner, base_url, ws_url, svc


async def _recv(ws) -> bytes:
    return await asyncio.wait_for(ws.receive_bytes(), timeout=3.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("dribble", [False, True], ids=["whole", "split-reads"])
async def test_proxy_authenticates_upstream_and_offers_none(
    tmp_path: Path, dribble: bool, capsys
) -> None:
    fake = FakeVncServer(dribble=dribble)
    upstream, runner, base_url, ws_url, svc = await _proxy_to(tmp_path, fake, PASSWORD)
    try:
        async with ClientSession() as session:
            async with session.ws_connect(ws_url) as ws:
                assert await _recv(ws) == VERSION
                await ws.send_bytes(VERSION)
                assert await _recv(ws) == b"\x01\x01"
                await ws.send_bytes(b"\x01")
                assert await _recv(ws) == b"\x00\x00\x00\x00"
                await ws.send_bytes(
                    pack_extension_frame(
                        CHANNEL_CLIPBOARD,
                        OP_INIT,
                        1,
                        encode_clipboard_payload("text/plain", "kept"),
                    )
                )
                await ws.send_bytes(b"\x01")  # ClientInit reaches upstream
                received = bytearray()
                while len(received) < len(b"SERVER-INIT"):
                    received += await _recv(ws)
                assert bytes(received) == b"SERVER-INIT"
                assert bytes(fake.after_auth) == b"\x01"
                assert svc.clipboard.current.data == b"kept"
            async with session.get(f"{base_url}/api/state?token=tok") as resp:
                assert PASSWORD not in await resp.text()
        captured = capsys.readouterr()
        assert PASSWORD not in captured.out + captured.err
    finally:
        await runner.cleanup()
        upstream.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("password", "security", "reason"),
    [
        ("wrongpw", b"\x01\x02", "rejected"),
        (PASSWORD, b"\x01\x01", "does not offer VNC password"),
    ],
    ids=["wrong-password", "no-vnc-auth-type"],
)
async def test_failed_upstream_auth_closes_without_success(
    tmp_path: Path, password: str, security: bytes, reason: str, capsys
) -> None:
    fake = FakeVncServer(security=security)
    upstream, runner, _, ws_url, svc = await _proxy_to(tmp_path, fake, password)
    try:
        async with ClientSession() as session:
            async with session.ws_connect(ws_url) as ws:
                msg = await asyncio.wait_for(ws.receive(), timeout=3.0)
                assert msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED)
        events = [e for e in svc.protocol_events if e["kind"] == "upstream_auth_failed"]
        assert events and reason in str(events[0]["reason"])
        assert password not in json.dumps(list(svc.protocol_events))
        captured = capsys.readouterr()
        assert reason in captured.out + captured.err  # the reason is logged ...
        assert password not in captured.out + captured.err  # ... without the secret
        assert not fake.got_client_init.is_set()
    finally:
        await runner.cleanup()
        upstream.close()


def test_server_imports_without_any_des_library() -> None:
    # The Firefox image mounts this source but ships no pycryptodome.
    code = (
        "import sys\n"
        "sys.modules['Crypto'] = sys.modules['Cryptodome'] = None\n"
        "import vncpxy.server\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)
