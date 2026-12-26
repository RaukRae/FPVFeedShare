"""Status and test of the Argon ONE case fan, which pi/argon_daemon.py controls."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

# Must match pi/argon_daemon.py.
STATUS_FILE = Path("/run/fpvfeed-argon.json")
TEST_REQUEST_FILE = Path("/run/fpvfeed-argon-test")

# The daemon reports at least every 30 seconds.
STALE_AFTER_S = 90.0

MESSAGES = {
    "no_i2c": "The Pi's connection to the case (I2C) is off. Reboot the Pi to turn it on.",
    "no_case": (
        "The case is not answering. Shut down the Pi, unplug its power for 10 seconds and start it again. "
        "If that doesn't help, check that the Pi is seated firmly in the case."
    ),
    "starting": "Looking for the case fan.",
    "not_running": "The fan service is not running. Reboot the Pi to start it.",
}


def fan_status() -> dict[str, Any]:
    state, speed, temp = "not_running", 0, None
    try:
        raw = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
        if 0 <= time.monotonic() - float(raw["updated"]) <= STALE_AFTER_S:
            state, speed, temp = str(raw["state"]), int(raw["speed"]), raw["temp_c"]
    except (OSError, ValueError, KeyError, TypeError):
        pass

    if state == "ok":
        message = f"Running at {speed}%." if speed else "Connected. Off because the Pi is cool, starts at 50 °C."
    else:
        message = MESSAGES.get(state, MESSAGES["starting"])
    return {"state": state, "speed": speed, "temp_c": temp, "message": message}


def request_test() -> None:
    TEST_REQUEST_FILE.touch()
