#!/usr/bin/env bash
# KaliAlarm – Uninstaller
set -euo pipefail

[[ $EUID -eq 0 ]] || { echo "Run with sudo"; exit 1; }
REAL_USER="${SUDO_USER:-$(logname 2>/dev/null || echo "$USER")}"

echo "Removing KaliAlarm..."

sudo -u "$REAL_USER" systemctl --user disable --now alarm-clock 2>/dev/null || true

rm -rf /opt/alarm-clock
rm -f  /usr/local/bin/alarm-clock-rtc
rm -f  /etc/sudoers.d/alarm-clock-rtc
rm -f  /usr/lib/systemd/system-sleep/alarm-clock
rm -f  /usr/share/applications/alarm-clock-kali.desktop

REAL_HOME="$(getent passwd "$REAL_USER" | cut -d: -f6)"
rm -f "$REAL_HOME/.config/systemd/user/alarm-clock.service"

sudo -u "$REAL_USER" systemctl --user daemon-reload 2>/dev/null || true

echo ""
echo "KaliAlarm removed."
echo "Your alarm config is kept at: $REAL_HOME/.config/alarm-clock/"
echo "To also delete that:  rm -rf $REAL_HOME/.config/alarm-clock"
