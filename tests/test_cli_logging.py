"""Tests for vncpxy CLI layered configuration and structlog dual-mode logging."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest
import structlog

from vncpxy.cli import parse_args
from vncpxy.logging import resolve_log_mode, setup_logging


def test_logging_console_and_printf_expansion(capsys: pytest.CaptureFixture[str]) -> None:
    setup_logging(log_format="console", log_level="DEBUG")
    log = structlog.get_logger("vncpxy.test")

    log.debug("debug %s %d", "msg", 1)
    log.info("loaded %s in %d ms", "config.toml", 42, extra_key="val")
    logging.getLogger("thirdparty").warning("plain %s %d", "record", 7)
    try:
        raise ValueError("boom_console")
    except ValueError:
        log.exception("request %s failed", "abc")

    err = capsys.readouterr().err
    lines = [line for line in err.splitlines() if line.strip()]
    assert any("D\x1b[0m debug msg 1" in line for line in lines)
    assert any("I\x1b[0m loaded config.toml in 42 ms" in line and "extra_key=val" in line for line in lines)
    assert any("W\x1b[0m plain record 7" in line for line in lines)
    assert any("E\x1b[0m request abc failed" in line for line in lines)
    assert "ValueError: boom_console" in err
    assert "%s" not in err
    assert "%d" not in err


def test_logging_jsonl_and_printf_expansion(capsys: pytest.CaptureFixture[str]) -> None:
    setup_logging(log_format="jsonl", log_level="DEBUG")
    log = structlog.get_logger("vncpxy.test")

    log.info("loaded %s in %d ms", "config.toml", 42, usage_pct=93)
    logging.getLogger("thirdparty").warning("plain %s", "record")
    try:
        raise RuntimeError("boom_json")
    except RuntimeError:
        log.exception("failed %s", "op")

    err = capsys.readouterr().err
    records = [json.loads(line) for line in err.splitlines() if line.strip()]
    assert len(records) == 3

    assert records[0]["event"] == "loaded config.toml in 42 ms"
    assert records[0]["usage_pct"] == 93
    assert records[0]["level"] == "info"
    assert "timestamp" in records[0]
    assert "\x1b[" not in err

    assert records[1]["event"] == "plain record"
    assert records[1]["level"] == "warning"

    assert records[2]["event"] == "failed op"
    assert "RuntimeError: boom_json" in records[2]["exception"]


def test_resolve_log_mode_auto_and_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    assert resolve_log_mode("json") == "jsonl"
    assert resolve_log_mode("jsonl") == "jsonl"
    assert resolve_log_mode("console") == "console"
    # Under pytest non-TTY or NO_COLOR, auto resolves to jsonl
    monkeypatch.setenv("NO_COLOR", "1")
    assert resolve_log_mode("auto") == "jsonl"


def test_cli_requires_api_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VNCPXY_API_TOKEN", raising=False)
    empty_cfg = tmp_path / "empty.toml"
    with pytest.raises(SystemExit) as exc_info:
        parse_args(argv=[], default_config_files=[str(empty_cfg)])
    assert exc_info.value.code != 0


def test_cli_precedence_config_env_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        '[vncpxy]\nport = 9001\napi-token = "from-config"\nhost = "127.0.0.2"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("VNCPXY_PORT", raising=False)
    monkeypatch.delenv("VNCPXY_API_TOKEN", raising=False)
    monkeypatch.delenv("VNCPXY_HOST", raising=False)

    # 1. Config file alone
    args1 = parse_args(argv=[], default_config_files=[str(cfg_file)])
    assert args1.port == 9001
    assert args1.api_token == "from-config"
    assert args1.host == "127.0.0.2"

    # 2. Environment variable overrides config file
    monkeypatch.setenv("VNCPXY_PORT", "9002")
    monkeypatch.setenv("VNCPXY_API_TOKEN", "from-env")
    args2 = parse_args(argv=[], default_config_files=[str(cfg_file)])
    assert args2.port == 9002
    assert args2.api_token == "from-env"

    # 3. CLI flag overrides environment variable and config file
    args3 = parse_args(
        argv=["--port", "9003", "--api-token", "from-cli"],
        default_config_files=[str(cfg_file)],
    )
    assert args3.port == 9003
    assert args3.api_token == "from-cli"


def test_cli_subprocess_jsonl_pipe() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "vncpxy.cli",
            "--api-token",
            "test-secret",
            "--port",
            "9123",
            "--print-config",
        ],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "NO_COLOR": "1"},
    )
    cfg = json.loads(proc.stdout.strip())
    assert cfg["port"] == 9123
    log_line = json.loads(proc.stderr.strip().splitlines()[0])
    assert log_line["event"] == "configured vncpxy on 127.0.0.1:9123"
    assert log_line["level"] == "info"
