"""Push dcmini's drive status into Home Assistant as sensor states every 5 minutes (REST /api/states).

One set per drive, named by where it is mounted: sensor.dcmini_drive_<slug>_health / _temperature / _used.
A drive seen before but now missing reports health "disconnected". Token: HASS_TOKEN in ~/.hermes/.env (owner's HA token).
Pushed states vanish if HA restarts, until the next push.
"""
import json, os, re, threading, time, urllib.request
from pathlib import Path

ENV = Path.home() / ".hermes/.env"
EVERY = 300
NICE = {"expansion": "Expansion 4TB drive", "seagate": "Backup Slim 1TB drive", "system": "dcmini SSD"}
_seen_file = None


def _token():
    try:
        for line in ENV.read_text().splitlines():
            if line.startswith("HASS_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"\'')
    except OSError:
        pass
    return None


def _url():
    try:
        for line in ENV.read_text().splitlines():
            if line.startswith("HASS_URL=") and line.split("=", 1)[1].strip():
                return line.split("=", 1)[1].strip().strip('"\'').rstrip("/")
    except OSError:
        pass
    return "http://127.0.0.1:8123"


def _put(tok, base, entity, state, attrs):
    req = urllib.request.Request(f"{base}/api/states/{entity}", method="POST",
                                 data=json.dumps({"state": state, "attributes": attrs}).encode(),
                                 headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=10).read()


def slug(d):
    mps = [p.get("mountpoint") for p in d.get("parts", []) if p.get("mountpoint")]
    if "/" in mps:
        return "system"
    for mp in mps:
        if mp.startswith("/mnt/"):
            return re.sub(r"[^a-z0-9]+", "_", mp[5:].lower())
    return re.sub(r"[^a-z0-9]+", "_", (d.get("model") or d["name"]).lower()).strip("_")


def push(status):
    tok = _token()
    if not tok:
        return
    base = _url()
    try:
        seen = json.loads(_seen_file.read_text())
    except (OSError, ValueError, AttributeError):
        seen = {}
    now = set()
    for d in status["disks"]:
        s, sl = d.get("smart") or {}, slug(d)
        now.add(sl)
        lv = [c["level"] for c in d["checks"]]
        health = "failing" if "bad" in lv else "warning" if "warn" in lv else "ok"
        name = NICE.get(sl) or seen.get(sl, {}).get("name") or (d.get("model") or d["name"])
        seen[sl] = {"name": name}
        part = max((p for p in d["parts"] if p.get("total")), key=lambda p: p["total"], default=None)
        base_attrs = {"model": d.get("model"), "device": "/dev/" + d["name"], "icon": "mdi:harddisk"}
        _put(tok, base, f"sensor.dcmini_drive_{sl}_health", health,
             {**base_attrs, "friendly_name": f"{name} health", "checks": [c["text"] for c in d["checks"]],
              "asleep": bool(d.get("power") and re.search("standby|sleep", d["power"])),
              "power_on_hours": s.get("power_on_hours"), "bad_sectors": sum(s.get(k) or 0 for k in ("reallocated", "pending", "uncorrectable"))})
        if s.get("temp") is not None:
            _put(tok, base, f"sensor.dcmini_drive_{sl}_temperature", s["temp"],
                 {**base_attrs, "friendly_name": f"{name} temperature", "unit_of_measurement": "°C",
                  "device_class": "temperature", "state_class": "measurement", "icon": "mdi:thermometer"})
        if part:
            _put(tok, base, f"sensor.dcmini_drive_{sl}_used", round(part["used"] * 100 / part["total"], 1),
                 {**base_attrs, "friendly_name": f"{name} used", "unit_of_measurement": "%", "state_class": "measurement",
                  "free_gb": round((part["total"] - part["used"]) / 1e9), "mountpoint": part.get("mountpoint"),
                  "icon": "mdi:chart-donut"})
    for sl, v in seen.items():
        if sl not in now:
            _put(tok, base, f"sensor.dcmini_drive_{sl}_health", "disconnected",
                 {"friendly_name": f"{v['name']} health", "icon": "mdi:harddisk-remove"})
    if _seen_file:
        _seen_file.write_text(json.dumps(seen))


def start(data_dir, get_status):
    global _seen_file
    _seen_file = Path(data_dir) / "ha_drives.json"

    def loop():
        time.sleep(30)
        while True:
            try:
                push(get_status())
            except Exception:
                pass
            time.sleep(EVERY)
    threading.Thread(target=loop, daemon=True).start()
