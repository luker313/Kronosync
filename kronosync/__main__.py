"""Kronosync launcher and unprivileged background service."""

import argparse
import fcntl
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import __version__
from .core import Sync
from .lan import Identity, Network, PORT
from .storage import load_json, save_json
from .ui import PORT as UI_PORT
from .ui import Web

LOG = logging.getLogger(__name__)


def default_directory():
    root = os.environ.get("XDG_STATE_HOME")
    return (Path(root) if root else Path.home() / ".local/state") / "kronosync"


def run_server(args, root, demo):
    os.umask(0o077)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / "service.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Kronosync is already running for this state directory.") from None
        identity = Identity(root)
        display = "Cachy PC" if demo else socket.gethostname().split(".")[0][:80]
        sync = Sync(root, identity.id, display, Path.home(), args.steam_root)
        network = Network(sync, identity, args.lan_port, args.bind)
        if demo:
            sync.seed_demo()
        else:
            try:
                network.start()
            except OSError as exc:
                if network.server:
                    network.server.server_close()
                network.server = None
                sync.net_error = f"LAN listener unavailable: {exc.strerror or exc}."
                LOG.warning(sync.net_error)
            sync.refresh()
        try:
            ui = Web(sync, network, args.ui_port)
        except Exception:
            network.close()
            raise
        ui.start()
        runtime = root / "launcher.json"
        save_json(runtime, {"port": ui.port, "key": ui.unlock})
        if demo:
            print(ui.origin + "/#launch=" + ui.ticket(), flush=True)
        else:
            LOG.info("Kronosync is running. Open it from the app menu.")

        def stop(*_):
            network.stop.set()
            sync.wake.set()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        try:
            while not network.stop.is_set():
                sync.wake.wait(1.5 if sync.pending else 4)
                sync.wake.clear()
                if not network.stop.is_set() and not demo:
                    sync.refresh()
        finally:
            runtime.unlink(missing_ok=True)
            ui.close()
            network.close()


def launch_url(root):
    runtime = load_json(root / "launcher.json")
    if not runtime:
        raise FileNotFoundError("Kronosync service has not started.")
    request = urllib.request.Request(
        f'http://127.0.0.1:{runtime["port"]}/api/launch', data=b"",
        headers={"Authorization": f'Bearer {runtime["key"]}'}, method="POST",
    )
    with urllib.request.urlopen(request, timeout=1) as response:
        return json.load(response)["url"]


def open_app(root, browser, print_url):
    try:
        url = launch_url(root)
    except (OSError, urllib.error.URLError):
        result = subprocess.run(["systemctl", "--user", "start", "kronosync.service"],
                                capture_output=True, text=True, timeout=10)
        if result.returncode:
            raise ValueError("Start the user service with the installer or run kronosync serve first.")
        for _ in range(35):
            try:
                url = launch_url(root)
                break
            except (OSError, urllib.error.URLError):
                time.sleep(0.15)
        else:
            raise ValueError("The service started but the local window is unavailable.")
    if print_url:
        print(url)
        return
    command = None
    if not browser:
        for name in ("chromium", "chromium-browser", "google-chrome", "brave", "brave-browser"):
            if shutil.which(name):
                command = [name]
                break
        if command is None and shutil.which("flatpak"):
            for app in ("com.google.Chrome", "org.chromium.Chromium", "com.brave.Browser"):
                check = subprocess.run(["flatpak", "info", app], capture_output=True, timeout=2)
                if check.returncode == 0:
                    command = ["flatpak", "run", app]
                    break
    if command:
        command.extend([f"--app={url}", "--window-size=1280,850", "--class=Kronosync"])
    else:
        command = ["xdg-open", url]
    subprocess.Popen(command, start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    parser = argparse.ArgumentParser(prog="kronosync")
    parser.add_argument("--version", action="version", version=f"Kronosync {__version__}")
    parser.add_argument("--data-dir", type=Path, default=default_directory())
    sub = parser.add_subparsers(dest="command")
    for name in ("serve", "demo"):
        service = sub.add_parser(name)
        service.add_argument("--ui-port", type=int, default=UI_PORT if name == "serve" else 0)
        service.add_argument("--lan-port", type=int, default=PORT)
        service.add_argument("--bind", default="0.0.0.0")
        service.add_argument("--steam-root", action="append", type=Path, default=[])
        service.add_argument("--verbose", action="store_true")
    opener = sub.add_parser("open")
    opener.add_argument("--browser", action="store_true", help="Use the default browser")
    opener.add_argument("--print-url", action="store_true", help="Print a one-time local launch URL")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if getattr(args, "verbose", False) else logging.INFO,
                        format="%(levelname)s %(message)s")
    try:
        if args.command == "demo":
            with tempfile.TemporaryDirectory(prefix="kronosync-demo-") as scratch:
                run_server(args, Path(scratch), demo=True)
        elif args.command == "serve":
            run_server(args, args.data_dir.expanduser().resolve(), demo=False)
        else:
            open_app(args.data_dir.expanduser().resolve(), getattr(args, "browser", False),
                     getattr(args, "print_url", False))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Kronosync: {exc}\n")


if __name__ == "__main__":
    main()
