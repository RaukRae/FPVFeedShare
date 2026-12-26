"""Checks that the guard in conftest.py really blocks host commands."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest


def test_host_commands_are_blocked():
    # Harmless command on purpose: if the guard breaks, nothing bad happens.
    harmless = [sys.executable, "-c", "pass"]
    with pytest.raises(RuntimeError, match="must not run host commands"):
        subprocess.run(harmless, check=False)
    with pytest.raises(RuntimeError, match="must not run host commands"):
        subprocess.Popen(harmless)
    with pytest.raises(RuntimeError, match="must not run host commands"):
        os.system("exit 0")
