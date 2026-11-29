"""Apps tab: every tile on the tailnet homepage, with its state and Start / Stop / Open, plus optional stop-when-idle.

The list comes from ~/homepage/index.html (homepage-add keeps it current), the local port from `tailscale serve status`,
and the service behind each port is discovered once (docker port binding, or the listening process's systemd unit) and
remembered in apps.json, so a stopped app can still be started. Owner overrides live in the same file ("override").
Only fixed commands run: docker start/stop <known container>, systemctl --user <known unit>, and the root helper's
allowlisted system units.
"""
import json, os, re, subprocess, threading, time, urllib.request
import alerts
from pathlib import Path

HOMEPAGE = Path.home() / "homepage/index.html"
HELPER = "/usr/local/sbin/cc-root"
SYSTEM_UNITS = {"file-swipe.service", "mail-swipe.service", "photo-swipe.service"}  # same allowlist as cc-root
# Never stoppable from the page: the things everything else depends on, and this page itself.
PROTECTED_PORTS = {8123, 8787, 8793, 8096, 8944, 8099}
OVERRIDES = {8123: {"kind": "docker", "containers": ["homeassistant"]},
             8787: {"kind": "system", "unit": "hermes.service"},
             8791: {"kind": "user", "unit": "qwen-image-web.service"}}  # Hermes WebUI: system unit, status only  # host-network container: no port binding to find

_lock = threading.RLock()
_data = None
_state = {"apps": {}}     # id -> {"backend":..., "idle_min": int|None, "last_active": ts}
_cache = {"at": 0, "val": None}
_log = None


class AppError(Exception):
    def __init__(self, msg, code=400):
        super().__init__(msg)
        self.code = code


def init(data_dir, log):
    global _data, _state, _log
    _data, _log = Path(data_dir), log
    try:
        _state = json.loads((_data / "apps.json").read_text())
    except (OSError, ValueError):
        _state = {"apps": {}}
    threading.Thread(target=_idle_loop, daemon=True).start()


def _save():
    tmp = _data / "apps.json.tmp"
    tmp.write_text(json.dumps(_state, indent=1))
    os.replace(tmp, _data / "apps.json")


def _run(cmd, timeout=20):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(cmd, 1, "", str(e))


def _tiles():
    try:
        html = HOMEPAGE.read_text()
    except OSError:
        return []
    out = []
    for url, name, label in re.findall(r'<a href="([^"]+)"><b>([^<]+)</b><span>([^<]*)</span></a>', html):
        m = re.match(r"https?://[^/:]+(?::(\d+))?", url)
        port = int(m.group(1)) if m and m.group(1) else 443
        out.append({"id": f"p{port}", "name": name.strip(), "url": url, "label": label, "ts_port": port})
    return out


def _serve_map():
    r = _run(["tailscale", "serve", "status", "--json"])
    try:
        web = json.loads(r.stdout).get("Web", {})
    except ValueError:
        return {}
    out = {}
    for hp, v in web.items():
        for h in v.get("Handlers", {}).values():
            m = re.match(r"https?://127\.0\.0\.1:(\d+)", h.get("Proxy") or "")
            if m:
                out[int(hp.rsplit(":", 1)[1])] = int(m.group(1))
    return out


def _containers():
    r = _run(["docker", "ps", "-a", "--format", "{{json .}}"])
    out = {}
    for line in r.stdout.splitlines():
        try:
            c = json.loads(line)
        except ValueError:
            continue
        labels = dict(x.split("=", 1) for x in (c.get("Labels") or "").split(",") if "=" in x)
        out[c["Names"]] = {"state": c.get("State"), "status": c.get("Status"), "ports": c.get("Ports", ""),
                           "project": labels.get("com.docker.compose.project")}
    return out


def _pid_for_port(port):
    """Own process holding the listening socket on port: socket inode from /proc/net/tcp*, then our /proc/<pid>/fd."""
    inodes = set()
    for f in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            for line in open(f).readlines()[1:]:
                x = line.split()
                if x[3] == "0A" and int(x[1].rsplit(":", 1)[1], 16) == port:
                    inodes.add(f"socket:[{x[9]}]")
        except OSError:
            pass
    if not inodes:
        return None
    me = os.getuid()
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            if os.stat(f"/proc/{d}").st_uid != me:
                continue
            for fd in os.listdir(f"/proc/{d}/fd"):
                if os.readlink(f"/proc/{d}/fd/{fd}") in inodes:
                    return int(d)
        except OSError:
            continue
    return None


def _listening_unit(port):
    """systemd unit of the process listening on 127.0.0.1:port (own processes only, which is all our user units)."""
    pid = _pid_for_port(port)
    if not pid:
        return None
    try:
        cg = Path(f"/proc/{pid}/cgroup").read_text()
    except OSError:
        return None
    u = re.findall(r"([A-Za-z0-9@._-]+\.service)", cg)
    if not u:
        return None
    return {"kind": "user" if "/user@" in cg else "system", "unit": u[-1]}


def _discover(local_port, containers, tiles_by_project):
    if local_port in OVERRIDES:
        return dict(OVERRIDES[local_port])
    for name, c in containers.items():
        if re.search(rf"(127\.0\.0\.1|0\.0\.0\.0|\[::\]):{local_port}->", c["ports"]):
            p = c["project"]
            if p and tiles_by_project.get(p, 0) <= 1:  # one tile for the whole compose project: control all of it
                return {"kind": "docker", "containers": sorted(n for n, x in containers.items() if x["project"] == p), "project": p}
            return {"kind": "docker", "containers": [name]}
    return _listening_unit(local_port)


def _up(port):
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2)
        return True
    except urllib.error.HTTPError:
        return True   # it answered
    except Exception:
        return False


def _conns(port):
    r = _run(["ss", "-Htn", "state", "established", f"( sport = :{port} )"], 5)
    return len([l for l in r.stdout.splitlines() if l.strip()])


def status(fresh=False):
    with _lock:
        if not fresh and _cache["val"] and time.time() - _cache["at"] < 3:
            return _cache["val"]
        tiles, smap, containers = _tiles(), _serve_map(), _containers()
        # how many tiles point into each compose project (decides per-container vs whole-project control)
        proj_tiles = {}
        for t in tiles:
            lp = smap.get(t["ts_port"], t["ts_port"])
            for n, c in containers.items():
                if c["project"] and re.search(rf":{lp}->", c["ports"]):
                    proj_tiles[c["project"]] = proj_tiles.get(c["project"], 0) + 1
        units_user, units_sys, apps, changed = [], [], [], False
        for t in tiles:
            st = _state["apps"].setdefault(t["id"], {})
            lp = smap.get(t["ts_port"], t["ts_port"])
            st["local_port"] = lp
            found = _discover(lp, containers, proj_tiles)
            if found and found != st.get("backend") and not st.get("override"):
                st["backend"], changed = found, True
            b = st.get("override") or st.get("backend")
            t.update(local_port=lp, backend=b, protected=lp in PROTECTED_PORTS or t["ts_port"] in PROTECTED_PORTS,
                     idle_min=st.get("idle_min"), last_active=st.get("last_active"))
            if b and b.get("kind") == "user":
                units_user.append(b["unit"])
            elif b and b.get("kind") == "system":
                units_sys.append(b["unit"])
            apps.append(t)
        ua = dict(zip(units_user, _run(["systemctl", "--user", "is-active", *units_user]).stdout.split())) if units_user else {}
        sa = dict(zip(units_sys, _run(["systemctl", "is-active", *units_sys]).stdout.split())) if units_sys else {}
        for t in apps:
            b = t["backend"] or {}
            if b.get("kind") == "docker":
                states = [containers.get(n, {}).get("state", "missing") for n in b["containers"]]
                t["state"] = "running" if all(s == "running" for s in states) else "stopped" if all(s != "running" for s in states) else "partial"
                t["detail"] = ", ".join(f"{n}: {containers.get(n, {}).get('status', 'missing')}" for n in b["containers"])
            elif b.get("kind") in ("user", "system"):
                s = (ua if b["kind"] == "user" else sa).get(b["unit"], "unknown")
                t["state"] = "running" if s == "active" else "starting" if s in ("activating", "reloading") else "stopped"
                t["detail"] = f"{b['unit']} ({'user' if b['kind'] == 'user' else 'system'} service): {s}"
            else:
                t["state"], t["detail"] = ("running" if _up(t["local_port"]) else "unknown"), "service not identified yet"
            t["answering"] = _up(t["local_port"]) if t["state"] in ("running", "starting", "partial", "unknown") else False
            t["controllable"] = bool(b) and (b.get("kind") != "system" or b["unit"] in SYSTEM_UNITS)
        if changed:
            _save()
        val = {"apps": apps, "at": time.time()}
        _cache.update(at=time.time(), val=val)
        return val


def _do(app, verb):
    b = app["backend"]
    if b["kind"] == "docker":
        r = _run(["docker", verb, *b["containers"]], 120)
    elif b["kind"] == "user":
        r = _run(["systemctl", "--user", verb, b["unit"]], 120)
    elif b["unit"] in SYSTEM_UNITS:
        if not os.path.exists(HELPER):
            raise AppError("This one is a system service: install the root helper first (deploy/dcmini-root).", 503)
        r = _run(["sudo", "-n", HELPER, "unit", verb, b["unit"]], 120)
    else:
        raise AppError("This app's service can't be controlled from here.", 409)
    if r.returncode:
        raise AppError((r.stderr or r.stdout or "failed").strip()[-200:], 502)


def act(body):
    if not isinstance(body, dict):
        raise AppError("Bad request.")
    verb, aid = body.get("action"), str(body.get("id", ""))
    app = next((a for a in status(fresh=True)["apps"] if a["id"] == aid), None)
    if not app:
        raise AppError("Unknown app.", 404)
    if verb == "idle":
        m = body.get("minutes")
        if m is not None and (not isinstance(m, int) or not 5 <= m <= 1440):
            raise AppError("Idle minutes must be 5–1440, or off.")
        if app["protected"] and m is not None:
            raise AppError("This app is always on.", 409)
        with _lock:
            _state["apps"][aid]["idle_min"] = m
            _state["apps"][aid]["last_active"] = time.time()
            _save()
        _log("app-idle", app["name"], f"{m} min" if m else "off")
        return {"ok": True}
    if verb not in ("start", "stop", "restart"):
        raise AppError("Unknown action.")
    if not app["controllable"]:
        raise AppError("This app's service can't be controlled from here.", 409)
    if verb == "stop" and app["protected"]:
        raise AppError(f"{app['name']} is always on (other things depend on it).", 409)
    if verb == "stop" and not body.get("confirm"):
        raise AppError("Confirm first.")
    _do(app, verb)
    with _lock:
        _state["apps"][aid]["last_active"] = time.time()
        _save()
        _cache["val"] = None
    _log("app-" + verb, app["name"], "ok")
    return {"ok": True}


def _idle_loop():
    while True:
        time.sleep(60)
        try:
            for a in status(fresh=True)["apps"]:
                st = _state["apps"].get(a["id"], {})
                if a["protected"]:  # always-on apps: alert after 10 min not answering, and when back
                    if a["answering"]:
                        st.pop("down_since", None)
                        alerts.clear("app:" + a["id"], f"🟢 **{a['name']}** is answering again.")
                    else:
                        st.setdefault("down_since", time.time())
                        if time.time() - st["down_since"] > 600:
                            alerts.raise_("app:" + a["id"], f"🔴 **{a['name']} is down** for {int((time.time() - st['down_since']) // 60)} min "
                                          f"({a['detail'][:120]}). Control Centre → Apps.")
                if a["state"] != "running":
                    continue
                if _conns(a["local_port"]):
                    st["last_active"] = time.time()
                    continue
                st.setdefault("last_active", time.time())
                m = st.get("idle_min")
                if m and not a["protected"] and a["controllable"] and time.time() - st["last_active"] > m * 60:
                    _do(a, "stop")
                    _log("app-idle-stop", a["name"], f"no visitors for {m} min")
            with _lock:
                _save()
        except Exception:
            pass
