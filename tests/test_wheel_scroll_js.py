"""Browser wheel handling, exercised through Node.js."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).parent
CLIENT_JS = TESTS_DIR.parent / "src/vncpxy/static/rfb_client.js"
NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_wheel_scroll_forwarding() -> None:
    result = subprocess.run(
        [NODE, str(TESTS_DIR / "wheel_scroll.test.js"), str(CLIENT_JS)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
