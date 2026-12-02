#!/usr/bin/env bash
# Install (or upgrade) HP Z840 Fan Control as a systemd service.
#
#   sudo ./install.sh                  install / upgrade and start the service
#   sudo ./install.sh --set-password   also ask for a dashboard password
#   sudo ./install.sh --no-password    remove the dashboard password
#   sudo ./install.sh --port 9000      serve the dashboard on another port
#   sudo ./install.sh --force          skip the HP Z840 model check (other models are NOT supported)
set -euo pipefail

APP_DIR=/opt/z840-fan
CONF_DIR=/etc/z840-fan
UNIT=/etc/systemd/system/z840-fan.service
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT=8840
FORCE=0
PASSWORD_ACTION=keep

while [ $# -gt 0 ]; do
  case "$1" in
    --port) PORT="${2:?--port needs a number}"; shift 2 ;;
    --set-password) PASSWORD_ACTION=set; shift ;;
    --no-password) PASSWORD_ACTION=remove; shift ;;
    --force) FORCE=1; shift ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

die() { echo "error: $*" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || die "run as root (sudo ./install.sh)"
[[ "$PORT" =~ ^[0-9]+$ ]] && [ "$PORT" -ge 1 ] && [ "$PORT" -le 65535 ] || die "invalid port: $PORT"

model="$(cat /sys/class/dmi/id/product_name 2>/dev/null || echo unknown)"
if [[ "${model^^}" != *Z840* ]]; then
  [ "$FORCE" -eq 1 ] || die "this is not an HP Z840 ('$model'). Other models use different registers and are not supported."
  echo "warning: --force on '$model'. The register map is for the Z840 only." >&2
fi

command -v python3 >/dev/null || die "python3 not found"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 7) else 1)' || die "python 3.7 or newer is required"
command -v systemctl >/dev/null || die "systemd is required"
[ -e /dev/port ] || die "/dev/port does not exist on this kernel"
if [ -r /sys/kernel/security/lockdown ] && ! grep -q '\[none\]' /sys/kernel/security/lockdown; then
  die "kernel lockdown is active ($(cat /sys/kernel/security/lockdown)), which blocks /dev/port. Disable Secure Boot or lockdown first."
fi

for f in z840_fan.py z840-ui.html z840-map.json z840-fan.service; do
  [ -f "$SRC/$f" ] || die "missing $f next to install.sh"
done

echo "Installing to $APP_DIR"
install -d -m 755 "$APP_DIR" "$CONF_DIR"
if [ -f "$APP_DIR/z840-map.json" ] && ! cmp -s "$SRC/z840-map.json" "$APP_DIR/z840-map.json"; then
  cp "$APP_DIR/z840-map.json" "$APP_DIR/z840-map.json.bak"
  echo "  previous z840-map.json saved as z840-map.json.bak"
fi
install -m 755 "$SRC/z840_fan.py" "$APP_DIR/z840_fan.py"
install -m 644 "$SRC/z840-ui.html" "$SRC/z840-map.json" "$APP_DIR/"
sed "s/--port 8840/--port $PORT/" "$SRC/z840-fan.service" > "$UNIT"
chmod 644 "$UNIT"

case "$PASSWORD_ACTION" in
  set)
    read -r -s -p "Dashboard password: " pw1; echo
    read -r -s -p "Repeat password: " pw2; echo
    [ -n "$pw1" ] || die "empty password"
    [ "$pw1" = "$pw2" ] || die "passwords do not match"
    umask 077
    printf '%s\n' "$pw1" > "$CONF_DIR/password"
    chmod 600 "$CONF_DIR/password"
    echo "  password saved to $CONF_DIR/password (any user name works in the browser prompt)"
    ;;
  remove)
    rm -f "$CONF_DIR/password"
    echo "  dashboard password removed"
    ;;
esac

# HP's BIOS sensor driver (Linux 6.5+): reads all ten fan tachs, including the BIOS-run chassis fans.
# Read-only. Without it the dashboard falls back to the chip tachs and hides the chassis fans.
if modinfo hp_wmi_sensors >/dev/null 2>&1; then
  echo hp_wmi_sensors > /etc/modules-load.d/z840-fan.conf
  modprobe hp_wmi_sensors 2>/dev/null || echo "  note: could not load hp_wmi_sensors; rpm will come from the fan chips instead" >&2
else
  echo "  note: this kernel has no hp_wmi_sensors driver (Linux 6.5+); rpm will come from the fan chips instead" >&2
fi

systemctl daemon-reload
systemctl enable z840-fan >/dev/null
systemctl restart z840-fan
sleep 3
if ! systemctl is-active --quiet z840-fan; then
  journalctl -u z840-fan -n 20 --no-pager >&2 || true
  die "the service did not start (log above). Fans are under BIOS control."
fi

ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo
echo "HP Z840 Fan Control is running."
echo "  Dashboard: http://${ip:-<this-server>}:$PORT/"
echo "  Logs:      journalctl -u z840-fan -f"
echo "  Stop:      systemctl stop z840-fan   (fans go back to the BIOS)"
[ -s "$CONF_DIR/password" ] || echo "  Note: the dashboard has no password. Re-run with --set-password to add one."
