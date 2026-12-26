"""Keep the test suite from ever running commands on the host machine.

The server can power off the Pi, reconfigure Wi-Fi and install updates. It starts some of
those commands from a background thread after a short delay, so a per-test mock may already
be undone when the command runs. The audit hook below stays active until the process exits.
"""

from __future__ import annotations

import shutil
import sys

import pytest

_BLOCKED_EVENTS = {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.startfile"}
_HOST_TOOLS = {"systemctl", "systemd-run", "nmcli", "iw"}


def _is_sandboxed_updater(event: str, args: tuple) -> bool:
    """test_apply_update.py runs the real updater, but only inside a scratch folder."""
    # Newer Pythons raise both events for one subprocess call; each carries env in its own place.
    env_index = {"subprocess.Popen": 3, "os.posix_spawn": 2}.get(event)
    env = args[env_index] if env_index is not None else None
    return bool(env and env.get("FPVFEED_UPDATE_ROOT"))


def _block_host_commands(event: str, args: tuple) -> None:
    if event in _BLOCKED_EVENTS and not _is_sandboxed_updater(event, args):
        raise RuntimeError(f"Tests must not run host commands: {event} {args[:2]!r}")


sys.addaudithook(_block_host_commands)


@pytest.fixture(autouse=True)
def hide_host_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every machine look like a non-Pi host, so results don't depend on installed tools."""
    real_which = shutil.which

    def fake_which(cmd, *args, **kwargs):
        return None if cmd in _HOST_TOOLS else real_which(cmd, *args, **kwargs)

    monkeypatch.setattr(shutil, "which", fake_which)
