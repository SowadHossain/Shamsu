"""Start-up must not pay for features the project does not use."""

from __future__ import annotations

import subprocess
import sys


def test_starting_does_not_import_the_mcp_package():
    """It took about a third of start-up, with no MCP server configured."""
    result = subprocess.run(
        [sys.executable, "-c", "import sys, shamsu.cli.repl; print('mcp' in sys.modules)"],
        capture_output=True, text=True, timeout=240, check=True,
    )

    assert result.stdout.strip().endswith("False")
