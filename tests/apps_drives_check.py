"""Apps / Drives input checks and the root helper's parsing; nothing here changes either machine."""
import importlib.machinery, importlib.util, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import alerts, apps, drives

loader = importlib.machinery.SourceFileLoader("cc_root", str(ROOT / "deploy/dcmini-root/cc-root"))
spec = importlib.util.spec_from_loader("cc_root", loader)
cc = importlib.util.module_from_spec(spec)
loader.exec_module(cc)

FAKE = [{"id": "p8095", "name": "Habits", "url": "x", "local_port": 8095, "protected": False, "controllable": True,
         "state": "running", "backend": {"kind": "docker", "containers": ["beaverhabits"]}},
        {"id": "p8123", "name": "HA", "url": "x", "local_port": 8123, "protected": True, "controllable": True,
         "state": "running", "backend": {"kind": "docker", "containers": ["homeassistant"]}},
        {"id": "p8787", "name": "Hermes", "url": "x", "local_port": 8787, "protected": True, "controllable": False,
         "state": "running", "backend": {"kind": "system", "unit": "hermes.service"}}]


class Apps(unittest.TestCase):
    def setUp(self):
        apps._data, apps._log = Path(tempfile.mkdtemp()), lambda *a: None
        apps._state = {"apps": {a["id"]: {} for a in FAKE}}
        self.p = patch.object(apps, "status", return_value={"apps": FAKE})
        self.p.start()
        self.run_ = patch.object(apps, "_run")
        self.r = self.run_.start()
        self.r.return_value.returncode = 0

    def tearDown(self):
        self.p.stop(); self.run_.stop()

    def test_refusals(self):
        for body, code in [({"id": "p8123", "action": "stop", "confirm": True}, 409),   # protected
                           ({"id": "p8787", "action": "restart"}, 409),                    # not controllable
                           ({"id": "p8095", "action": "stop"}, 400),                       # unconfirmed
                           ({"id": "p8095", "action": "rm"}, 400),
                           ({"id": "nope", "action": "start"}, 404),
                           ({"id": "p8095", "action": "idle", "minutes": 2}, 400),
                           ({"id": "p8123", "action": "idle", "minutes": 30}, 409)]:
            with self.subTest(body=body), self.assertRaises(apps.AppError) as e:
                apps.act(body)
            self.assertEqual(e.exception.code, code)
        self.r.assert_not_called()

    def test_fixed_commands(self):
        apps.act({"id": "p8095", "action": "stop", "confirm": True})
        self.assertEqual(self.r.call_args[0][0], ["docker", "stop", "beaverhabits"])
        apps.act({"id": "p8123", "action": "restart"})
        self.assertEqual(self.r.call_args[0][0], ["docker", "restart", "homeassistant"])
        apps.act({"id": "p8095", "action": "idle", "minutes": 30})
        self.assertEqual(apps._state["apps"]["p8095"]["idle_min"], 30)


class Drives(unittest.TestCase):
    def test_refusals(self):
        disks = [{"name": "sda", "children": [{"mountpoint": "/mnt/x"}]}, {"name": "nvme0n1", "children": [{"mountpoint": "/"}]}]
        with patch.object(drives, "_disks", return_value=disks), patch.object(drives, "_helper") as h:
            for body in [{"action": "check", "disk": "sda;id"}, {"action": "eject", "disk": "sda"},
                         {"action": "eject", "disk": "nvme0n1", "confirm": True}, {"action": "spindown", "disk": "sda", "minutes": 999},
                         {"action": "spindown", "disk": "sda", "minutes": "20"}, {"action": "mount", "mountpoint": "/etc"},
                         {"action": "format", "disk": "sda"}]:
                with self.subTest(body=body), self.assertRaises(drives.DriveError):
                    drives.act(body)
            h.assert_not_called()
            drives.act({"action": "spindown", "disk": "sda", "minutes": 20})
            h.assert_called_with("spindown", "sda", "20")

    def test_verdicts(self):
        v = drives._verdict({"rota": True, "tran": "usb", "spindown_min": 20, "power": "standby",
                             "smart": {"available": True, "passed": True, "temp": 52, "reallocated": 3, "pending": 0}})
        levels = {c["text"].split()[0]: c["level"] for c in v}
        self.assertEqual(levels["Bad"], "warn"); self.assertEqual(levels["Temperature"], "bad"); self.assertEqual(levels["Spins"], "ok")


class Alerts(unittest.TestCase):
    def test_dedup_and_resolve(self):
        alerts.init(tempfile.mkdtemp())
        with patch.object(alerts, "_send") as send:
            alerts.raise_("k", "down"); alerts.raise_("k", "down")
            self.assertEqual(send.call_count, 1)
            alerts.clear("k", "up"); alerts.clear("k", "up")
            self.assertEqual(send.call_count, 2)
            drives._alerts("S1", "sdz", {"available": True, "passed": True, "temp": 55, "reallocated": 4, "pending": 0,
                                         "uncorrectable": 0, "crc_errors": 9},
                           {"available": True, "reallocated": 1, "pending": 0, "uncorrectable": 0, "crc_errors": 2})
            texts = " ".join(c.args[0] for c in send.call_args_list[2:])
            for word in ("bad sectors went from 1 to 4", "55°C", "link errors rose 2 → 9"):
                self.assertIn(word, texts)


class Helper(unittest.TestCase):
    def test_parse_and_patterns(self):
        self.assertEqual(cc.parse("-i 0 -a /dev/disk/by-id/usb-A -i 1200 -a sdb -i 0"), {"/dev/disk/by-id/usb-A": 1200, "sdb": 0})
        for bad in ["sda1", "../sda", "sda;x", "", "md0"]:
            self.assertIsNone(cc.DISK.match(bad))
        self.assertEqual(cc.UNITS, apps.SYSTEM_UNITS)


if __name__ == "__main__":
    unittest.main()
