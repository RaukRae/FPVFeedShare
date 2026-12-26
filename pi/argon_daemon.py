#!/usr/bin/env python3
"""Lightweight Argon ONE (V1/V2/M.2) power button & fan daemon for Raspberry Pi 4B.

- Short press (when off): handled in hardware by Argon MCU (powers Pi ON).
- Double-tap (~20-35 ms pulse on BCM 4): clean reboot.
- Hold ~3 seconds (>=40 ms pulse on BCM 4): clean shutdown (+ I2C 0xff cut via shutdown hook).
- Fan curve: adjusts case fan speed over I2C bus 1 addr 0x1a from CPU temp.
- The fan runs at full speed for a few seconds at start, so a working fan can be seen and heard.
- Keeps looking for the case if it doesn't answer, and ignores the button until it does.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

logger = logging.getLogger("fpvfeed-argon")

I2C_DEVICE = Path("/dev/i2c-1")
I2C_SLAVE = 0x0703  # ioctl request from linux/i2c-dev.h
ARGON_ADDR = 0x1A
SHUTDOWN_GPIO = 4  # BCM pin 4 (physical pin 7)
THERMAL_PATH = Path("/sys/class/thermal/thermal_zone0/temp")

BOOT_CONFIGS = (Path("/boot/firmware/config.txt"), Path("/boot/config.txt"))
CONFIG_MARKER = "# FPVFeedShare: I2C for the Argon ONE fan"
MODULES_FILE = Path("/etc/modules-load.d/fpvfeed-i2c.conf")
BOOT_LINK = Path("/etc/systemd/system/multi-user.target.wants/fpvfeed-argon.service")

# Shared with src/case_fan.py, which shows the status and requests tests.
STATUS_FILE = Path("/run/fpvfeed-argon.json")
TEST_REQUEST_FILE = Path("/run/fpvfeed-argon-test")

# (CPU temperature in C, fan speed in %), hottest first.
FAN_CURVE = ((65.0, 100), (60.0, 55), (50.0, 30))
HYSTERESIS_C = 4.0
START_BURST_S = 3.0
SPIN_UP_S = 1.0
TEST_S = 5.0
CHECK_S = 5.0
RETRY_S = 30.0


def _write_fan(speed_pct: int) -> bool:
    """Send one speed byte (0-100) to the case. False when nothing answers.

    The case is never read: reading can stop the fan or make the controller drop off the bus.
    Talking to the bus directly also means i2c-tools doesn't have to be installed.
    """
    import fcntl  # Linux only

    speed = max(0, min(100, int(speed_pct)))
    try:
        fd = os.open(I2C_DEVICE, os.O_RDWR)
        try:
            fcntl.ioctl(fd, I2C_SLAVE, ARGON_ADDR)
            os.write(fd, bytes([speed]))
        finally:
            os.close(fd)
        return True
    except OSError as exc:
        logger.debug("Fan write failed: %s", exc)
        return False


def _run_quiet(*cmd: str) -> None:
    try:
        subprocess.run(cmd, capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("%s failed: %s", cmd[0], exc)


def _enable_i2c() -> bool:
    """Turn the I2C bus on, now if possible and in any case for the next boot."""
    if I2C_DEVICE.exists():
        return True
    _run_quiet("dtparam", "i2c_arm=on")
    _run_quiet("modprobe", "i2c-dev")
    try:
        MODULES_FILE.write_text("i2c-dev\n", encoding="utf-8")
        config = next((c for c in BOOT_CONFIGS if c.is_file()), None)
        if config and CONFIG_MARKER not in config.read_text(encoding="utf-8", errors="replace"):
            # [all] makes the line count even if the file ends in a section for another Pi model.
            with config.open("a", encoding="utf-8") as fh:
                fh.write(f"\n{CONFIG_MARKER}\n[all]\ndtparam=i2c_arm=on\n")
                fh.flush()
                os.fsync(fh.fileno())
            logger.info("Enabled I2C in %s", config)
    except OSError as exc:
        logger.warning("Could not enable I2C for the next boot: %s", exc)
    for _ in range(10):
        if I2C_DEVICE.exists():
            return True
        time.sleep(0.2)
    return False


def _ensure_enabled_at_boot() -> None:
    """In-place updates start this service but don't enable it, so older installs need this."""
    if not BOOT_LINK.exists():
        _run_quiet("systemctl", "enable", "fpvfeed-argon.service")


def _read_cpu_temp_c() -> float | None:
    try:
        return int(THERMAL_PATH.read_text(encoding="utf-8").strip()) / 1000.0
    except Exception:
        return None


def _target_fan_speed(temp_c: float, current: int = 0) -> int:
    """Fan speed for a temperature. Slows down only once it is HYSTERESIS_C below a step."""
    for threshold, speed in FAN_CURVE:
        if temp_c >= threshold or (current >= speed and temp_c > threshold - HYSTERESIS_C):
            return speed
    return 0


class FanController:
    """Finds the case, follows the CPU temperature and reports to the admin page."""

    def __init__(self) -> None:
        self.state = "starting"
        self.speed = 0
        self.temp: float | None = None
        self._next_check = 0.0

    def _publish(self) -> None:
        status = {
            "state": self.state,
            "speed": self.speed,
            "temp_c": self.temp,
            "updated": time.monotonic(),  # The Pi has no clock battery, so wall time can jump.
        }
        try:
            tmp = STATUS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(status), encoding="utf-8")
            tmp.replace(STATUS_FILE)
        except OSError as exc:
            logger.debug("Could not write fan status: %s", exc)

    def _set_state(self, state: str) -> None:
        if state != self.state:
            logger.info("Fan state: %s", state)
        self.state = state

    def _burst(self, seconds: float) -> bool:
        """Full speed for a moment: proves the fan works, and gets a stopped fan turning."""
        if not _write_fan(100):
            return False
        self.speed = 100
        self._publish()
        time.sleep(seconds)
        return True

    def _connect(self) -> None:
        if not _enable_i2c():
            self._set_state("no_i2c")
        elif self._burst(START_BURST_S):
            self._set_state("ok")
        else:
            self._set_state("no_case")

    def _follow_temperature(self) -> None:
        self.temp = _read_cpu_temp_c()
        # Without a reading, moderate cooling is safer than none.
        target = 55 if self.temp is None else _target_fan_speed(self.temp, self.speed)
        if target != self.speed:
            logger.info("CPU %s C -> Argon fan %d%%", self.temp, target)
            if self.speed == 0 and target < 100:
                self._burst(SPIN_UP_S)
        # Sent every time, so a case that restarted gets its speed back.
        if _write_fan(target):
            self.speed = target
        else:
            self.speed = 0
            self._set_state("no_case")

    def step(self) -> None:
        """One pass of the main loop."""
        test_requested = TEST_REQUEST_FILE.exists()
        if test_requested:
            TEST_REQUEST_FILE.unlink(missing_ok=True)
        if not test_requested and time.monotonic() < self._next_check:
            return
        if self.state != "ok":
            self._connect()
        if self.state == "ok" and test_requested:
            logger.info("Fan test requested")
            self._burst(TEST_S)
        if self.state == "ok":
            self._follow_temperature()
        self._publish()
        self._next_check = time.monotonic() + (CHECK_S if self.state == "ok" else RETRY_S)


def _handle_pulse(pulse_ms: int) -> None:
    if 20 <= pulse_ms <= 35:
        logger.info("Argon button pulse %d ms -> rebooting", pulse_ms)
        subprocess.run(["systemctl", "reboot"], check=False)
    elif pulse_ms >= 40:
        logger.info("Argon button pulse %d ms -> shutting down", pulse_ms)
        subprocess.run(["systemctl", "poweroff"], check=False)
    else:
        logger.debug("Ignoring short Argon button glitch pulse: %d ms", pulse_ms)


def _button_loop_gpiod(stop_event: threading.Event) -> None:
    import gpiod  # type: ignore[import-not-found]

    # Support gpiod v2 API
    if hasattr(gpiod, "request_lines"):
        from gpiod.line import Bias, Direction, Edge, Value  # type: ignore[import-not-found]

        with gpiod.request_lines(
            "/dev/gpiochip0",
            consumer="fpvfeed-argon",
            config={
                SHUTDOWN_GPIO: gpiod.LineSettings(
                    direction=Direction.INPUT,
                    bias=Bias.PULL_DOWN,
                    edge_detection=Edge.RISING,
                )
            },
        ) as req:
            while not stop_event.is_set():
                if not req.wait_edge_events(timeout=1.0):
                    continue
                req.read_edge_events()
                start = time.monotonic()
                while not stop_event.is_set() and req.get_value(SHUTDOWN_GPIO) == Value.ACTIVE:
                    time.sleep(0.005)
                pulse_ms = int((time.monotonic() - start) * 1000)
                _handle_pulse(pulse_ms)
        return

    # Support gpiod v1 API (Debian Bookworm python3-gpiod)
    chip = gpiod.Chip("gpiochip0")
    line = chip.get_line(SHUTDOWN_GPIO)
    flags = getattr(gpiod, "LINE_REQ_FLAG_BIAS_PULL_DOWN", 0)
    line.request(consumer="fpvfeed-argon", type=gpiod.LINE_REQ_EV_RISING_EDGE, flags=flags)
    try:
        while not stop_event.is_set():
            if not line.event_wait(sec=1):
                continue
            line.event_read()
            start = time.monotonic()
            while not stop_event.is_set() and line.get_value() == 1:
                time.sleep(0.005)
            pulse_ms = int((time.monotonic() - start) * 1000)
            _handle_pulse(pulse_ms)
    finally:
        line.release()
        chip.close()


def _button_loop_cli_fallback(stop_event: threading.Event) -> None:
    """Fallback polling via gpioget if python3-gpiod isn't available."""
    while not stop_event.is_set():
        try:
            res = subprocess.run(
                ["gpioget", "gpiochip0", str(SHUTDOWN_GPIO)],
                capture_output=True,
                text=True,
                timeout=1,
                check=False,
            )
            if res.stdout.strip() == "1":
                start = time.monotonic()
                while not stop_event.is_set():
                    r2 = subprocess.run(
                        ["gpioget", "gpiochip0", str(SHUTDOWN_GPIO)],
                        capture_output=True,
                        text=True,
                        timeout=1,
                        check=False,
                    )
                    if r2.stdout.strip() != "1":
                        break
                    time.sleep(0.005)
                _handle_pulse(int((time.monotonic() - start) * 1000))
        except Exception:
            stop_event.wait(1.0)
            continue
        stop_event.wait(0.01)


def _button_loop() -> None:
    """Watch the power button. A failure here must never stop the fan."""
    stop_event = threading.Event()
    while True:
        try:
            try:
                _button_loop_gpiod(stop_event)
            except ImportError:
                logger.warning("python3-gpiod unavailable; using gpioget polling fallback.")
                _button_loop_cli_fallback(stop_event)
        except Exception as exc:
            logger.warning("Power button unavailable, retrying: %s", exc)
        time.sleep(RETRY_S)


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    _ensure_enabled_at_boot()
    fan = FanController()
    button_started = False
    try:
        while True:
            fan.step()
            if fan.state == "ok" and not button_started:
                # Without the case the button pin floats and could look like a press.
                threading.Thread(target=_button_loop, name="button", daemon=True).start()
                button_started = True
            time.sleep(1.0)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
