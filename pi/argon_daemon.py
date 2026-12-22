#!/usr/bin/env python3
"""Lightweight Argon ONE (V1/V2/M.2) power button & fan daemon for Raspberry Pi 4B.

- Short press (when off): handled in hardware by Argon MCU (powers Pi ON).
- Double-tap (~20-35 ms pulse on BCM 4): clean reboot.
- Hold ~3 seconds (>=40 ms pulse on BCM 4): clean shutdown (+ I2C 0xff cut via shutdown hook).
- Fan curve: adjusts case fan speed over I2C bus 1 addr 0x1a from CPU temp.
- Safe no-op: exits cleanly (code 0) if no Argon ONE MCU is detected on I2C 0x1a.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
import time
from pathlib import Path

logger = logging.getLogger("fpvfeed-argon")

I2C_BUS = "1"
ARGON_ADDR = "0x1a"
SHUTDOWN_GPIO = 4  # BCM pin 4 (physical pin 7)
THERMAL_PATH = Path("/sys/class/thermal/thermal_zone0/temp")


def _i2c_present() -> bool:
    try:
        res = subprocess.run(
            ["i2cget", "-y", I2C_BUS, ARGON_ADDR],
            capture_output=True,
            timeout=2,
            check=False,
        )
        return res.returncode == 0
    except Exception:
        return False


def _set_fan_speed(speed_pct: int) -> None:
    speed = max(0, min(100, int(speed_pct)))
    try:
        subprocess.run(
            ["i2cset", "-y", I2C_BUS, ARGON_ADDR, f"0x{speed:02x}"],
            capture_output=True,
            timeout=2,
            check=False,
        )
    except Exception as exc:
        logger.debug("Failed to set Argon fan speed: %s", exc)


def _read_cpu_temp_c() -> float | None:
    try:
        return int(THERMAL_PATH.read_text(encoding="utf-8").strip()) / 1000.0
    except Exception:
        return None


def _target_fan_speed(temp_c: float) -> int:
    if temp_c >= 65.0:
        return 100
    if temp_c >= 60.0:
        return 55
    if temp_c >= 55.0:
        return 25
    return 0


def _fan_loop(stop_event: threading.Event) -> None:
    last_speed = -1
    while not stop_event.is_set():
        temp = _read_cpu_temp_c()
        if temp is not None:
            speed = _target_fan_speed(temp)
            if speed != last_speed:
                logger.info("CPU %.1f°C -> Argon fan %d%%", temp, speed)
                _set_fan_speed(speed)
                last_speed = speed
        stop_event.wait(15.0)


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


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    if not Path(f"/dev/i2c-{I2C_BUS}").exists():
        logger.info("I2C bus /dev/i2c-%s not found; Argon ONE daemon exiting.", I2C_BUS)
        return 0

    if not _i2c_present():
        logger.info("No Argon ONE MCU detected at I2C bus %s addr %s; exiting.", I2C_BUS, ARGON_ADDR)
        return 0

    logger.info("Argon ONE MCU detected at %s; starting power button & fan daemon.", ARGON_ADDR)
    stop_event = threading.Event()
    fan_thread = threading.Thread(target=_fan_loop, args=(stop_event,), daemon=True)
    fan_thread.start()

    try:
        try:
            _button_loop_gpiod(stop_event)
        except ImportError:
            logger.warning("python3-gpiod unavailable; using gpioget polling fallback.")
            _button_loop_cli_fallback(stop_event)
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        fan_thread.join(timeout=1.0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
