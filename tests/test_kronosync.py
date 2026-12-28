import json
import struct
import tempfile
import time
import unittest
from pathlib import Path

from kronosync import steam
from kronosync.core import Sync
from kronosync.lan import Identity, Network

SHORTCUTS = [("Test Game", 2**31 + 88), ("Zero Hours", 2**31 + 89)]


def key(name):
    return name.encode() + b"\x00"


def shortcut_file(shortcuts=SHORTCUTS):
    result = bytearray(b"\x00shortcuts\x00")
    for i, (name, appid) in enumerate(shortcuts):
        result += b"\x00" + key(str(i))
        result += b"\x02appid\x00" + struct.pack("<I", appid)
        result += b"\x01AppName\x00" + key(name)
        result += b"\x00tags\x00\x01" + key("0") + key("test") + b"\x08\x08"
    return bytes(result + b"\x08\x08")


def steam_home(root, playtime, *, shortcuts=SHORTCUTS, flatpak=False):
    location = ".var/app/com.valvesoftware.Steam/data/Steam" if flatpak else ".local/share/Steam"
    config = root / location / "userdata/20/config"
    config.mkdir(parents=True)
    (config / "shortcuts.vdf").write_bytes(shortcut_file(shortcuts))
    signed = SHORTCUTS[0][1] - 2**32
    local = config / "localconfig.vdf"
    local.write_text(
        '"UserLocalConfigStore"\n{\n"Software" { "Valve" { "Steam" {\n'
        '"apps" {\n'
        f'"{signed}" {{ "Playtime2wks" "12" "Playtime" "{playtime}" }}\n'
        f'"{SHORTCUTS[0][1]}" {{ "BadgeData" "0102" }}\n'
        '"570" { "Playtime" "900" }\n'
        '} } } }\n"other" "Keep \\"escaped\\" text" // keep comment\n}\n'
    )
    return local


def change_steam_minutes(config, old, new):
    content = config.read_bytes()
    before = f'"Playtime" "{old}"'.encode()
    assert content.count(before) == 1, content
    config.write_bytes(content.replace(before, f'"Playtime" "{new}"'.encode(), 1))


class SteamTest(unittest.TestCase):
    def test_signed_values_zero_hour_creation_and_byte_preservation(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            local = steam_home(home, 78, flatpak=True)
            profile, = steam.find_profiles(home)
            result = steam.scan(profile)
            self.assertEqual([row["minutes"] for row in result.entries], [78, 0])
            updated = steam.patch(result, {SHORTCUTS[0][1]: 20, SHORTCUTS[1][1]: 16})
            self.assertIn(b'"570" { "Playtime" "900" }', updated)
            self.assertIn(b'"Playtime2wks" "12"', updated)
            self.assertIn(b'// keep comment', updated)
            self.assertIn(b'"BadgeData" "0102"', updated)
            self.assertIn(b'"Keep \\"escaped\\" text"', updated)
            steam.commit(result, updated, lambda: False)
            self.assertEqual([row["minutes"] for row in steam.scan(profile).entries], [20, 16])
            self.assertEqual(local.read_bytes(), updated)

    def test_refuses_stale_snapshot_and_running_steam(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            file = steam_home(home, 20)
            profile, = steam.find_profiles(home)
            scanned = steam.scan(profile)
            changed = steam.patch(scanned, {SHORTCUTS[0][1]: 40})
            with self.assertRaises(steam.SteamBusy):
                steam.commit(scanned, changed, lambda: True)
            change_steam_minutes(file, 20, 21)
            with self.assertRaises(steam.SteamBusy):
                steam.commit(scanned, changed, lambda: False)
            self.assertEqual(steam.scan(profile).entries[0]["minutes"], 21)
            with self.assertRaises(steam.SteamError):
                steam.patch(scanned, {570: 1})


class Device:
    def __init__(self, root, name, playtime, shortcuts=SHORTCUTS):
        self.root = root
        self.file = steam_home(root, playtime, shortcuts=shortcuts)
        self.open = False
        self.identity = Identity(root)
        self.app = Sync(root, self.identity.id, name, root, running=lambda: self.open)
        self.app.refresh()
        self.network = Network(self.app, self.identity, 0, "127.0.0.1")

    def row(self, name="Test Game"):
        return next(row for row in self.app.rows() if row["name"] == name)

    def minutes(self):
        return steam.scan(self.app.profile).entries[0]["minutes"]


class SyncTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def device(self, name, minutes, shortcuts=SHORTCUTS):
        device = Device(self.directory / name, name, minutes, shortcuts)
        return device

    def pair_logical(self, a, b):
        a.app.set_peer(b.identity.id, {"name": b.app.config["name"]})
        b.app.set_peer(a.identity.id, {"name": a.app.config["name"]})
        self.exchange(a, b)

    def exchange(self, a, b):
        a.app.receive(b.identity.id, b.app.payload())
        b.app.receive(a.identity.id, a.app.payload())

    def test_first_setup_max_and_case_sensitive_filter(self):
        a = self.device("PC", 40)
        b = self.device("Deck", 101, SHORTCUTS + [("test game", 2**31 + 99)])
        self.pair_logical(a, b)
        self.assertTrue(a.row()["shared"])
        self.assertFalse(a.row("Zero Hours")["shared"])
        self.assertFalse(a.row("test game")["shared"])
        self.assertEqual(a.row()["highest"], 101)
        self.assertEqual(a.minutes(), 40)
        setup = a.app.view()["setup"]
        a.app.start({"mode": "highest", "preview": setup["preview"]})
        self.exchange(a, b)
        b.app.refresh()
        self.assertEqual([a.minutes(), b.minutes()], [101, 101])
        self.assertIsNone(a.row()["sum"])

    def test_steam_increase_carries_through_calibration_without_double_counting(self):
        a = self.device("PC", 130)
        b = self.device("Deck", 90)
        c = self.device("Steam Machine", 30)
        self.pair_logical(a, b)
        self.pair_logical(a, c)
        self.exchange(a, b)
        self.assertEqual(a.row()["sum"], 250)
        b.open = True
        a.app.start({"mode": "add", "preview": a.app.view()["setup"]["preview"]})
        self.exchange(a, b)
        self.exchange(a, c)
        b.app.refresh()
        c.app.refresh()
        self.assertEqual(b.minutes(), 90)
        self.assertEqual(b.app.view()["pending"]["Test Game"], 250)
        change_steam_minutes(b.file, 90, 115)
        b.app.refresh()
        self.assertEqual(b.app.view()["pending"]["Test Game"], 275)
        b.open = False
        b.app.refresh()
        for left, right in ((a, b), (a, c)):
            self.exchange(left, right)
            left.app.refresh()
            right.app.refresh()
        self.assertEqual([a.minutes(), b.minutes(), c.minutes()], [275, 275, 275])
        self.assertIsNone(a.row()["sum"])
        change_steam_minutes(c.file, 275, 292)
        c.app.refresh()
        self.exchange(a, c)
        a.app.refresh()
        self.exchange(a, b)
        b.app.refresh()
        self.assertEqual([a.minutes(), b.minutes(), c.minutes()], [292, 292, 292])
        backup = b.app.backups.get(b.app.backups.paths()[0].name)
        self.assertIn(c.identity.id, backup["data"]["devices"])
        self.assertNotIn("secret", json.dumps(backup))

    def test_offline_peer_cannot_revive_old_total_after_lower_edit(self):
        a, b = self.device("PC", 123), self.device("Deck", 123)
        self.pair_logical(a, b)
        a.app.calibrate({"name": "Test Game", "mode": "exact", "minutes": 14, "preview": a.row()["preview"]})
        self.assertEqual(a.minutes(), 14)
        self.assertEqual(b.minutes(), 123)
        change_steam_minutes(b.file, 123, 128)
        # A fresh daemon must recover the previous observation from JSON.
        b.app = Sync(b.root, b.identity.id, "Deck", b.root, running=lambda: b.open)
        b.app.refresh()
        self.exchange(a, b)
        b.app.refresh()
        self.exchange(a, b)
        a.app.refresh()
        self.assertEqual([a.minutes(), b.minutes()], [19, 19])

    def test_queued_max_rechecks_steam_before_write(self):
        a, b = self.device("PC", 130), self.device("Deck", 90)
        self.pair_logical(a, b)
        b.open = True
        a.app.start({"mode": "highest", "preview": a.app.view()["setup"]["preview"]})
        self.exchange(a, b)
        b.app.refresh()
        self.assertEqual(b.app.pending["Test Game"], 130)
        change_steam_minutes(b.file, 90, 141)
        b.open = False
        b.app.refresh()
        self.assertEqual(b.minutes(), 141)
        self.exchange(a, b)
        a.app.refresh()
        self.assertEqual(a.minutes(), 141)

    def test_duplicate_and_stale_preview_are_rejected(self):
        a = self.device("PC", 44)
        b = self.device("Deck", 22, SHORTCUTS + [("Test Game", 2**31 + 99)])
        self.pair_logical(a, b)
        self.assertTrue(a.row()["ambiguous"])
        with self.assertRaisesRegex(ValueError, "unique"):
            a.app.calibrate({"name": "Test Game", "mode": "exact", "minutes": 17, "preview": a.row()["preview"]})
        solo = self.device("Solo", 40)
        saved = solo.row()["preview"]
        change_steam_minutes(solo.file, 40, 41)
        with self.assertRaisesRegex(ValueError, "updated"):
            solo.app.calibrate({"name": "Test Game", "mode": "exact", "minutes": 1, "preview": saved})
        self.assertEqual(solo.minutes(), 41)

    def test_restore_issues_a_new_revision_across_devices(self):
        a, b = self.device("PC", 30), self.device("Deck", 50)
        self.pair_logical(a, b)
        snapshot = a.app.backups.create(a.app.state, "Test snapshot")
        a.app.calibrate({"name": "Test Game", "mode": "exact", "minutes": 90, "preview": a.row()["preview"]})
        self.exchange(a, b)
        b.app.refresh()
        self.assertEqual(b.minutes(), 90)
        a.app.restore(snapshot)
        self.exchange(a, b)
        b.app.refresh()
        self.assertEqual([a.minutes(), b.minutes()], [30, 30])

    def test_actual_pinned_https_peers_and_three_device_relay(self):
        a, b, c = self.device("PC", 40), self.device("Deck", 65), self.device("Steam Machine", 205)
        for device in (a, b, c):
            device.network.start()
            self.addCleanup(device.network.close)
        invite = a.network.make_invite()
        b.network.join(invite)
        with self.assertRaisesRegex(ValueError, "already used"):
            c.network.join(invite)
        c.network.join(a.network.make_invite())
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            b.network.request("127.0.0.1", a.network.port, "f" * 64, "/v1/sync", {})
        for _ in range(3):
            for device in (a, b, c):
                device.network.poll()
        self.assertEqual(set(b.row()["devices"]), {item.identity.id for item in (a, b, c)})
        a.app.start({"mode": "highest", "preview": a.app.view()["setup"]["preview"]})
        for _ in range(3):
            for device in (a, b, c):
                device.network.poll()
                device.app.refresh()
        self.assertEqual([a.minutes(), b.minutes(), c.minutes()], [205, 205, 205])


if __name__ == "__main__":
    unittest.main()
