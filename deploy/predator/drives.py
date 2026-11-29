"""Drives tab: health, temperature, sleep and usage of dcmini's disks.

Unprivileged: lsblk, df, /proc/diskstats, kernel log (adm group). Root-only reads (SMART, power state) and the few actions
go through /usr/local/sbin/cc-root via `sudo -n` (deploy/dcmini-root). SMART is read with `-n standby`, so a sleeping drive
is never woken just to be checked: the last reading is kept instead.
"""
import json, os, re, shutil, subprocess, threading, time
import alerts
from pathlib import Path

HELPER = "/usr/local/sbin/cc-root"
DISK_RE = re.compile(r"^(sd[a-z]|nvme[0-9]n[0-9])$")
SMART_EVERY = 6 * 3600       # background check interval (skipped while a drive sleeps)
TEMP_OK, TEMP_WARN = 45, 50  # °C: ≤45 fine, 46-50 warm, >50 hot

_lock = threading.Lock()
_data_dir = None
_history = {}   # serial -> {"smart": {...last summary...}, "at": ts, "first": {...}, "log": [[ts, temp, realloc, pending]]}
_io_prev = {}   # name -> (t, read_sectors, write_sectors)


class DriveError(Exception):
    def __init__(self, msg, code=400):
        super().__init__(msg)
        self.code = code


def init(data_dir):
    global _data_dir, _history
    _data_dir = Path(data_dir)
    try:
        _history = json.loads((_data_dir / "drives.json").read_text())
    except (OSError, ValueError):
        _history = {}
    threading.Thread(target=_loop, daemon=True).start()


def _save():
    if _data_dir:
        tmp = _data_dir / "drives.json.tmp"
        tmp.write_text(json.dumps(_history))
        os.replace(tmp, _data_dir / "drives.json")


def helper_ready():
    return os.path.exists(HELPER) and subprocess.run(["sudo", "-n", "-l", HELPER], capture_output=True).returncode == 0


def _helper(*args, timeout=150):
    if not os.path.exists(HELPER):
        raise DriveError("Root helper not installed: run  sudo sh ~/predator-control/deploy/dcmini-root/install.sh", 503)
    r = subprocess.run(["sudo", "-n", HELPER, *args], capture_output=True, text=True, timeout=timeout)
    try:
        return json.loads(r.stdout)
    except ValueError:
        raise DriveError((r.stderr or "helper failed").strip()[-200:], 502)


def _disks():
    out = subprocess.run(["lsblk", "-J", "-b", "-o", "NAME,PATH,SIZE,TYPE,TRAN,MODEL,SERIAL,ROTA,FSTYPE,LABEL,MOUNTPOINT,UUID"],
                         capture_output=True, text=True, timeout=10).stdout
    return [d for d in json.loads(out)["blockdevices"] if d["type"] == "disk" and DISK_RE.match(d["name"])]


def _fstab():
    try:
        rows = [l.split() for l in open("/etc/fstab") if l.strip() and not l.lstrip().startswith("#")]
    except OSError:
        return {}
    return {r[0].split("=", 1)[1]: r[1] for r in rows if len(r) > 1 and r[0].startswith("UUID=")}


def _io(name):
    try:
        for line in open("/proc/diskstats"):
            f = line.split()
            if f[2] == name:
                now, rd, wr = time.monotonic(), int(f[5]), int(f[9])
                prev = _io_prev.get(name)
                _io_prev[name] = (now, rd, wr)
                rate = None
                if prev and now > prev[0]:
                    dt = now - prev[0]
                    rate = {"read_bps": (rd - prev[1]) * 512 / dt, "write_bps": (wr - prev[2]) * 512 / dt}
                return {"read_total": rd * 512, "write_total": wr * 512, "rate": rate, "busy_ms": int(f[12])}
    except OSError:
        pass
    return None


def _usb_events():
    """Recent USB resets/disconnects of storage in the kernel log: a sign of a weak hub, cable or power supply."""
    try:
        txt = subprocess.run(["journalctl", "-k", "--since", "-7d", "--no-pager", "-o", "short-iso", "-q"],
                             capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    pat = re.compile(r"(reset (high|super)-speed USB device|USB disconnect|I/O error, dev sd|uas_eh_abort|device offline)", re.I)
    hits = [l for l in txt.splitlines() if pat.search(l)]
    return {"count": len(hits), "last": hits[-5:]}


def _summary(sm):
    """Pick the fields that matter from smartctl -j -a."""
    if not isinstance(sm, dict) or "error" in sm and "smart_status" not in sm:
        return {"available": False, "error": (sm or {}).get("error", "no data")}
    if sm.get("smartctl", {}).get("exit_status", 0) & 2 and "smart_status" not in sm:
        msgs = " ".join(m.get("string", "") for m in sm.get("smartctl", {}).get("messages", []))
        if "STANDBY" in msgs.upper() or "SLEEP MODE" in msgs.upper():
            return {"available": False, "asleep": True}
        return {"available": False, "error": msgs[-200:] or "SMART not readable through this USB bridge"}
    if sm.get("limited"):
        return {"available": True, "limited": True, "passed": sm["smart_status"]["passed"]}
    attrs = {a["name"]: a for a in sm.get("ata_smart_attributes", {}).get("table", [])}

    def raw(*names):
        for n in names:
            if n in attrs:
                return attrs[n]["raw"]["value"]
        return None
    nv = sm.get("nvme_smart_health_information_log", {})
    worst = [a["name"] for a in attrs.values() if a.get("when_failed")]
    return {
        "available": True,
        "passed": sm.get("smart_status", {}).get("passed"),
        "temp": sm.get("temperature", {}).get("current"),
        "power_on_hours": sm.get("power_on_time", {}).get("hours"),
        "power_cycles": sm.get("power_cycle_count"),
        "reallocated": raw("Reallocated_Sector_Ct"),
        "pending": raw("Current_Pending_Sector"),
        "uncorrectable": raw("Offline_Uncorrectable", "Reported_Uncorrect"),
        "crc_errors": raw("UDMA_CRC_Error_Count"),
        "load_cycles": raw("Load_Cycle_Count"),
        "start_stops": raw("Start_Stop_Count"),
        "failing_attrs": worst,
        "nvme_used_pct": nv.get("percentage_used"),
        "nvme_media_errors": nv.get("media_errors"),
        "firmware": sm.get("firmware_version"),
        "capacity": sm.get("user_capacity", {}).get("bytes"),
    }


def check_smart(name, wake=False):
    if not DISK_RE.match(name or ""):
        raise DriveError("Unknown disk.")
    serial = next((d.get("serial") or d["name"] for d in _disks() if d["name"] == name), None)
    if serial is None:
        raise DriveError("Unknown disk.")
    s = _summary(_helper("smart", name, *(["wake"] if wake else [])))
    with _lock:
        h = _history.setdefault(serial, {"log": []})
        if s.get("available"):
            prev = h.get("smart") or {}
            h["smart"], h["at"] = s, time.time()
            if not s.get("limited") and not any((h.get("first") or {}).values()):
                h["first"] = {k: s.get(k) for k in ("reallocated", "pending", "uncorrectable", "crc_errors")}
            _alerts(serial, name, s, prev)
            h["log"] = (h["log"] + [[int(time.time()), s.get("temp"), s.get("reallocated"), s.get("pending")]])[-500:]
        elif s.get("asleep"):
            h["asleep_at"] = time.time()
        else:
            h["error"] = s.get("error")
        _save()
    return s


def _alerts(serial, name, s, prev):
    label = next(((d.get("model") or name).strip() for d in _disks() if d["name"] == name), name)
    if s.get("passed") is False or s.get("failing_attrs"):
        alerts.raise_("smart-fail:" + serial, f"🔴 **{label} ({name}) reports SMART FAILURE.** Copy its data off now.")
    if s.get("limited"):
        return
    bad = sum(s.get(k) or 0 for k in ("reallocated", "pending", "uncorrectable"))
    was = sum(prev.get(k) or 0 for k in ("reallocated", "pending", "uncorrectable")) if prev and not prev.get("limited") else None
    if was is not None and bad > was:
        alerts.raise_(f"sectors:{serial}:{bad}", f"🟠 **{label}: bad sectors went from {was} to {bad}.** "
                      "Back it up; a growing count means the drive is wearing out.")
    t = s.get("temp")
    if t is not None and t > 50:
        alerts.raise_("temp:" + serial, f"🟠 **{label} is {t}°C** (aim 30–45). Give it airflow; don't stack drives.")
    elif t is not None and t <= 45:
        alerts.clear("temp:" + serial, f"🟢 {label} cooled to {t}°C.")
    crc, crc_was = s.get("crc_errors"), (prev or {}).get("crc_errors")
    if crc is not None and crc_was is not None and crc >= crc_was + 3:
        alerts.raise_(f"crc:{serial}:{crc}", f"🟠 **{label}: USB link errors rose {crc_was} → {crc}.** Try another cable or port.")


_usb_seen = {"last": None}


def _usb_alert():
    """New USB resets / disk I/O errors in the kernel log since the last look (disconnects are alerted by drive-hook)."""
    ev = _usb_events() or {}
    lines = [l for l in ev.get("last", []) if "USB disconnect" not in l]
    newest = lines[-1] if lines else None
    if _usb_seen["last"] is not None and newest and newest != _usb_seen["last"]:
        alerts.raise_("usb:" + newest[:32], "🟠 **USB storage trouble on dcmini:** `" + newest[-160:] + "`. "
                      "Often a weak hub, cable or power adapter. Control Centre → Drives.")
    _usb_seen["last"] = newest or ""


def _loop():
    time.sleep(60)
    while True:
        try:
            alerts.check_space()
            _usb_alert()
        except Exception:
            pass
        if os.path.exists(HELPER):
            for d in _disks():
                last = _history.get(d.get("serial") or d["name"], {}).get("at", 0)
                if time.time() - last > SMART_EVERY:
                    try:
                        check_smart(d["name"])
                    except Exception:
                        pass
        time.sleep(1800)


def _verdict(d):
    """Plain-language checks against the owner's drive-care list."""
    s, checks = d.get("smart") or {}, []
    if s.get("available") or s.get("passed") is not None:
        if s.get("passed") is False or s.get("failing_attrs"):
            checks.append(("bad", "SMART reports a failure: copy the data off this drive now"))
        elif (s.get("reallocated") or 0) > 0 or (s.get("pending") or 0) > 0 or (s.get("uncorrectable") or 0) > 0:
            checks.append(("warn", f"Bad sectors: {s.get('reallocated') or 0} remapped, {s.get('pending') or 0} pending. Back up; watch for growth"))
        elif s.get("limited"):
            checks.append(("ok", "Health flag OK (this USB case hides temperature and sector counts)"))
        else:
            checks.append(("ok", "SMART health passed, no bad sectors"))
        grown = d.get("grown") or {}
        if any(v for v in grown.values()):
            checks.append(("bad", "Errors grew since first check: " + ", ".join(f"{k} +{v}" for k, v in grown.items() if v)))
        t = s.get("temp")
        if t is not None:
            checks.append(("ok" if t <= TEMP_OK else "warn" if t <= TEMP_WARN else "bad",
                           f"Temperature {t}°C (aim 30–45)" + ("" if t <= TEMP_OK else ": improve airflow, don't stack drives")))
        if (s.get("crc_errors") or 0) > 0:
            checks.append(("warn", f"{s['crc_errors']} link (CRC) errors: try another cable/port"))
    elif d.get("rota"):
        checks.append(("warn", "No SMART reading yet" + (" (drive asleep; press Check)" if (d.get("smart") or {}).get("asleep") else "")))
    if d.get("rota") and d.get("tran") == "usb":
        sd = d.get("spindown_min")
        if sd is None:
            checks.append(("warn", "Spin-down not set: set 15–30 minutes"))
        elif sd == 0:
            checks.append(("warn", "Spin-down off: drive never sleeps"))
        elif 15 <= sd <= 30:
            checks.append(("ok", f"Spins down after {sd} min idle"))
        else:
            checks.append(("warn", f"Spins down after {sd} min (suggest 15–30)"))
        if d.get("power") and "active" in d["power"]:
            checks.append(("info", "Spinning now: don't move or bump it (use Safe eject first)"))
    return [{"level": l, "text": t} for l, t in checks]


def status(probe_power=True):
    ready = helper_ready()
    spin = {}
    if ready:
        try:
            for k, v in (_helper("spindown-show").get("disks") or {}).items():
                spin[os.path.realpath(k if k.startswith("/") else "/dev/" + k).rsplit("/", 1)[-1]] = v // 60
        except Exception:
            pass
    fstab, out = _fstab(), []
    for d in _disks():
        serial = d.get("serial") or d["name"]
        h = _history.get(serial, {})
        parts = []
        for p in d.get("children") or []:
            mp = p.get("mountpoint")
            u = shutil.disk_usage(mp) if mp and os.path.ismount(mp) else None
            parts.append({"name": p["name"], "fstype": p.get("fstype"), "label": p.get("label"), "size": p.get("size"),
                          "mountpoint": mp, "fstab": fstab.get(p.get("uuid") or ""),
                          "used": u.used if u else None, "total": u.total if u else None})
        power = None
        if ready and probe_power and d.get("rota"):
            try:
                power = _helper("power", d["name"], timeout=15).get("state")
            except Exception:
                power = None
        first, last = h.get("first") or {}, h.get("smart") or {}
        grown = {k: (last.get(k) or 0) - (first.get(k) or 0) for k in first if last.get(k) is not None and first.get(k) is not None}
        item = {"name": d["name"], "model": (d.get("model") or "").strip(), "serial": serial, "size": d["size"],
                "tran": d.get("tran"), "rota": bool(d.get("rota")), "parts": parts, "io": _io(d["name"]),
                "power": power, "spindown_min": spin.get(d["name"]), "smart": last or None,
                "smart_at": h.get("at"), "asleep_at": h.get("asleep_at"), "smart_error": h.get("error"),
                "grown": {k: v for k, v in grown.items() if v > 0}, "temps": [r[1] for r in h.get("log", [])[-48:] if r[1] is not None]}
        item["checks"] = _verdict(item)
        out.append(item)
    return {"helper": ready, "disks": out, "usb_events": _usb_events(), "at": time.time()}


def act(body):
    if not isinstance(body, dict):
        raise DriveError("Bad request.")
    a, name = body.get("action"), str(body.get("disk", ""))
    names = {d["name"]: d for d in _disks()}
    if a == "mount":
        mp = str(body.get("mountpoint", ""))
        if not re.match(r"^/mnt/[A-Za-z0-9._-]+$", mp):
            raise DriveError("Bad mount point.")
        return _helper("mount", mp)
    if name not in names:
        raise DriveError("Unknown disk.")
    if a == "check":
        return {"ok": True, "smart": check_smart(name, wake=bool(body.get("wake")))}
    if a == "spindown":
        m = body.get("minutes")
        if not isinstance(m, int) or not 0 <= m <= 240:
            raise DriveError("Minutes must be 0–240.")
        return _helper("spindown", name, str(m))
    if a in ("sleep", "eject"):
        if not body.get("confirm"):
            raise DriveError("Confirm first.")
        if any((p.get("mountpoint") or "") in ("/", "/boot", "/boot/efi") for p in names[name].get("children") or []):
            raise DriveError("That is the system disk.")
        return _helper(a, name)
    raise DriveError("Unknown action.")
