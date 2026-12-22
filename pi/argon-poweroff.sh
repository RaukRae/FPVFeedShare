#!/usr/bin/env bash
# Systemd shutdown hook installed to /lib/systemd/system-shutdown/fpvfeed-argon-poweroff.
# Tells the Argon ONE MCU (I2C 0x1a) to cut rail power once the Pi finishes halting.
set -eu

ACTION="${1:-}"
if [[ "$ACTION" == "halt" || "$ACTION" == "poweroff" ]]; then
  if command -v i2cset >/dev/null 2>&1 && [[ -e /dev/i2c-1 ]]; then
    i2cset -y 1 0x1a 0x00 >/dev/null 2>&1 || true
    i2cset -y 1 0x1a 0xff >/dev/null 2>&1 || true
  fi
fi
