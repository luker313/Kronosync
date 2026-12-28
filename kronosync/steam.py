"""Read shortcut IDs and patch only the lifetime playtime tokens in Steam's VDF."""

import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from .storage import replace_bytes

MAX_MINUTES = 2_147_483_647
MAX_FILE = 24 * 1024 * 1024
TOKEN = re.compile(rb'(?:\s+|//[^\r\n]*|"(?:[^"\\]|\\[\s\S])*"|[{}]|[^\s{}"]+)')


class SteamError(ValueError):
    pass


class SteamBusy(SteamError):
    pass


@dataclass
class Item:
    key: str
    value: object
    start: int
    end: int


def unquote(raw):
    if raw.startswith(b'"'):
        raw = re.sub(rb'\\(["\\])', rb'\1', raw[1:-1])
    return raw.decode("utf-8", errors="surrogateescape")


def text_tree(data):
    """Preserve token spans so unrelated settings and comments stay byte-identical."""
    def tokens():
        offset = 3 if data.startswith(b"\xef\xbb\xbf") else 0
        while offset < len(data):
            match = TOKEN.match(data, offset)
            if not match:
                raise SteamError("Unsupported text VDF token.")
            raw = match.group()
            offset = match.end()
            if not raw.isspace() and not raw.startswith(b"//"):
                yield raw, match.start(), offset

    stream = iter(tokens())

    def read(depth=0):
        if depth > 64:
            raise SteamError("VDF is too deeply nested.")
        result = []
        for key, start, end in stream:
            if key == b"}":
                if depth:
                    return result, start
                raise SteamError("Unexpected VDF closing brace.")
            if key == b"{":
                raise SteamError("Missing VDF key.")
            token = next(stream, None)
            if token is None or token[0] == b"}":
                raise SteamError("Missing VDF value.")
            raw, vstart, vend = token
            if raw == b"{":
                entries, close = read(depth + 1)
                result.append(Item(unquote(key), entries, vstart, close))
            else:
                result.append(Item(unquote(key), unquote(raw), vstart, vend))
        if depth:
            raise SteamError("VDF section is incomplete.")
        return result, len(data)

    return read()[0]


def child(tree, name):
    matches = [item for item in tree if item.key.casefold() == name.casefold()]
    if len(matches) > 1:
        raise SteamError(f"Duplicate {name} entries in Steam's config.")
    return matches[0] if matches else None


def section(tree, name):
    item = child(tree, name)
    if item is None or not isinstance(item.value, list):
        raise SteamError(f"Steam's config does not have a {name} section yet.")
    return item


def steam_node(data):
    tree = text_tree(data)
    for name in ("UserLocalConfigStore", "Software", "Valve", "Steam"):
        node = section(tree, name)
        tree = node.value
    return node


def shortcuts(data):
    """Read the binary Valve KeyValues formats used by shortcuts.vdf."""
    def string(pos):
        end = data.find(b"\x00", pos)
        if end < 0:
            raise SteamError("Incomplete binary VDF string.")
        return data[pos:end].decode("utf-8", errors="replace"), end + 1

    def read(pos, depth=0):
        if depth > 32:
            raise SteamError("Shortcut data is too deeply nested.")
        result = {}
        while pos < len(data):
            kind = data[pos]
            pos += 1
            if kind in (8, 11):
                return result, pos
            key, pos = string(pos)
            if kind == 0:
                value, pos = read(pos, depth + 1)
            elif kind == 1:
                value, pos = string(pos)
            elif kind in (2, 3, 4, 6, 7, 10):
                size = 8 if kind in (7, 10) else 4
                if pos + size > len(data):
                    raise SteamError("Truncated binary VDF value.")
                value = int.from_bytes(data[pos:pos + size], "little")
                pos += size
            else:
                raise SteamError(f"Unsupported binary VDF type {kind}.")
            result[key.casefold()] = value
        raise SteamError("Shortcut data is incomplete.")

    root, offset = read(0)
    if offset != len(data) and any(byte not in (0, 8, 11) for byte in data[offset:]):
        raise SteamError("Unexpected trailing shortcut data.")
    objects = root.get("shortcuts")
    if not isinstance(objects, dict):
        raise SteamError("The shortcut list could not be found.")
    result = []
    for value in objects.values():
        if not isinstance(value, dict):
            continue
        name, appid = value.get("appname"), value.get("appid")
        if isinstance(name, str) and name and isinstance(appid, int) and 2**31 <= appid < 2**32:
            result.append((name, appid))
    return result


def bounded(path):
    with path.open("rb") as handle:
        data = handle.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise SteamError(f"{path.name} exceeds the supported file size.")
    return data


@dataclass(frozen=True)
class Profile:
    label: str
    config: Path
    shortcuts: Path

    @property
    def id(self):
        value = os.fsencode(self.config) + b"\0" + os.fsencode(self.shortcuts)
        return hashlib.sha256(value).hexdigest()[:24]


def find_profiles(home, extra_roots=()):
    home = Path(home)
    roots = [
        ("Steam", home / ".local/share/Steam"),
        ("Steam", home / ".steam/steam"),
        ("Steam", home / ".steam/root"),
        ("Steam Flatpak", home / ".var/app/com.valvesoftware.Steam/data/Steam"),
        ("Steam Flatpak", home / ".var/app/com.valvesoftware.Steam/.local/share/Steam"),
    ]
    roots.extend(("Custom Steam", Path(root)) for root in extra_roots)
    result = {}
    for label, root in roots:
        userdata = root / "userdata"
        if not userdata.is_dir():
            continue
        accounts = []
        for directory in sorted(userdata.iterdir()):
            config = directory / "config" / "localconfig.vdf"
            if directory.name.isdecimal() and config.is_file():
                accounts.append((directory.name, config))
        for account, config in accounts:
            source = config.with_name("shortcuts.vdf")
            fallback = userdata / "0/config/shortcuts.vdf"
            if not source.is_file() and len(accounts) == 1 and fallback.is_file():
                source = fallback
            if source.is_file():
                profile = Profile(f"{label} · {account}", config.resolve(), source.resolve())
                result[profile.id] = profile
    return list(result.values())


def steam_running():
    uid = os.getuid()
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            if proc.stat().st_uid != uid:
                continue
            if (proc / "comm").read_text().strip() in {"steam", "steam.sh"}:
                return True
        except (OSError, UnicodeError):
            continue
    return False


def signature(profile):
    signatures = []
    for path in (profile.config, profile.shortcuts):
        info = path.stat()
        signatures.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return tuple(signatures)


@dataclass
class Scan:
    profile: Profile
    entries: list
    config: bytes
    token: tuple


def app_nodes(apps, appid):
    signed = str(appid - 2**32)
    unsigned = str(appid)
    candidates = [child(apps, signed), child(apps, unsigned)] if apps is not None else []
    candidates = [node for node in candidates if node is not None]
    for node in candidates:
        if not isinstance(node.value, list):
            raise SteamError("A Steam shortcut config section is malformed.")
        playtime = child(node.value, "Playtime")
        if playtime is not None:
            return node, playtime
    # Steam stores new non-Steam playtime under the signed app ID.
    return next((node for node in candidates if node.key == signed), None), None


def scan(profile):
    token = signature(profile)
    local_config = bounded(profile.config)
    app_section = child(steam_node(local_config).value, "apps")
    if app_section is not None and not isinstance(app_section.value, list):
        raise SteamError("Steam's apps section is malformed.")
    apps = app_section.value if app_section else None
    entries = []
    for name, appid in shortcuts(bounded(profile.shortcuts)):
        _, value = app_nodes(apps, appid)
        try:
            minutes = int(value.value) if value else 0
        except (ValueError, TypeError) as exc:
            raise SteamError(f"Invalid Steam playtime for {name}.") from exc
        if not 0 <= minutes <= MAX_MINUTES:
            raise SteamError(f"Out-of-range Steam playtime for {name}.")
        entries.append({"name": name, "id": appid, "minutes": minutes})
    if signature(profile) != token:
        raise SteamBusy("Steam updated its files during the scan.")
    return Scan(profile, entries, local_config, token)


def patch(scan_result, updates):
    known = {entry["id"] for entry in scan_result.entries}
    if not set(updates) <= known:
        raise SteamError("Only scanned non-Steam shortcut IDs can be edited.")
    steam = steam_node(scan_result.config)
    apps = child(steam.value, "apps")
    edits = []
    additions = {}

    def insert(offset, line):
        additions.setdefault(offset, []).append(line)

    new_rows = []
    for appid, minutes in updates.items():
        if not isinstance(minutes, int) or not 0 <= minutes <= MAX_MINUTES:
            raise SteamError("Playtime must be a supported whole number of minutes.")
        node, old = app_nodes(apps.value if apps else None, appid)
        value = f'"{minutes}"'
        if old is not None:
            edits.append((old.start, old.end, value))
        elif node is not None:
            insert(node.end, f'\n\t\t\t\t\t\t"Playtime"\t\t{value}\n\t\t\t\t\t')
        else:
            new_rows.append(
                f'\n\t\t\t\t\t"{appid - 2**32}"\n\t\t\t\t\t{{'
                f'\n\t\t\t\t\t\t"Playtime"\t\t{value}\n\t\t\t\t\t}}'
            )
    if new_rows:
        block = "".join(new_rows) + "\n\t\t\t\t"
        if apps is None:
            insert(steam.end, f'\n\t\t\t\t"apps"\n\t\t\t\t{{{block}}}\n\t\t\t')
        else:
            insert(apps.end, block)
    edits.extend((position, position, "".join(lines)) for position, lines in additions.items())
    data = scan_result.config
    newline = "\r\n" if b"\r\n" in data else "\n"
    for start, end, value in sorted(edits, reverse=True):
        data = data[:start] + value.replace("\n", newline).encode() + data[end:]
    return data


def commit(scan_result, content, is_running=steam_running):
    profile = scan_result.profile

    def recheck():
        if signature(profile) != scan_result.token or bounded(profile.config) != scan_result.config:
            raise SteamBusy("Steam files changed. Rechecking the latest playtime.")
        if is_running():
            raise SteamBusy("Waiting for Steam to exit.")

    mode = stat.S_IMODE(profile.config.stat().st_mode)
    replace_bytes(profile.config, content, mode=mode, before_replace=recheck)
