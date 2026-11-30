"""CLI entry point and layered configuration for vncpxy."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from pathlib import Path
from typing import Sequence

import configargparse
import structlog

from vncpxy.logging import setup_logging

PKG_NAME = "vncpxy"
ENV_PREFIX = "VNCPXY_"


def default_staging_dir() -> str:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir and os.path.isdir(runtime_dir):
        return os.path.join(runtime_dir, "vnc-drop")
    return os.path.join(tempfile.gettempdir(), f"vnc-drop-{os.getuid()}")


def build_parser(
    default_config_files: Sequence[str] | None = None,
) -> configargparse.ArgumentParser:
    cfg_files = (
        list(default_config_files)
        if default_config_files is not None
        else [f"~/.config/{PKG_NAME}/config.toml"]
    )
    parser = configargparse.ArgumentParser(
        prog=PKG_NAME,
        description="noVNC custom RFB extension proxy and verification workbench",
        default_config_files=cfg_files,
        config_file_parser_class=configargparse.TomlConfigParser(sections=[PKG_NAME]),
    )
    parser.add_argument(
        "-c",
        "--config",
        is_config_file=True,
        env_var=f"{ENV_PREFIX}CONFIG",
        help="path to an alternate config file",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        env_var=f"{ENV_PREFIX}VERBOSE",
        help="enable verbose output",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        env_var=f"{ENV_PREFIX}HOST",
        help="IP address to bind the server to (default: %(default)s)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8795,
        env_var=f"{ENV_PREFIX}PORT",
        help="port to bind the server to (default: %(default)s)",
    )
    parser.add_argument(
        "--api-token",
        env_var=f"{ENV_PREFIX}API_TOKEN",
        help="bearer token required to access the API and workbench (required to serve)",
    )
    parser.add_argument(
        "--no-auth",
        action="store_true",
        env_var=f"{ENV_PREFIX}NO_AUTH",
        help="disable bearer token authentication (for trusted localhost/container use)",
    )
    parser.add_argument(
        "--no-resize",
        action="store_true",
        env_var=f"{ENV_PREFIX}NO_RESIZE",
        help="answer resize requests with 'not supported' (for guests with a fixed desktop size)",
    )
    parser.add_argument(
        "--staging-dir",
        default=default_staging_dir(),
        env_var=f"{ENV_PREFIX}STAGING_DIR",
        help="directory where dropped files are staged (default: %(default)s)",
    )
    parser.add_argument(
        "--vnc-target",
        default="",
        env_var=f"{ENV_PREFIX}VNC_TARGET",
        help="upstream TCP VNC server host:port (when set, enables tcp RFB proxy mode)",
    )
    parser.add_argument(
        "--vnc-password",
        default="",
        env_var=f"{ENV_PREFIX}VNC_PASSWORD",
        help="password for an upstream VNC server that requires VNC authentication "
        "(tcp backend; prefer the environment variable so it stays out of process lists)",
    )
    parser.add_argument(
        "--rfb-backend",
        choices=["synthetic", "tcp"],
        default="synthetic",
        env_var=f"{ENV_PREFIX}RFB_BACKEND",
        help="RFB backend mode: synthetic built-in display or upstream tcp VNC server (default: %(default)s)",
    )
    parser.add_argument(
        "--wayland-container",
        default="",
        env_var=f"{ENV_PREFIX}WAYLAND_CONTAINER",
        help="Docker container name running Wayland compositor + container-wl-copy (default: %(default)s)",
    )
    parser.add_argument(
        "--plugin-sock",
        default="",
        env_var=f"{ENV_PREFIX}PLUGIN_SOCK",
        help="Unix domain socket path for external companion plugins (default: <staging-dir>/broker.sock)",
    )
    parser.add_argument(
        "--max-upload-bytes",
        type=int,
        default=512 * 1024 * 1024,
        env_var=f"{ENV_PREFIX}MAX_UPLOAD_BYTES",
        help="maximum allowed size in bytes per file transfer stream (default: %(default)s)",
    )
    parser.add_argument(
        "--log-format",
        choices=["auto", "console", "jsonl", "json"],
        default="auto",
        env_var=f"{ENV_PREFIX}LOG_FORMAT",
        help="log output format; json is an alias of jsonl (default: %(default)s)",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        env_var=f"{ENV_PREFIX}LOG_LEVEL",
        help="minimum log level (default: %(default)s)",
    )
    parser.add_argument(
        "--print-config",
        action="store_true",
        env_var=f"{ENV_PREFIX}PRINT_CONFIG",
        help="print resolved configuration as JSON and exit (still requires --api-token)",
    )
    return parser


def parse_args(
    argv: Sequence[str] | None = None,
    default_config_files: Sequence[str] | None = None,
) -> configargparse.Namespace:
    parser = build_parser(default_config_files=default_config_files)
    args = parser.parse_args(args=argv)
    effective_level = "DEBUG" if args.verbose else args.log_level
    setup_logging(args.log_format, effective_level)
    if not args.api_token and not getattr(args, "no_auth", False):
        parser.error(
            "an API token is required: set --api-token, "
            f"{ENV_PREFIX}API_TOKEN, or api-token in the config file"
        )
    if not args.plugin_sock:
        args.plugin_sock = str(Path(args.staging_dir) / "broker.sock")
    if args.vnc_target and args.rfb_backend == "synthetic":
        args.rfb_backend = "tcp"
    return args


def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv=argv)
    log = structlog.get_logger()
    log.info(
        "configured %s on %s:%d",
        PKG_NAME,
        args.host,
        args.port,
        rfb_backend=args.rfb_backend,
        staging_dir=args.staging_dir,
    )
    if args.print_config:
        print(
            json.dumps(
                {
                    "host": args.host,
                    "port": args.port,
                    "rfb_backend": args.rfb_backend,
                    "vnc_target": args.vnc_target,
                    "vnc_password_set": bool(args.vnc_password),
                    "staging_dir": args.staging_dir,
                    "plugin_sock": args.plugin_sock,
                    "max_upload_bytes": args.max_upload_bytes,
                    "log_format": args.log_format,
                    "log_level": args.log_level,
                    "verbose": args.verbose,
                }
            )
        )
        return

    from vncpxy.server import run_server

    asyncio.run(run_server(args))


if __name__ == "__main__":
    main()
