"""structlog-based logging: compact colored console on PTYs, JSON Lines elsewhere."""

import logging
import os
import sys
from datetime import datetime

import structlog

_RESET = "\x1b[0m"
_DIM = "\x1b[2m"

# level name (from add_log_level) -> (single char, ANSI color)
_LEVEL_STYLES = {
    "debug": ("D", "\x1b[36m"),      # cyan
    "info": ("I", "\x1b[32m"),       # green
    "warning": ("W", "\x1b[33m"),    # yellow
    "error": ("E", "\x1b[31m"),      # red
    "critical": ("C", "\x1b[1;91m"), # bold bright red
}


def resolve_log_mode(log_format: str) -> str:
    """Resolve --log-format into 'console' or 'jsonl'."""
    if log_format == "json":
        return "jsonl"
    if log_format in ("console", "jsonl"):
        return log_format
    # auto: console only on a color-capable PTY outside Docker
    stream = sys.stderr
    if (
        hasattr(stream, "isatty")
        and stream.isatty()
        and os.environ.get("TERM", "") not in ("", "dumb")
        and "NO_COLOR" not in os.environ
        and not os.path.exists("/.dockerenv")
    ):
        return "console"
    return "jsonl"


def _console_timestamper(logger, method_name, event_dict):
    now = datetime.now()
    event_dict["timestamp"] = f"{now:%H:%M:%S}.{now.microsecond // 1000:03d}"
    return event_dict


def _render_console(logger, method_name, event_dict) -> str:
    ts = event_dict.pop("timestamp", "")
    level = event_dict.pop("level", method_name)
    event = str(event_dict.pop("event", ""))
    exception = event_dict.pop("exception", None)
    char, color = _LEVEL_STYLES.get(level, (level[:1].upper(), ""))
    line = f"{_DIM}[{ts}]{_RESET} {color}{char}{_RESET} {event}"
    if event_dict:  # remaining keys are user-bound extras
        extras = " ".join(f"{k}={v}" for k, v in event_dict.items())
        line += f" {_DIM}{extras}{_RESET}"
    if exception:
        line += "\n" + exception
    return line


def setup_logging(log_format: str = "auto", log_level: str = "INFO") -> None:
    """Configure structlog + stdlib logging. Call once, first thing in main()."""
    mode = resolve_log_mode(log_format)

    if mode == "console":
        shared_processors = [
            structlog.stdlib.add_log_level,
            structlog.stdlib.PositionalArgumentsFormatter(),
            _console_timestamper,
        ]
        renderer = _render_console
    else:
        shared_processors = [
            structlog.stdlib.add_log_level,
            structlog.stdlib.add_logger_name,
            structlog.stdlib.PositionalArgumentsFormatter(),
            structlog.processors.TimeStamper(fmt="iso", utc=True),
        ]
        renderer = structlog.processors.JSONRenderer()

    structlog.reset_defaults()
    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        # foreign_pre_chain formats records from plain `logging` (third-party
        # libraries) with the same processors as structlog's own entries.
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            renderer,
        ],
    )

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(formatter)
    root = logging.getLogger()
    # Replace any existing handlers so a late logging.basicConfig() in some
    # library is a no-op and nothing bypasses our formatter.
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(log_level.upper())
