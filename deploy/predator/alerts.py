"""Discord alerts for crucial events, through `hermes send` (no LLM, works without the gateway).

Each alert has a key; the same key is not sent again for REPEAT_H hours, and a "resolved" message goes out once when the
condition clears. Drive disconnect/reconnect alerts come from /usr/local/sbin/drive-hook (instant, udev-driven), not here.
"""
import json, os, shutil, subprocess, threading, time
from pathlib import Path

TARGET = os.environ.get("CC_ALERT_TARGET", "discord:dcmini-global")
HERMES = str(Path.home() / ".local/bin/hermes")
REPEAT_H = 12

_lock = threading.Lock()
_file = None
_state = {}   # key -> {"since": ts, "sent": ts, "text": str}


def init(data_dir):
    global _file, _state
    _file = Path(data_dir) / "alerts.json"
    try:
        _state = json.loads(_file.read_text())
    except (OSError, ValueError):
        _state = {}


def _send(text):
    try:
        subprocess.run([HERMES, "send", "-q", "-t", TARGET, text], capture_output=True, timeout=45)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _save():
    if _file:
        tmp = _file.with_suffix(".tmp")
        tmp.write_text(json.dumps(_state))
        os.replace(tmp, _file)


def raise_(key, text):
    """Condition is true now: alert unless already alerted for it in the last REPEAT_H hours."""
    with _lock:
        s = _state.get(key)
        now = time.time()
        if s and now - s["sent"] < REPEAT_H * 3600:
            return
        _state[key] = {"since": (s or {}).get("since", now), "sent": now, "text": text}
        _save()
    _send(text)


def clear(key, text=None):
    """Condition is false now: if we had alerted for it, say it's resolved (once)."""
    with _lock:
        s = _state.pop(key, None)
        if s is None:
            return
        _save()
    if text:
        _send(text)


def active():
    return {k: v["text"] for k, v in _state.items()}


def check_space():
    """Any mounted filesystem we care about over 90% (95% = red)."""
    for mp in ("/", "/mnt/expansion", "/mnt/seagate"):
        if not os.path.ismount(mp):
            continue
        u = shutil.disk_usage(mp)
        pct = u.used * 100 // u.total
        key = "space:" + mp
        if pct >= 90:
            raise_(key, f"{'🔴' if pct >= 95 else '🟠'} **Disk {mp} is {pct}% full** ({u.free / 1e9:.0f} GB free). "
                        "Control Centre → Drives.")
        elif pct < 88:
            clear(key, f"🟢 Disk {mp} back to {pct}% full.")
