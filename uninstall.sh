#!/usr/bin/env bash
# Remove HP Z840 Fan Control. Fans are handed back to the BIOS first.
#
#   sudo ./uninstall.sh          remove the service and program, keep settings
#   sudo ./uninstall.sh --purge  also remove saved settings, BIOS snapshot and password
set -euo pipefail

APP_DIR=/opt/z840-fan
CONF_DIR=/etc/z840-fan
STATE_DIR=/var/lib/z840-fan
UNIT=/etc/systemd/system/z840-fan.service
PURGE=0
[ "${1:-}" = "--purge" ] && PURGE=1

[ "$(id -u)" -eq 0 ] || { echo "error: run as root (sudo ./uninstall.sh)" >&2; exit 1; }

if systemctl list-unit-files z840-fan.service >/dev/null 2>&1; then
  # Stopping runs ExecStopPost, which hands the fans back to the BIOS.
  systemctl disable --now z840-fan 2>/dev/null || true
fi
if [ -f "$APP_DIR/z840_fan.py" ]; then
  python3 -I "$APP_DIR/z840_fan.py" --map "$APP_DIR/z840-map.json" restore >/dev/null 2>&1 || true
fi

rm -f "$UNIT" /etc/modules-load.d/z840-fan.conf   # the sensor driver stays loaded until reboot (harmless)
systemctl daemon-reload
rm -rf "$APP_DIR"
echo "Removed the service and $APP_DIR. Fans are under BIOS control."

if [ "$PURGE" -eq 1 ]; then
  rm -rf "$STATE_DIR" "$CONF_DIR"
  echo "Removed $STATE_DIR and $CONF_DIR."
else
  echo "Kept $STATE_DIR (settings, BIOS snapshot) and $CONF_DIR (password). Use --purge to remove them."
fi
