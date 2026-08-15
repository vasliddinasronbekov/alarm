# KaliAlarm – Advanced Alarm Clock for Kali Linux

Works on **GNOME, XFCE, and any GTK3 desktop**. Alarms fire even when
the system is **suspended (sleep/S3)** — the hardware RTC clock wakes
the machine at the right time, the daemon plays the sound, and the
system goes back to sleep once it's done (optionally).

---

## Installation

```bash
git clone https://github.com/vasliddinasronbekov/alarm.git  # or copy the files
cd alarm
sudo bash install.sh
```

The installer:
1. Installs Python3 + PyGObject (GTK3) dependencies
2. Copies the app to `/opt/alarm-clock/`
3. Generates the default alarm sound (pure Python, no deps)
4. Creates `/usr/local/bin/alarm-clock-rtc` (root helper for RTC)
5. Adds a sudoers rule (NOPASSWD for RTC helper only)
6. Installs the **systemd-sleep hook** `/usr/lib/systemd/system-sleep/alarm-clock`
7. Creates and enables a **systemd user service** `alarm-clock.service`
8. Adds a desktop `.desktop` entry (appears in app menu)

---

## How Suspend Wake Works

```
User suspends →  sleep hook fires (as root)
                 → reads ~/.config/alarm-clock/alarms.json
                 → writes next alarm Unix timestamp to
                   /sys/class/rtc/rtc0/wakealarm
                 → system suspends normally

At alarm time → hardware RTC sends wake signal
              → kernel resumes system from S3 suspend
              → systemd restarts user session services
              → alarm-clock daemon starts
              → daemon checks alarms → plays sound
              → notify-send desktop notification appears
```

No screen wake-up required. The sound plays at system volume.

---

## Usage

### GUI
```bash
python3 /opt/alarm-clock/alarm_clock.py
# or via app menu: Applications → Utility → Alarm Clock
```

- **＋ New Alarm** — Add alarm (time, label, repeat days, custom sound)
- **Toggle switch** — Enable/disable alarm
- **Edit icon** — Edit alarm
- **Trash icon** — Delete alarm
- **⏹ Stop / 💤 Snooze** — Appear when an alarm fires in the GUI

### Daemon
```bash
# Status
systemctl --user status alarm-clock

# Logs (live)
journalctl --user -u alarm-clock -f

# Restart
systemctl --user restart alarm-clock

# Stop
systemctl --user stop alarm-clock
```

### Verify RTC
```bash
# Check current wake alarm (0 = none)
cat /sys/class/rtc/rtc0/wakealarm

# Set a test wake alarm 2 minutes from now, then suspend
sudo rtcwake -m mem -s 120
```

---

## Alarm Config File

`~/.config/alarm-clock/alarms.json`:

```json
[
  {
    "id": 1700000000000,
    "hour": 7,
    "minute": 30,
    "label": "Morning",
    "days": [0, 1, 2, 3, 4],
    "sound": "/opt/alarm-clock/sounds/alarm.wav",
    "enabled": true,
    "snooze_until": null
  }
]
```

`days` uses 0=Monday … 6=Sunday. Empty `[]` = every day.

---

## Custom Sounds

Any `.wav`, `.mp3`, or `.ogg` file works. Select it in the **New/Edit
Alarm** dialog. The sound player tries `paplay` → `aplay` → `mpg123`
→ `ffplay` → `mplayer` in order (uses whichever is installed).

---

## Uninstall

```bash
sudo bash uninstall.sh
# or manually:
sudo rm -f /opt/alarm-clock /usr/local/bin/alarm-clock-rtc \
           /etc/sudoers.d/alarm-clock-rtc \
           /usr/lib/systemd/system-sleep/alarm-clock \
           /usr/share/applications/alarm-clock-kali.desktop
systemctl --user disable --now alarm-clock
rm -rf ~/.config/alarm-clock ~/.config/systemd/user/alarm-clock.service
```

---

## Requirements

| Package              | Purpose                          |
|----------------------|----------------------------------|
| `python3`            | Runtime                          |
| `python3-gi`         | GTK3 Python bindings             |
| `gir1.2-gtk-3.0`     | GTK3 GObject introspection       |
| `gir1.2-notify-0.7`  | Desktop notifications            |
| `libnotify-bin`      | `notify-send` command            |
| `alsa-utils`         | `aplay` sound player             |
| `pulseaudio-utils`   | `paplay` sound player (optional) |

---

## Known Limitations

- **Virtual machines** (VMware, VirtualBox, QEMU) often do **not**
  support RTC wakeup. The alarm will still fire if the system is
  already awake.
- **Secure Boot / UEFI** on some machines blocks ACPI wake events.
  Check BIOS → Power Management → "Wake on RTC" or "RTC Wake".
- The daemon runs as a **user service**, so the user must be logged in
  (or linger must be enabled: `loginctl enable-linger $USER`).

---

## File Layout

```
/opt/alarm-clock/
├── alarm_clock.py          # Main app (GUI + daemon)
└── sounds/
    └── alarm.wav           # Default alarm sound (generated)

/usr/local/bin/alarm-clock-rtc          # RTC helper (root-owned)
/etc/sudoers.d/alarm-clock-rtc          # Sudoers rule
/usr/lib/systemd/system-sleep/alarm-clock  # Sleep hook
/usr/share/applications/alarm-clock-kali.desktop

~/.config/alarm-clock/
├── alarms.json             # Your alarms
└── daemon.log              # Daemon log

~/.config/systemd/user/alarm-clock.service
```
# alarm
Powered by [AWDS](https://awds.uz)
