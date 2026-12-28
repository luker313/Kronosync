"""Keep Steam observations, calibration revisions, and LAN snapshots separate."""

import hashlib
import json
import logging
import secrets
import time
from collections import Counter, defaultdict
from copy import deepcopy
from pathlib import Path
from threading import Event, RLock

from . import steam
from .storage import Backups, load_json, save_json

LOG = logging.getLogger(__name__)
MAX_MINUTES = steam.MAX_MINUTES
PROTOCOL = 1
MAX_DEVICES = 64
MAX_SHORTCUTS = 10_000
DIGEST_CHARS = frozenset("0123456789abcdef")


def valid_id(value):
    return isinstance(value, str) and len(value) == 64 and set(value) <= DIGEST_CHARS


def integer(value, limit=MAX_MINUTES):
    return type(value) is int and 0 <= value <= limit


def valid_name(name):
    return isinstance(name, str) and 0 < len(name) <= 512 and "\x00" not in name


def digest(data):
    return hashlib.sha256(data).hexdigest()


def epoch(edit):
    return f'{edit["version"]}:{edit["owner"]}' if edit else ""


def empty_state():
    return {
        "schema": PROTOCOL, "started": False, "devices": {}, "edits": {},
        "merged": [], "tracking": {}, "local_shortcuts": [],
    }


def validate_report(report):
    if not isinstance(report, dict) or not valid_name(report.get("name")):
        raise ValueError("Invalid device snapshot.")
    if not integer(report.get("version"), 2**63 - 1):
        raise ValueError("Invalid snapshot revision.")
    items = report.get("games")
    if not isinstance(items, list) or len(items) > MAX_SHORTCUTS:
        raise ValueError("Too many shortcuts in a device snapshot.")
    games = []
    for game in items:
        if not isinstance(game, dict) or not valid_name(game.get("name")):
            raise ValueError("Invalid shortcut name.")
        name, minutes = game["name"], game.get("minutes")
        earned, source, generation = game.get("earned"), game.get("source"), game.get("epoch")
        if not integer(minutes) or not integer(earned, 2**53 - 1):
            raise ValueError("Invalid reported playtime.")
        if not isinstance(source, str) or len(source) != 24 or not set(source) <= DIGEST_CHARS:
            raise ValueError("Invalid shortcut source.")
        if not isinstance(generation, str) or len(generation) > 90:
            raise ValueError("Invalid playtime revision.")
        games.append({"name": name, "minutes": minutes, "earned": earned,
                      "source": source, "epoch": generation})
    return {"name": report["name"], "version": report["version"], "games": games}


def validate_edit(edit):
    if not isinstance(edit, dict) or not valid_id(edit.get("owner")):
        raise ValueError("Invalid calibration owner.")
    if not integer(edit.get("version"), 2**63 - 2) or not integer(edit.get("minutes")):
        raise ValueError("Invalid calibration revision or playtime.")
    samples = edit.get("samples")
    if not isinstance(samples, dict) or len(samples) > MAX_DEVICES:
        raise ValueError("Invalid calibration samples.")
    clean = {}
    for device, value in samples.items():
        if not valid_id(device) or not isinstance(value, list) or len(value) != 2:
            raise ValueError("Invalid calibration source.")
        source, earned = value
        if (not isinstance(source, str) or len(source) != 24
                or not set(source) <= DIGEST_CHARS or not integer(earned, 2**53 - 1)):
            raise ValueError("Invalid calibration observation.")
        clean[device] = [source, earned]
    return {"version": edit["version"], "owner": edit["owner"],
            "minutes": edit["minutes"], "samples": clean}


class Sync:
    def __init__(self, directory, device_id, name, home, roots=(), running=steam.steam_running):
        self.directory = Path(directory)
        self.device_id = device_id
        self.home, self.roots, self.running = home, roots, running
        self.lock = RLock()
        self.wake = Event()
        self.profile_path = self.directory / "settings.json"
        self.state_path = self.directory / "playtimes.json"
        self.journal_path = self.directory / "pending-write.json"
        self.backups = Backups(self.directory / "backups")
        self.config = {
            "name": name, "auto_sync": True, "discover": True, "profile": "",
            "peers": {}, "blocked": [],
        }
        self.config.update(load_json(self.profile_path, {}))
        self.state = self.load_state()
        self.profile = None
        self.profiles = []
        self.profile_check = 0.0
        self.cache = None
        self.steam_open = False
        self.error = ""
        self.net_error = ""
        self.pending = {}
        self.manual_pending = False
        self.online = {}
        self.demo = False

    def load_state(self):
        try:
            data = load_json(self.state_path, empty_state())
            if data.get("schema") != PROTOCOL:
                raise ValueError("Unsupported playtimes.json schema.")
            return data
        except (ValueError, AttributeError):
            for item in self.backups.history():
                data = self.backups.get(item["name"])["data"]
                if data.get("schema") == PROTOCOL:
                    LOG.warning("Recovered playtime state from %s", item["name"])
                    save_json(self.state_path, data)
                    return data
            raise ValueError("playtimes.json could not be read and no backup is available.")

    def save(self):
        save_json(self.state_path, self.state)

    def save_config(self):
        save_json(self.profile_path, self.config)

    def peer_config(self):
        with self.lock:
            return deepcopy(self.config["peers"])

    def set_peer(self, device, data):
        with self.lock:
            if device not in self.config["peers"] and len(self.config["peers"]) >= MAX_DEVICES - 1:
                raise ValueError("This device already has the maximum number of direct peers.")
            self.config["peers"][device] = data
            self.config["blocked"] = [key for key in self.config["blocked"] if key != device]
            self.save_config()
        self.wake.set()

    def update_peer_address(self, device, secret, address, port):
        with self.lock:
            peer = self.config["peers"].get(device)
            if peer and peer["secret"] == secret:
                peer.update(address=address, port=port)
                self.save_config()

    def forget(self, device):
        with self.lock:
            if not valid_id(device) or device == self.device_id:
                raise ValueError("Choose a remote device.")
            self.config["peers"].pop(device, None)
            if device not in self.config["blocked"]:
                self.config["blocked"].append(device)
            self.save_config()
            if self.state["devices"].pop(device, None) is not None:
                self.save()

    def payload(self):
        with self.lock:
            return deepcopy({
                "protocol": PROTOCOL, "started": self.state["started"],
                "devices": self.state["devices"], "edits": self.state["edits"],
                "merged": self.state["merged"],
            })

    def receive(self, device, payload):
        if not isinstance(payload, dict) or payload.get("protocol") != PROTOCOL:
            raise ValueError("Kronosync versions do not speak the same protocol.")
        reports, edits, merged = (payload.get(field) for field in ("devices", "edits", "merged"))
        if not isinstance(reports, dict) or len(reports) > MAX_DEVICES:
            raise ValueError("Too many devices in peer state.")
        if (not isinstance(edits, dict) or len(edits) > MAX_SHORTCUTS
                or not isinstance(merged, list) or len(merged) > MAX_SHORTCUTS):
            raise ValueError("Too many calibration records in peer state.")
        if not all(valid_id(key) for key in reports):
            raise ValueError("Invalid device ID.")
        if not all(valid_name(key) for key in (*edits, *merged)):
            raise ValueError("Invalid shortcut name in peer state.")
        reports = {key: validate_report(value) for key, value in reports.items()}
        edits = {name: validate_edit(value) for name, value in edits.items()}

        with self.lock:
            if device not in self.config["peers"]:
                raise ValueError("This device is not paired.")
            blocked = set(self.config["blocked"])
            stored = self.state["devices"]
            changed = False
            if not self.state["started"] and payload.get("started") is True:
                self.state["started"] = changed = True
            for key, report in reports.items():
                if key == self.device_id or key in blocked:
                    continue
                if key not in stored and len(stored) >= MAX_DEVICES - (self.device_id not in stored):
                    continue
                previous = stored.get(key)
                if previous is None or report["version"] > previous["version"]:
                    stored[key] = report
                    changed = True
            for name, edit in edits.items():
                if edit["owner"] in blocked:
                    continue
                previous = self.state["edits"].get(name)
                if previous is None and len(self.state["edits"]) >= MAX_SHORTCUTS:
                    continue
                if previous is None or (edit["version"], edit["owner"]) > (
                    previous["version"], previous["owner"]
                ):
                    self.state["edits"][name] = edit
                    changed = True
            names = set(self.state["merged"])
            new_merged = sorted(names.union(merged))
            if len(new_merged) <= MAX_SHORTCUTS and len(new_merged) != len(names):
                self.state["merged"] = new_merged
                changed = True
            self.online[device] = time.monotonic()
            if changed:
                self.save()
                self.wake.set()

    def rows(self):
        by_name = defaultdict(lambda: defaultdict(list))
        for device, report in self.state["devices"].items():
            for game in report["games"]:
                by_name[game["name"]][device].append(game)
        rows = []
        merged = set(self.state["merged"])
        for name, devices in sorted(by_name.items(), key=lambda item: (item[0].casefold(), item[0])):
            ambiguous = [key for key, games in devices.items() if len(games) != 1]
            values = {key: games[0] for key, games in devices.items() if len(games) == 1}
            edit = self.state["edits"].get(name)
            generation = epoch(edit)
            candidates = [edit["minutes"]] if edit else [0]
            for key, game in values.items():
                if not edit or game["epoch"] == generation:
                    candidates.append(game["minutes"])
                else:
                    sample = edit["samples"].get(key)
                    if sample and sample[0] == game["source"]:
                        # Only Steam-originated growth after the preview carries forward.
                        earned_since_preview = max(0, game["earned"] - sample[1])
                        candidates.append(min(MAX_MINUTES, edit["minutes"] + earned_since_preview))
                    else:
                        # A shortcut that was absent from the edit keeps any larger local total.
                        candidates.append(game["minutes"])
            total = sum(game["minutes"] for game in values.values())
            can_add = (len(values) > 1 and not ambiguous and not edit
                       and name not in merged and 0 < total <= MAX_MINUTES)
            row = {
                "name": name, "devices": values, "ambiguous": ambiguous,
                "shared": len(devices) > 1 and any(
                    game["minutes"] > 0 for games in devices.values() for game in games
                ),
                "highest": max(candidates), "sum": total if can_add else None,
                "generation": generation, "configured": bool(edit or name in merged),
            }
            row["preview"] = digest(json.dumps(row, sort_keys=True).encode())
            rows.append(row)
        return rows

    def setup_plan(self, rows):
        matches = [row for row in rows if row["shared"] and not row["ambiguous"]]
        return {
            "count": len(matches),
            "add_count": sum(row["sum"] is not None for row in matches),
            "preview": digest(json.dumps([row["preview"] for row in matches]).encode()),
        }

    def _new_edits(self, pairs):
        if not pairs:
            return
        names = set(self.state["edits"])
        if len(names.union(row["name"] for row, _ in pairs)) > MAX_SHORTCUTS:
            raise ValueError("There are too many saved calibration records.")
        version = 1 + max((edit["version"] for edit in self.state["edits"].values()), default=0)
        if not integer(version, 2**63 - 2):
            raise ValueError("Calibration revision is out of range.")
        self.backups.create(self.state, "Before playtime calibration or restore")
        for row, minutes in pairs:
            self.state["edits"][row["name"]] = {
                "version": version, "owner": self.device_id, "minutes": minutes,
                "samples": {key: [game["source"], game["earned"]]
                            for key, game in row["devices"].items()},
            }
        self.save()

    def calibrate(self, request):
        with self.lock:
            self.refresh(observe_only=True)
            rows = self.rows()
            mode = request.get("mode")
            row = next((row for row in rows if row["name"] == request.get("name")), None)
            if row is None or row["ambiguous"]:
                raise ValueError("Choose an existing shortcut with a unique name on each device.")
            if row["preview"] != request.get("preview"):
                raise ValueError("Steam or a peer updated these hours. Review the new preview.")
            if mode == "add":
                minutes = row["sum"]
                if minutes is None:
                    raise ValueError("These device totals are no longer eligible for initial addition.")
            elif mode == "highest":
                minutes = row["highest"]
            elif mode == "exact":
                minutes = request.get("minutes")
            else:
                raise ValueError("Choose a calibration method.")
            if not integer(minutes):
                raise ValueError("Enter a valid whole number of hours and minutes.")
            self._new_edits([(row, minutes)])
            self.refresh()
        self.wake.set()

    def start(self, request):
        with self.lock:
            self.refresh(observe_only=True)
            rows = self.rows()
            mode = request.get("mode")
            if self.state["started"]:
                raise ValueError("Initial setup has already been applied.")
            if mode not in {"highest", "add"}:
                raise ValueError("Choose an initial sync rule.")
            plan = self.setup_plan(rows)
            if request.get("preview") != plan["preview"]:
                raise ValueError("The device totals changed. Review the updated setup preview.")
            if mode == "add":
                self._new_edits([(row, row["sum"]) for row in rows if row["sum"] is not None])
            self.state["started"] = True
            self.save()
            self.refresh()
        self.wake.set()

    def restore(self, name):
        with self.lock:
            self.refresh(observe_only=True)
            state = self.backups.get(name)["data"]
            games = state["devices"].get(self.device_id, {}).get("games", [])
            counts = Counter(game["name"] for game in games)
            old = {game["name"]: game["minutes"] for game in games if counts[game["name"]] == 1}
            pairs = [(row, old[row["name"]]) for row in self.rows()
                     if not row["ambiguous"] and row["name"] in old
                     and self.device_id in row["devices"]]
            if not pairs:
                raise ValueError("This backup has no matching local shortcuts.")
            self._new_edits(pairs)
            self.refresh()
        self.wake.set()
        return len(pairs)

    def settings(self, data):
        with self.lock:
            name = data.get("name")
            if not isinstance(name, str) or not 0 < len(name.strip()) <= 80:
                raise ValueError("Enter a device name between 1 and 80 characters.")
            profile = data.get("profile")
            if profile and profile not in {item.id for item in self.profiles}:
                raise ValueError("Select an available Steam profile.")
            self.config.update(name=name.strip(), profile=profile or "",
                               auto_sync=data.get("auto_sync") is True,
                               discover=data.get("discover") is True)
            self.save_config()
            self.cache = None
            self.refresh()
        self.wake.set()

    def _publish(self, games):
        previous = self.state["devices"].get(self.device_id, {})
        name = self.config["name"]
        if previous.get("games") == games and previous.get("name") == name:
            return False
        self.state["devices"][self.device_id] = {
            "name": name,
            "version": max(time.time_ns(), previous.get("version", 0) + 1),
            "games": games,
        }
        return True

    def _record(self, observed):
        tracks = self.state["tracking"]
        games = []
        changed = self.state["local_shortcuts"] != observed.entries
        self.state["local_shortcuts"] = observed.entries
        for entry in observed.entries:
            key = self._track_key(entry["id"])
            current = tracks.get(key)
            minutes = entry["minutes"]
            if current is None:
                current = {"source": secrets.token_hex(12), "earned": 0,
                           "seen": minutes, "epoch": ""}
                tracks[key] = current
                changed = True
            elif current["seen"] != minutes:
                current["earned"] = min(2**53 - 1, current["earned"] + max(0, minutes - current["seen"]))
                current["seen"] = minutes
                changed = True
            games.append({"name": entry["name"], "minutes": minutes,
                          "source": current["source"], "earned": current["earned"],
                          "epoch": current["epoch"]})
        published = self._publish(games)
        if changed or published:
            self.save()
            if games and not self.backups.paths():
                self.backups.create(self.state, "First Steam scan")

    def _track_key(self, appid):
        return f"{self.profile.id}:{appid}"

    def _select_profile(self):
        selected = self.config["profile"]
        if time.monotonic() >= self.profile_check:
            self.profiles = steam.find_profiles(self.home, self.roots)
            self.profile_check = time.monotonic() + 18
        candidate = next((item for item in self.profiles if item.id == selected), None)
        if not selected and len(self.profiles) == 1:
            candidate = self.profiles[0]
            self.config["profile"] = candidate.id
            self.save_config()
        if self.profile != candidate:
            self.profile = candidate
            self.cache = None
        return candidate

    def _recover(self, observed):
        pending = load_json(self.journal_path)
        if not pending or pending["profile"] != self.profile.id:
            return
        if digest(observed.config) == pending["after"]:
            self.state["tracking"].update(pending["tracks"])
            self.state["merged"] = sorted(set(self.state["merged"]).union(pending["merged"]))
            self.save()
        self.journal_path.unlink(missing_ok=True)

    def _apply(self, observed, force):
        rows = {row["name"]: row for row in self.rows()}
        id_counts = Counter(entry["id"] for entry in observed.entries)
        updates, tracks, pending = {}, {}, {}
        for entry in observed.entries:
            row = rows[entry["name"]]
            eligible = (self.state["started"] or row["generation"]) and (
                self.config["auto_sync"] or force
            )
            if row["ambiguous"] or id_counts[entry["id"]] > 1:
                continue
            if not row["generation"] and not (eligible and row["shared"]):
                continue
            key = self._track_key(entry["id"])
            current = self.state["tracking"][key]
            generation, target = row["generation"], row["highest"]
            if current["epoch"] == generation and target == entry["minutes"]:
                continue
            if not eligible and current["epoch"] == generation:
                continue
            tracks[key] = dict(current, epoch=generation, seen=target)
            pending[entry["name"]] = target
            if target != entry["minutes"]:
                updates[entry["id"]] = target
        self.pending = pending
        if not pending:
            return
        if updates and self.steam_open:
            return
        if not updates and steam.signature(observed.profile) != observed.token:
            raise steam.SteamBusy("Steam files changed. Rechecking the latest playtime.")
        merged = sorted(set(self.state["merged"]).union(pending))
        if updates:
            after = steam.patch(observed, updates)
            self.backups.create(self.state, "Before writing Steam playtime")
            save_json(self.journal_path, {"profile": self.profile.id, "tracks": tracks,
                                         "after": digest(after), "merged": merged})
            try:
                steam.commit(observed, after, self.running)
            except steam.SteamBusy:
                self.journal_path.unlink(missing_ok=True)
                raise
        self.state["tracking"].update(tracks)
        self.state["merged"] = merged
        self.save()
        self.journal_path.unlink(missing_ok=True)
        self.cache = steam.scan(self.profile) if updates else observed
        self._record(self.cache)
        self.pending = {}

    def _demo_apply(self):
        rows = {row["name"]: row for row in self.rows()}
        changed = False
        for report in self.state["devices"].values():
            for item in report["games"]:
                row = rows[item["name"]]
                if row["generation"] or (self.state["started"] and row["shared"]):
                    item["epoch"] = row["generation"]
                    item["minutes"] = row["highest"]
                    changed = True
            if changed:
                report["version"] += 1
        if changed:
            self.save()

    def refresh(self, force=False, observe_only=False):
        with self.lock:
            if self.demo:
                if not observe_only:
                    self._demo_apply()
                return
            if force:
                self.manual_pending = True
            try:
                profile = self._select_profile()
                self.pending = {}
                if profile is None:
                    self.error = ("Choose a Steam profile in Devices & settings." if self.profiles
                                  else "No Steam shortcuts found. Add a non-Steam game, then exit Steam.")
                    if not observe_only and self._publish([]):
                        self.save()
                    return
                if (force or self.cache is None or self.journal_path.exists()
                        or self.cache.token != steam.signature(profile)):
                    self.cache = steam.scan(profile)
                    self._recover(self.cache)
                self._record(self.cache)
                self.steam_open = self.running()
                if not observe_only:
                    self._apply(self.cache, self.manual_pending)
                    if not self.pending:
                        self.manual_pending = False
                self.error = ""
            except steam.SteamBusy as error:
                self.cache = None
                self.error = str(error)
                self.steam_open = self.running()
            except (OSError, steam.SteamError, ValueError) as error:
                self.cache = None
                self.error = str(error)

    def view(self):
        with self.lock:
            rows = self.rows()
            now = time.monotonic()
            devices = [
                {"id": key, "name": report["name"], "local": key == self.device_id,
                 "online": self.demo or key == self.device_id or now - self.online.get(key, -1e6) < 36,
                 "direct": key in self.config["peers"]}
                for key, report in self.state["devices"].items()
            ]
            for key, peer in self.config["peers"].items():
                if key not in self.state["devices"]:
                    devices.append({"id": key, "name": peer["name"], "local": False,
                                    "online": now - self.online.get(key, -1e6) < 36, "direct": True})
            devices.sort(key=lambda item: (not item["local"], item["name"].casefold()))
            backups = self.backups.paths()
            return {
                "devices": devices, "rows": rows, "started": self.state["started"],
                "setup": self.setup_plan(rows), "pending": self.pending.copy(),
                "settings": {key: self.config[key] for key in ("name", "profile", "auto_sync", "discover")},
                "profiles": [{"id": item.id, "label": item.label, "path": str(item.config)}
                             for item in self.profiles],
                "steam_open": self.steam_open, "notice": self.error or self.net_error,
                "backup": backups[0].stat().st_mtime if backups else None,
                "demo": self.demo,
            }

    def seed_demo(self):
        self.demo = True
        examples = [
            (self.device_id, "Cachy PC", {"Vodka": 2538, "Hero Hub": 725, "OpenMW": 150,
                                         "OpenRCT2": 220, "Local launcher": 0}),
            ("2" * 64, "Steam Deck", {"Vodka": 2272, "Hero Hub": 235}),
            ("3" * 64, "Steam Machine", {"Vodka": 590, "OpenMW": 0, "OpenRCT2": 22}),
        ]
        for key, name, entries in examples:
            self.state["devices"][key] = {
                "name": name, "version": 1,
                "games": [{"name": game, "minutes": value, "epoch": "", "earned": 0,
                           "source": secrets.token_hex(12)} for game, value in entries.items()],
            }
        self.save()
        self.backups.create(self.state, "Demo snapshot")
