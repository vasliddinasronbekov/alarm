#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════════════════
# KaliAlarm – Installer
# Run as root:  sudo bash install.sh
# ═══════════════════════════════════════════════════════════════════════════════
# NOTE: intentionally NOT using "set -e" so that apt repo signature
#       errors (broken third-party repos) don't abort the install.

RED='\033[0;31m'; GRN='\033[0;32m'; YLW='\033[1;33m'; BLU='\033[0;34m'; NC='\033[0m'
info()  { echo -e "${BLU}[INFO]${NC}  $*"; }
ok()    { echo -e "${GRN}[ OK ]${NC}  $*"; }
warn()  { echo -e "${YLW}[WARN]${NC}  $*"; }
die()   { echo -e "${RED}[FAIL]${NC}  $*"; exit 1; }

# ── Root check ────────────────────────────────────────────────────────────────
[[ $EUID -eq 0 ]] || die "Run this with sudo:  sudo bash install.sh"

# ── Detect real user ──────────────────────────────────────────────────────────
REAL_USER="${SUDO_USER:-$(logname 2>/dev/null || echo "$USER")}"
REAL_HOME="$(getent passwd "$REAL_USER" | cut -d: -f6)"
[[ -n "$REAL_USER" && -n "$REAL_HOME" ]] || die "Could not determine real user home."
info "Installing for user: $REAL_USER ($REAL_HOME)"

# ── Disk space check ──────────────────────────────────────────────────────────
ROOT_FREE_MB=$(df -m / | awk 'NR==2 {print $4}')
if [[ "$ROOT_FREE_MB" -lt 150 ]]; then
    die "Only ${ROOT_FREE_MB}MB free on /  — need at least 150MB.\n" \
        "      Free space first (sudo apt clean, remove large files), then re-run."
fi
info "Disk space OK (${ROOT_FREE_MB}MB free on /)"

# ── Install system packages ───────────────────────────────────────────────────
# Check which required packages are missing first, to avoid a full apt-get
# update when everything is already installed (Kali ships most of these).
REQUIRED=(python3 python3-gi python3-gi-cairo libnotify-bin alsa-utils)
MISSING=()
for pkg in "${REQUIRED[@]}"; do
    dpkg -s "$pkg" &>/dev/null || MISSING+=("$pkg")
done

if [[ ${#MISSING[@]} -eq 0 ]]; then
    ok "All required packages already installed – skipping apt"
else
    info "Missing packages: ${MISSING[*]}"
    info "Running apt-get update (broken third-party repo errors are ignored)..."
    # -o Dir::Etc::sourcelist suppresses non-Kali repos that have bad signatures
    apt-get update -qq \
        -o APT::Update::Error-Mode=any \
        2>&1 | grep -v "^W:" | grep -v "^N:" || true

    info "Installing missing packages..."
    apt-get install -y -qq --no-install-recommends \
        "${MISSING[@]}" \
        gir1.2-gtk-3.0 \
        gir1.2-notify-0.7 \
        pulseaudio-utils \
        rtc-tools \
        2>&1 || warn "Some optional packages may not have installed — continuing"
fi
ok "Dependencies ready"

# ── Create app directory ──────────────────────────────────────────────────────
APP_DIR=/opt/alarm-clock
SOUNDS_DIR="$APP_DIR/sounds"
mkdir -p "$SOUNDS_DIR"

# ── Copy main Python script ───────────────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cp "$SCRIPT_DIR/alarm_clock.py" "$APP_DIR/alarm_clock.py"
chmod +x "$APP_DIR/alarm_clock.py"
ok "Copied alarm_clock.py → $APP_DIR/"

# ── Generate alarm sound ──────────────────────────────────────────────────────
info "Generating alarm sound..."
python3 "$APP_DIR/alarm_clock.py" --gen-sound
ok "Alarm sound generated"

# ── RTC helper script (needs root to write /sys/class/rtc/rtc0/wakealarm) ─────
info "Creating RTC helper..."
cat > /usr/local/bin/alarm-clock-rtc << 'RTCHELPER'
#!/bin/bash
# alarm-clock-rtc – set or clear RTC wake alarm
# Usage: alarm-clock-rtc <unix_timestamp_utc>   (0 = clear)
WAKEALARM=/sys/class/rtc/rtc0/wakealarm

if [ ! -w "$WAKEALARM" ]; then
    echo "ERROR: $WAKEALARM not writable" >&2
    exit 1
fi

# Always clear first (kernel requires it before setting a new alarm)
echo 0 > "$WAKEALARM"

TS="${1:-0}"
if [ "$TS" != "0" ] && [ -n "$TS" ]; then
    echo "$TS" > "$WAKEALARM"
    echo "RTC wake alarm set for timestamp $TS"
else
    echo "RTC wake alarm cleared"
fi
RTCHELPER
chmod 755 /usr/local/bin/alarm-clock-rtc
ok "RTC helper → /usr/local/bin/alarm-clock-rtc"

# ── Sudoers entry (NOPASSWD for RTC helper only) ───────────────────────────────
info "Adding sudoers rule..."
SUDOERS_FILE=/etc/sudoers.d/alarm-clock-rtc
cat > "$SUDOERS_FILE" << SUDOERS
# KaliAlarm: allow user to set RTC wake alarm without password
$REAL_USER ALL=(root) NOPASSWD: /usr/local/bin/alarm-clock-rtc
SUDOERS
chmod 440 "$SUDOERS_FILE"
# Validate
visudo -cf "$SUDOERS_FILE" && ok "Sudoers rule added" || {
    rm -f "$SUDOERS_FILE"
    warn "Sudoers validation failed – RTC set via sleep hook only"
}

# ── Desktop entry ─────────────────────────────────────────────────────────────
info "Creating desktop entry..."
cat > /usr/share/applications/alarm-clock-kali.desktop << DESKTOP
[Desktop Entry]
Version=1.0
Type=Application
Name=Alarm Clock
GenericName=Alarm Clock
Comment=Advanced alarm clock with suspend wake support
Exec=python3 /opt/alarm-clock/alarm_clock.py
Icon=alarm-clock
Terminal=false
Categories=Utility;GTK;
Keywords=alarm;clock;wake;timer;
DESKTOP
ok "Desktop entry created"

# ── Systemd sleep hook (runs as root before/after suspend) ────────────────────
info "Installing systemd-sleep hook..."
SLEEP_HOOK=/usr/lib/systemd/system-sleep/alarm-clock
cat > "$SLEEP_HOOK" << 'SLEEPHOOK'
#!/usr/bin/env python3
"""
systemd-sleep hook for KaliAlarm.
Called by systemd as root with args: pre|post  suspend|hibernate|hybrid-sleep
Sets the RTC wake alarm before suspend so the system wakes up for alarms.
"""
import sys, os, json, datetime
from pathlib import Path

WAKEALARM = Path('/sys/class/rtc/rtc0/wakealarm')
DAYS_SHORT = ['Mon','Tue','Wed','Thu','Fri','Sat','Sun']

def find_alarms_files():
    """Find alarm config files for all users."""
    files = []
    for home in Path('/home').iterdir():
        f = home / '.config' / 'alarm-clock' / 'alarms.json'
        if f.exists():
            files.append(f)
    # Also check root
    f = Path('/root/.config/alarm-clock/alarms.json')
    if f.exists():
        files.append(f)
    return files

def next_alarm_time(alarms_file: Path):
    try:
        alarms = json.loads(alarms_file.read_text())
    except Exception:
        return None

    now  = datetime.datetime.now()
    best = None

    for alarm in alarms:
        if not alarm.get('enabled', True):
            continue
        # Check snooze
        snooze = alarm.get('snooze_until')
        if snooze:
            try:
                sn = datetime.datetime.fromisoformat(snooze)
                if sn > now and (best is None or sn < best):
                    best = sn
                    continue
            except Exception:
                pass

        h, m  = alarm['hour'], alarm['minute']
        days  = alarm.get('days', [])

        for offset in range(8):
            day = now.date() + datetime.timedelta(days=offset)
            if days and day.weekday() not in days:
                continue
            dt = datetime.datetime.combine(day, datetime.time(h, m))
            if dt > now + datetime.timedelta(seconds=30):
                if best is None or dt < best:
                    best = dt
                break
    return best

def set_rtc(dt: datetime.datetime):
    ts = int(dt.timestamp())
    try:
        WAKEALARM.write_text('0\n')
        WAKEALARM.write_text(f'{ts}\n')
        print(f'[alarm-clock] RTC wake alarm set → {dt.strftime("%Y-%m-%d %H:%M:%S")} (ts={ts})')
        return True
    except Exception as e:
        print(f'[alarm-clock] RTC write failed: {e}', file=sys.stderr)
        return False

def clear_rtc():
    try:
        WAKEALARM.write_text('0\n')
        print('[alarm-clock] RTC wake alarm cleared')
    except Exception as e:
        print(f'[alarm-clock] RTC clear failed: {e}', file=sys.stderr)

def main():
    if len(sys.argv) < 2:
        return

    action = sys.argv[1]   # pre or post
    # event = sys.argv[2] if len(sys.argv) > 2 else ''

    if action == 'pre':
        # System is about to suspend — set RTC alarm
        all_best = None
        for f in find_alarms_files():
            t = next_alarm_time(f)
            if t and (all_best is None or t < all_best):
                all_best = t

        if all_best:
            set_rtc(all_best)
        else:
            print('[alarm-clock] No upcoming alarms — not setting RTC wake')

    elif action == 'post':
        # System just woke up — daemon will check alarms automatically
        print('[alarm-clock] Resumed from suspend — daemon will check alarms')

if __name__ == '__main__':
    main()
SLEEPHOOK
chmod +x "$SLEEP_HOOK"
ok "Sleep hook → $SLEEP_HOOK"

# ── Systemd user service ───────────────────────────────────────────────────────
info "Installing systemd user service..."
USER_SYSTEMD_DIR="$REAL_HOME/.config/systemd/user"
mkdir -p "$USER_SYSTEMD_DIR"

cat > "$USER_SYSTEMD_DIR/alarm-clock.service" << SERVICE
[Unit]
Description=KaliAlarm – Advanced Alarm Clock Daemon
Documentation=https://github.com/kali-alarm-clock
After=default.target sound.target

[Service]
Type=simple
ExecStart=python3 /opt/alarm-clock/alarm_clock.py --daemon
Restart=always
RestartSec=10
StandardOutput=journal
StandardError=journal

# On resume from suspend, systemd restarts user services — daemon will
# immediately check alarms via its startup _update_rtc() call.
ExecStartPost=/bin/sh -c 'sleep 2 && systemctl --user kill --signal=SIGHUP alarm-clock || true'

[Install]
WantedBy=default.target
SERVICE

chown -R "$REAL_USER:$REAL_USER" "$USER_SYSTEMD_DIR"
ok "Systemd service → $USER_SYSTEMD_DIR/alarm-clock.service"

# ── Enable and start service ───────────────────────────────────────────────────
info "Enabling and starting alarm-clock service..."
# Run as the real user
sudo -u "$REAL_USER" systemctl --user daemon-reload 2>/dev/null || true
sudo -u "$REAL_USER" systemctl --user enable alarm-clock 2>/dev/null || {
    warn "Could not enable service automatically."
    warn "Run this as $REAL_USER:  systemctl --user enable --now alarm-clock"
}
sudo -u "$REAL_USER" systemctl --user start alarm-clock 2>/dev/null || {
    warn "Service not yet started (may need desktop session)."
    warn "Run this as $REAL_USER:  systemctl --user start alarm-clock"
}
ok "Service enabled"

# ── Verify RTC access ─────────────────────────────────────────────────────────
echo ""
info "Verifying RTC wake alarm access..."
if [ -w /sys/class/rtc/rtc0/wakealarm ]; then
    ok "RTC wakealarm is writable (root access works)"
else
    warn "RTC wakealarm is not writable as root — check BIOS/UEFI settings."
    warn "Some virtual machines do not support RTC wakeup."
fi

# ── Summary ───────────────────────────────────────────────────────────────────
echo ""
echo -e "${GRN}╔══════════════════════════════════════════════════════════╗${NC}"
echo -e "${GRN}║         KaliAlarm installed successfully!                ║${NC}"
echo -e "${GRN}╚══════════════════════════════════════════════════════════╝${NC}"
echo ""
echo -e "  ${BLU}Launch GUI:${NC}    python3 /opt/alarm-clock/alarm_clock.py"
echo -e "              Or: Applications → Utility → Alarm Clock"
echo ""
echo -e "  ${BLU}Daemon status:${NC} systemctl --user status alarm-clock"
echo -e "  ${BLU}Daemon logs:${NC}   journalctl --user -u alarm-clock -f"
echo -e "  ${BLU}RTC verify:${NC}    cat /sys/class/rtc/rtc0/wakealarm"
echo ""
echo -e "  ${YLW}Suspend wake:${NC}  When you suspend (not shutdown), the system"
echo -e "               will automatically wake at your alarm time."
echo ""
echo -e "  ${YLW}Note:${NC} RTC wake requires BIOS to support S3 wake-on-RTC."
echo -e "        Most laptops and desktops support this."
echo -e "        VMware/VirtualBox may NOT support it."
echo ""
