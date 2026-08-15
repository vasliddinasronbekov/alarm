#!/usr/bin/env python3
"""
KaliAlarm – Advanced Alarm Clock for Kali Linux
Supports GTK3 GUI (GNOME + XFCE), background daemon, and RTC wake from suspend.

Usage:
  alarm_clock.py              – Launch GUI
  alarm_clock.py --daemon     – Run as background daemon (used by systemd)
  alarm_clock.py --gen-sound  – Generate the default alarm WAV
"""

import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk, GLib, Pango, Gdk

import json, os, sys, time, math, wave, struct, signal
import datetime, subprocess, threading, logging
from pathlib import Path
from typing import Optional, List, Dict, Any

# ──────────────────────────────────────────────────────────────────────────────
# Paths
# ──────────────────────────────────────────────────────────────────────────────
APP_DIR     = Path('/opt/alarm-clock')
SOUNDS_DIR  = APP_DIR / 'sounds'
CONFIG_DIR  = Path.home() / '.config' / 'alarm-clock'
ALARMS_FILE = CONFIG_DIR / 'alarms.json'
LOG_FILE    = CONFIG_DIR / 'daemon.log'
DEFAULT_SND = SOUNDS_DIR / 'alarm.wav'
RTC_HELPER  = '/usr/local/bin/alarm-clock-rtc'
RTC_PATH    = '/sys/class/rtc/rtc0/wakealarm'

CONFIG_DIR.mkdir(parents=True, exist_ok=True)

# ──────────────────────────────────────────────────────────────────────────────
# Logging
# ──────────────────────────────────────────────────────────────────────────────
_handlers = [logging.StreamHandler(sys.stdout)]
try:
    _handlers.append(logging.FileHandler(LOG_FILE))
except Exception:
    pass
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)-7s %(message)s',
    handlers=_handlers,
)
log = logging.getLogger('kalialarm')

DAYS_SHORT = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']


# ══════════════════════════════════════════════════════════════════════════════
# Alarm Storage
# ══════════════════════════════════════════════════════════════════════════════
class AlarmStore:
    """Thread-safe JSON-backed alarm storage."""

    def __init__(self):
        self._lock = threading.Lock()
        self._alarms: List[Dict[str, Any]] = []
        self._reload()

    def _reload(self):
        if ALARMS_FILE.exists():
            try:
                with open(ALARMS_FILE) as f:
                    self._alarms = json.load(f)
            except Exception as e:
                log.error(f"Load error: {e}")
                self._alarms = []
        else:
            self._alarms = []

    def _save(self):
        with open(ALARMS_FILE, 'w') as f:
            json.dump(self._alarms, f, indent=2)

    @property
    def alarms(self) -> List[Dict[str, Any]]:
        with self._lock:
            self._reload()          # always reload so GUI ↔ daemon stay in sync
            return list(self._alarms)

    def add(self, hour: int, minute: int, label: str = '',
            days: Optional[List[int]] = None,
            sound: Optional[str] = None) -> Dict[str, Any]:
        alarm = {
            'id':          int(time.time() * 1000),
            'hour':        hour,
            'minute':      minute,
            'label':       label,
            'days':        days or [],      # [] = every day / one-shot
            'sound':       sound or str(DEFAULT_SND),
            'enabled':     True,
            'snooze_until': None,
        }
        with self._lock:
            self._reload()
            self._alarms.append(alarm)
            self._save()
        return alarm

    def remove(self, alarm_id: int):
        with self._lock:
            self._reload()
            self._alarms = [a for a in self._alarms if a['id'] != alarm_id]
            self._save()

    def update(self, alarm_id: int, **kwargs):
        with self._lock:
            self._reload()
            for a in self._alarms:
                if a['id'] == alarm_id:
                    a.update(kwargs)
                    self._save()
                    return a
        return None

    def toggle(self, alarm_id: int) -> Optional[bool]:
        with self._lock:
            self._reload()
            for a in self._alarms:
                if a['id'] == alarm_id:
                    a['enabled'] = not a.get('enabled', True)
                    self._save()
                    return a['enabled']
        return None

    # ── Time calculations ──────────────────────────────────────────────────
    def next_fire(self, alarm: Dict[str, Any]) -> Optional[datetime.datetime]:
        """Return the next datetime this alarm should fire, or None."""
        if not alarm.get('enabled', True):
            return None

        # Snoozed?
        snooze = alarm.get('snooze_until')
        if snooze:
            snooze_dt = datetime.datetime.fromisoformat(snooze)
            if snooze_dt > datetime.datetime.now():
                return snooze_dt

        now  = datetime.datetime.now()
        h, m = alarm['hour'], alarm['minute']
        days = alarm.get('days', [])

        for offset in range(8):
            day = now.date() + datetime.timedelta(days=offset)
            if days and day.weekday() not in days:
                continue
            dt = datetime.datetime.combine(day, datetime.time(h, m))
            if dt > now + datetime.timedelta(seconds=5):
                return dt
        return None

    def next_alarm(self):
        """Return (alarm_dict, datetime) for the soonest upcoming alarm."""
        best_a, best_t = None, None
        for a in self.alarms:
            t = self.next_fire(a)
            if t and (best_t is None or t < best_t):
                best_a, best_t = a, t
        return best_a, best_t


# ══════════════════════════════════════════════════════════════════════════════
# Sound Player
# ══════════════════════════════════════════════════════════════════════════════
class SoundPlayer:
    _proc = None
    _lock = threading.Lock()
    _stop_flag = threading.Event()

    @classmethod
    def play(cls, sound_file: str, repeat: bool = True):
        cls.stop()
        cls._stop_flag.clear()

        def _worker():
            while not cls._stop_flag.is_set():
                played = False
                for cmd in [
                    ['paplay', sound_file],
                    ['aplay', '-q', sound_file],
                    ['mpg123', '-q', sound_file],
                    ['ffplay', '-nodisp', '-autoexit', '-loglevel', 'quiet', sound_file],
                    ['mplayer', '-really-quiet', sound_file],
                ]:
                    try:
                        with cls._lock:
                            if cls._stop_flag.is_set():
                                return
                            cls._proc = subprocess.Popen(
                                cmd,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                            )
                        cls._proc.wait()
                        if cls._proc.returncode == 0:
                            played = True
                            break
                    except FileNotFoundError:
                        continue
                if not repeat or cls._stop_flag.is_set():
                    break
                if not played:
                    # All players failed — system bell fallback
                    sys.stdout.write('\a')
                    sys.stdout.flush()
                    time.sleep(1)

        threading.Thread(target=_worker, daemon=True).start()

    @classmethod
    def stop(cls):
        cls._stop_flag.set()
        with cls._lock:
            if cls._proc and cls._proc.poll() is None:
                try:
                    cls._proc.terminate()
                except Exception:
                    pass
            cls._proc = None


# ══════════════════════════════════════════════════════════════════════════════
# RTC Wake Manager
# ══════════════════════════════════════════════════════════════════════════════
class RTCWake:
    """Set/clear the hardware RTC wake alarm via sudo helper."""

    @classmethod
    def set(cls, dt: datetime.datetime) -> bool:
        ts = int(dt.timestamp())
        try:
            # Clear first (kernel requires this)
            subprocess.run(['sudo', RTC_HELPER, '0'],
                           capture_output=True, timeout=5)
            r = subprocess.run(['sudo', RTC_HELPER, str(ts)],
                               capture_output=True, timeout=5)
            if r.returncode == 0:
                log.info(f"RTC wake set → {dt.strftime('%Y-%m-%d %H:%M')}")
                return True
            log.warning(f"RTC set failed: {r.stderr.decode().strip()}")
        except Exception as e:
            log.warning(f"RTC error: {e}")
        return False

    @classmethod
    def clear(cls):
        try:
            subprocess.run(['sudo', RTC_HELPER, '0'],
                           capture_output=True, timeout=5)
        except Exception:
            pass

    @classmethod
    def get_ts(cls) -> Optional[int]:
        try:
            v = Path(RTC_PATH).read_text().strip()
            return int(v) if v and v != '0' else None
        except Exception:
            return None


# ══════════════════════════════════════════════════════════════════════════════
# Background Daemon
# ══════════════════════════════════════════════════════════════════════════════
class AlarmDaemon:
    """Runs as a systemd user service. Checks alarms every 30 s."""

    def __init__(self):
        self.store = AlarmStore()
        self._active_id: Optional[int] = None
        self._fired_minute: Optional[str] = None  # "HH:MM YYYY-MM-DD"
        self._stop = threading.Event()

    def run(self):
        log.info("Daemon started (PID %d)", os.getpid())

        signal.signal(signal.SIGTERM, self._on_term)
        signal.signal(signal.SIGINT,  self._on_term)
        signal.signal(signal.SIGHUP,  self._on_hup)   # reload / update RTC
        signal.signal(signal.SIGUSR1, self._on_snooze)
        signal.signal(signal.SIGUSR2, self._on_dismiss)

        # On startup (after resume too) update RTC immediately
        self._update_rtc()

        while not self._stop.is_set():
            try:
                self._tick()
            except Exception as e:
                log.error(f"Daemon tick error: {e}")
            self._stop.wait(30)

        log.info("Daemon stopped")

    # ── Tick ──────────────────────────────────────────────────────────────
    def _tick(self):
        now = datetime.datetime.now()
        minute_key = now.strftime('%H:%M %Y-%m-%d')

        for alarm in self.store.alarms:
            if not alarm.get('enabled', True):
                continue

            snooze = alarm.get('snooze_until')
            if snooze:
                snooze_dt = datetime.datetime.fromisoformat(snooze)
                if snooze_dt > now:
                    continue
                else:
                    self.store.update(alarm['id'], snooze_until=None)

            h, m = alarm['hour'], alarm['minute']
            days  = alarm.get('days', [])
            matches = (now.hour == h and now.minute == m
                       and (not days or now.weekday() in days))

            if matches and self._fired_minute != minute_key:
                self._fired_minute = minute_key
                self._active_id = alarm['id']
                log.info(f"ALARM: {alarm.get('label','Alarm')} "
                         f"@ {h:02d}:{m:02d}")
                SoundPlayer.play(alarm.get('sound') or str(DEFAULT_SND))
                self._send_notification(alarm)
                break

        self._update_rtc()

    # ── RTC ───────────────────────────────────────────────────────────────
    def _update_rtc(self):
        _, t = self.store.next_alarm()
        if t:
            RTCWake.set(t)

    # ── Notification ──────────────────────────────────────────────────────
    def _send_notification(self, alarm: Dict[str, Any]):
        label = alarm.get('label') or 'Alarm'
        try:
            subprocess.Popen(
                ['notify-send', '-u', 'critical', '-t', '0',
                 f'⏰ {label}',
                 f"Alarm · {alarm['hour']:02d}:{alarm['minute']:02d}"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass

    # ── Signal handlers ───────────────────────────────────────────────────
    def _on_term(self, sig, frame):
        SoundPlayer.stop()
        self._stop.set()

    def _on_hup(self, sig, frame):
        log.info("SIGHUP – refreshing RTC")
        self._update_rtc()

    def _on_snooze(self, sig, frame):
        if self._active_id:
            snooze_until = (datetime.datetime.now()
                            + datetime.timedelta(minutes=5))
            self.store.update(self._active_id,
                              snooze_until=snooze_until.isoformat())
            SoundPlayer.stop()
            self._active_id = None
            log.info(f"Snoozed → {snooze_until.strftime('%H:%M')}")

    def _on_dismiss(self, sig, frame):
        if self._active_id:
            SoundPlayer.stop()
            self._active_id = None
            log.info("Alarm dismissed")


# ══════════════════════════════════════════════════════════════════════════════
# Add / Edit Alarm Dialog
# ══════════════════════════════════════════════════════════════════════════════
CSS = b"""
window { background-color: #1a1a2e; }
.alarm-time { font-size: 28px; font-weight: bold; color: #e0e0ff; }
.alarm-info { font-size: 12px; color: #8888aa; }
.next-bar    { background-color: #0d0d1e; padding: 8px 16px; }
.next-label  { color: #6699ff; font-size: 13px; }
.header-title { color: #e0e0ff; font-size: 16px; font-weight: bold; }
.add-btn     { background: #3355cc; color: white; border-radius: 20px;
               padding: 4px 14px; border: none; }
.add-btn:hover { background: #4466ee; }
.stop-btn    { background: #cc3355; color: white; border-radius: 16px;
               padding: 3px 12px; font-size: 12px; }
.snooze-btn  { background: #335599; color: white; border-radius: 16px;
               padding: 3px 12px; font-size: 12px; }
.alarm-row   { background-color: #161630; border-bottom: 1px solid #2a2a4a; }
.alarm-row:hover { background-color: #1e1e3e; }
.day-btn     { border-radius: 12px; padding: 2px 6px; font-size: 11px; }
.empty-lbl   { color: #444466; font-size: 15px; }
"""


class AddAlarmDialog(Gtk.Dialog):
    def __init__(self, parent, alarm: Optional[Dict[str, Any]] = None):
        title = "Edit Alarm" if alarm else "New Alarm"
        super().__init__(title=title, transient_for=parent, modal=True)
        self.set_default_size(400, 360)
        self.add_buttons('Cancel', Gtk.ResponseType.CANCEL,
                         'Save',   Gtk.ResponseType.OK)
        self.set_default_response(Gtk.ResponseType.OK)
        btn = self.get_widget_for_response(Gtk.ResponseType.OK)
        btn.get_style_context().add_class('suggested-action')

        box = self.get_content_area()
        box.set_spacing(12)
        box.set_margin_top(18); box.set_margin_bottom(18)
        box.set_margin_start(22); box.set_margin_end(22)

        # ── Time ──
        r = Gtk.Box(spacing=8)
        r.pack_start(_lbl('Time', 80), False, False, 0)
        self.h_spin = _spin(0, 23, alarm['hour']   if alarm else 7)
        self.m_spin = _spin(0, 59, alarm['minute'] if alarm else 0)
        r.pack_start(self.h_spin, False, False, 0)
        r.pack_start(_lbl(':'), False, False, 0)
        r.pack_start(self.m_spin, False, False, 0)
        box.pack_start(r, False, False, 0)

        # ── Label ──
        r2 = Gtk.Box(spacing=8)
        r2.pack_start(_lbl('Label', 80), False, False, 0)
        self.lbl_entry = Gtk.Entry()
        self.lbl_entry.set_placeholder_text('Wake up!')
        if alarm:
            self.lbl_entry.set_text(alarm.get('label', ''))
        r2.pack_start(self.lbl_entry, True, True, 0)
        box.pack_start(r2, False, False, 0)

        # ── Days ──
        box.pack_start(_lbl('Repeat:'), False, False, 0)
        days_row = Gtk.Box(spacing=4)
        ex_days = alarm.get('days', []) if alarm else []
        self.day_btns = []
        for i, d in enumerate(DAYS_SHORT):
            b = Gtk.ToggleButton(label=d)
            b.set_active(i in ex_days)
            b.get_style_context().add_class('day-btn')
            self.day_btns.append(b)
            days_row.pack_start(b, True, True, 0)
        box.pack_start(days_row, False, False, 0)
        hint = Gtk.Label(label='Leave all off → fires every day (or once)')
        hint.set_xalign(0)
        hint.get_style_context().add_class('dim-label')
        box.pack_start(hint, False, False, 0)

        # ── Sound ──
        r3 = Gtk.Box(spacing=8)
        r3.pack_start(_lbl('Sound', 80), False, False, 0)
        self.fc = Gtk.FileChooserButton(
            title='Choose alarm sound',
            action=Gtk.FileChooserAction.OPEN,
        )
        ff = Gtk.FileFilter()
        ff.set_name('Audio'); ff.add_mime_type('audio/*')
        ff.add_pattern('*.wav'); ff.add_pattern('*.mp3'); ff.add_pattern('*.ogg')
        self.fc.add_filter(ff)
        if alarm and alarm.get('sound'):
            self.fc.set_filename(alarm['sound'])
        elif DEFAULT_SND.exists():
            self.fc.set_filename(str(DEFAULT_SND))
        r3.pack_start(self.fc, True, True, 0)
        box.pack_start(r3, False, False, 0)

        self.show_all()

    def get_data(self) -> Dict[str, Any]:
        return {
            'hour':   self.h_spin.get_value_as_int(),
            'minute': self.m_spin.get_value_as_int(),
            'label':  self.lbl_entry.get_text().strip(),
            'days':   [i for i, b in enumerate(self.day_btns) if b.get_active()],
            'sound':  self.fc.get_filename() or str(DEFAULT_SND),
        }


# ══════════════════════════════════════════════════════════════════════════════
# Main Window
# ══════════════════════════════════════════════════════════════════════════════
class AlarmClockWindow(Gtk.Window):
    def __init__(self):
        super().__init__(title='Alarm Clock')
        self.set_default_size(420, 540)
        self.set_icon_name('alarm-clock')

        self._apply_css()
        self.store = AlarmStore()
        self._active_id: Optional[int] = None

        self._build_ui()
        self._refresh()
        # Poll every 30 s for alarm firing and UI refresh
        GLib.timeout_add(30_000, self._poll)

    # ── CSS ───────────────────────────────────────────────────────────────
    def _apply_css(self):
        prov = Gtk.CssProvider()
        prov.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), prov,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

    # ── Build UI ──────────────────────────────────────────────────────────
    def _build_ui(self):
        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.add(vbox)

        # Header bar
        hb = Gtk.HeaderBar()
        hb.set_show_close_button(True)
        hb.props.title = 'Alarm Clock'
        self.set_titlebar(hb)

        add_btn = Gtk.Button(label='＋ New Alarm')
        add_btn.get_style_context().add_class('add-btn')
        add_btn.connect('clicked', self._on_add)
        hb.pack_end(add_btn)

        # Next alarm bar
        nb = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        nb.get_style_context().add_class('next-bar')
        nb.set_margin_start(0); nb.set_margin_end(0)

        self.next_lbl = Gtk.Label(label='No alarms set')
        self.next_lbl.get_style_context().add_class('next-label')
        self.next_lbl.set_xalign(0)
        nb.pack_start(self.next_lbl, True, True, 0)

        self.stop_btn = Gtk.Button(label='⏹ Stop')
        self.stop_btn.get_style_context().add_class('stop-btn')
        self.stop_btn.connect('clicked', self._on_stop)
        self.stop_btn.set_no_show_all(True)
        nb.pack_end(self.stop_btn, False, False, 0)

        self.snooze_btn = Gtk.Button(label='💤 Snooze 5 min')
        self.snooze_btn.get_style_context().add_class('snooze-btn')
        self.snooze_btn.connect('clicked', self._on_snooze)
        self.snooze_btn.set_no_show_all(True)
        nb.pack_end(self.snooze_btn, False, False, 0)

        vbox.pack_start(nb, False, False, 0)
        vbox.pack_start(
            Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL),
            False, False, 0,
        )

        # Alarm list / empty state
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        self.listbox = Gtk.ListBox()
        self.listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        scroll.add(self.listbox)

        empty = Gtk.Label(label='No alarms set.\nTap "＋ New Alarm" to add one.')
        empty.set_justify(Gtk.Justification.CENTER)
        empty.set_margin_top(80)
        empty.get_style_context().add_class('empty-lbl')

        self.stack = Gtk.Stack()
        self.stack.add_named(scroll, 'list')
        self.stack.add_named(empty,  'empty')
        vbox.pack_start(self.stack, True, True, 0)

        self.show_all()

    # ── Refresh ───────────────────────────────────────────────────────────
    def _refresh(self):
        for child in self.listbox.get_children():
            self.listbox.remove(child)

        alarms = sorted(self.store.alarms,
                        key=lambda a: (a['hour'], a['minute']))

        if not alarms:
            self.stack.set_visible_child_name('empty')
        else:
            self.stack.set_visible_child_name('list')
            for a in alarms:
                self.listbox.add(self._make_row(a))
            self.listbox.show_all()

        # Next alarm label
        _, t = self.store.next_alarm()
        if t:
            now   = datetime.datetime.now()
            delta = t - now
            h_    = int(delta.total_seconds() // 3600)
            m_    = int((delta.total_seconds() % 3600) // 60)
            eta   = (f'in {h_}h {m_}m' if h_ else f'in {m_}m') if delta.total_seconds() > 0 else 'now'
            self.next_lbl.set_text(f'⏰ Next: {t.strftime("%H:%M")} ({eta})')
        else:
            self.next_lbl.set_text('No alarms set')

    def _make_row(self, alarm: Dict[str, Any]) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        row.alarm_id = alarm['id']
        row.get_style_context().add_class('alarm-row')

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        box.set_margin_top(12); box.set_margin_bottom(12)
        box.set_margin_start(16); box.set_margin_end(10)

        # Left: time + info
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)

        time_lbl = Gtk.Label(label=f"{alarm['hour']:02d}:{alarm['minute']:02d}")
        time_lbl.set_xalign(0)
        time_lbl.get_style_context().add_class('alarm-time')
        if not alarm.get('enabled', True):
            time_lbl.set_opacity(0.35)
        left.pack_start(time_lbl, False, False, 0)

        days  = alarm.get('days', [])
        parts = []
        if alarm.get('label'):
            parts.append(alarm['label'])
        parts.append(' '.join(DAYS_SHORT[d] for d in sorted(days)) if days else 'Every day')
        info_lbl = Gtk.Label(label=' · '.join(parts))
        info_lbl.set_xalign(0)
        info_lbl.get_style_context().add_class('alarm-info')
        left.pack_start(info_lbl, False, False, 0)

        box.pack_start(left, True, True, 0)

        # Right: switch + edit + delete
        right = Gtk.Box(spacing=6)
        right.set_valign(Gtk.Align.CENTER)

        sw = Gtk.Switch()
        sw.set_active(alarm.get('enabled', True))
        sw.set_valign(Gtk.Align.CENTER)
        sw.connect('notify::active', self._on_toggle, alarm['id'])
        right.pack_start(sw, False, False, 0)

        edit_btn = Gtk.Button()
        edit_btn.add(Gtk.Image.new_from_icon_name('document-edit-symbolic',
                                                   Gtk.IconSize.BUTTON))
        edit_btn.set_tooltip_text('Edit')
        edit_btn.get_style_context().add_class('flat')
        edit_btn.connect('clicked', self._on_edit, alarm['id'])
        right.pack_start(edit_btn, False, False, 0)

        del_btn = Gtk.Button()
        del_btn.add(Gtk.Image.new_from_icon_name('user-trash-symbolic',
                                                  Gtk.IconSize.BUTTON))
        del_btn.set_tooltip_text('Delete')
        del_btn.get_style_context().add_class('flat')
        del_btn.connect('clicked', self._on_delete, alarm['id'])
        right.pack_start(del_btn, False, False, 0)

        box.pack_end(right, False, False, 0)
        row.add(box)
        return row

    # ── Poll (every 30 s) ─────────────────────────────────────────────────
    def _poll(self):
        now = datetime.datetime.now()
        for alarm in self.store.alarms:
            if not alarm.get('enabled', True):
                continue
            h, m  = alarm['hour'], alarm['minute']
            days  = alarm.get('days', [])
            if (now.hour == h and now.minute == m
                    and (not days or now.weekday() in days)
                    and self._active_id != alarm['id']):
                self._active_id = alarm['id']
                SoundPlayer.play(alarm.get('sound') or str(DEFAULT_SND))
                self.stop_btn.show(); self.snooze_btn.show()
        self._refresh()
        return True  # keep repeating

    # ── Event handlers ────────────────────────────────────────────────────
    def _on_add(self, _):
        dlg = AddAlarmDialog(self)
        if dlg.run() == Gtk.ResponseType.OK:
            d = dlg.get_data()
            self.store.add(**d)
            self._refresh()
            self._kick_daemon()
        dlg.destroy()

    def _on_edit(self, _, alarm_id: int):
        alarm = next((a for a in self.store.alarms if a['id'] == alarm_id), None)
        if not alarm:
            return
        dlg = AddAlarmDialog(self, alarm)
        if dlg.run() == Gtk.ResponseType.OK:
            d = dlg.get_data()
            self.store.update(alarm_id, **d)
            self._refresh()
            self._kick_daemon()
        dlg.destroy()

    def _on_toggle(self, sw, _gparam, alarm_id: int):
        self.store.update(alarm_id, enabled=sw.get_active())
        self._refresh()
        self._kick_daemon()

    def _on_delete(self, _, alarm_id: int):
        dlg = Gtk.MessageDialog(
            transient_for=self, modal=True,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.YES_NO,
            text='Delete this alarm?',
        )
        if dlg.run() == Gtk.ResponseType.YES:
            self.store.remove(alarm_id)
            self._refresh()
            self._kick_daemon()
        dlg.destroy()

    def _on_stop(self, _):
        SoundPlayer.stop()
        self._active_id = None
        self.stop_btn.hide(); self.snooze_btn.hide()
        self._signal_daemon('SIGUSR2')

    def _on_snooze(self, _):
        if self._active_id:
            sn = (datetime.datetime.now()
                  + datetime.timedelta(minutes=5)).isoformat()
            self.store.update(self._active_id, snooze_until=sn)
        SoundPlayer.stop()
        self._active_id = None
        self.stop_btn.hide(); self.snooze_btn.hide()
        self._signal_daemon('SIGUSR1')
        self._refresh()

    def _kick_daemon(self):
        self._signal_daemon('SIGHUP')

    def _signal_daemon(self, sig: str):
        try:
            subprocess.run(
                ['systemctl', '--user', 'kill', f'--signal={sig}', 'alarm-clock'],
                capture_output=True,
            )
        except Exception:
            pass


# ══════════════════════════════════════════════════════════════════════════════
# Alarm Sound Generator
# ══════════════════════════════════════════════════════════════════════════════
def generate_alarm_sound(path: str = str(DEFAULT_SND)):
    """Generate a multi-tone alarm WAV (no external dependencies)."""
    rate  = 44100
    total = int(rate * 4.5)   # 4.5 seconds

    # (start_s, end_s, freq_hz)
    tones = [
        (0.00, 0.25, 880),
        (0.35, 0.60, 880),
        (0.70, 0.95, 1100),
        (1.05, 1.30, 1100),
        (1.40, 1.70, 1320),
        (1.80, 2.20, 1320),
        (2.40, 2.65, 880),
        (2.75, 3.00, 1100),
        (3.10, 3.40, 1320),
        (3.50, 4.20, 1540),
    ]

    samples = []
    for i in range(total):
        t   = i / rate
        val = 0
        for s, e, f in tones:
            if s <= t <= e:
                prog  = (t - s) / (e - s)
                env   = math.sin(math.pi * prog)
                val   = int(28000 * env * math.sin(2 * math.pi * f * t))
                break
        samples.append(val)

    os.makedirs(os.path.dirname(path), exist_ok=True)
    with wave.open(path, 'w') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(struct.pack(f'<{len(samples)}h', *samples))

    print(f'Generated alarm sound → {path}')


# ══════════════════════════════════════════════════════════════════════════════
# Helpers
# ══════════════════════════════════════════════════════════════════════════════
def _lbl(text: str, width: int = -1) -> Gtk.Label:
    l = Gtk.Label(label=text)
    l.set_xalign(0)
    if width > 0:
        l.set_size_request(width, -1)
    return l


def _spin(lo: int, hi: int, val: int) -> Gtk.SpinButton:
    s = Gtk.SpinButton()
    s.set_adjustment(Gtk.Adjustment(
        value=val, lower=lo, upper=hi, step_increment=1, page_increment=5))
    s.set_wrap(True)
    s.set_size_request(64, -1)
    return s


# ══════════════════════════════════════════════════════════════════════════════
# Entry point
# ══════════════════════════════════════════════════════════════════════════════
def main():
    if '--daemon' in sys.argv:
        AlarmDaemon().run()
    elif '--gen-sound' in sys.argv:
        generate_alarm_sound()
    else:
        win = AlarmClockWindow()
        win.connect('destroy', Gtk.main_quit)
        Gtk.main()


if __name__ == '__main__':
    main()
