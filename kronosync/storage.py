"""Private, durable JSON files and pre-write snapshots."""

import json
import os
import tempfile
from pathlib import Path
from time import time_ns

BACKUP_LIMIT = 30


def load_json(path, default=None):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return default


def replace_bytes(path, content, mode=0o600, before_replace=None):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if before_replace:
            before_replace()
        os.replace(temporary, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


def save_json(path, data):
    replace_bytes(path, (json.dumps(data, ensure_ascii=True, indent=2) + "\n").encode())


class Backups:
    def __init__(self, directory):
        self.directory = directory
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)

    def paths(self):
        return sorted(self.directory.glob("playtimes-*.json"), reverse=True)

    def create(self, state, reason):
        path = self.directory / f"playtimes-{time_ns()}.json"
        save_json(path, {"reason": reason, "data": state})
        for old in self.paths()[BACKUP_LIMIT:]:
            old.unlink(missing_ok=True)
        return path.name

    def get(self, name):
        path = self.directory / name
        if path.parent != self.directory or path not in self.paths():
            raise ValueError("Backup not found.")
        return load_json(path)

    def history(self):
        result = []
        for path in self.paths():
            try:
                snapshot = load_json(path)
                result.append({
                    "name": path.name,
                    "reason": snapshot["reason"],
                    "time": path.stat().st_mtime,
                })
            except (OSError, ValueError, TypeError, KeyError):
                continue
        return result
