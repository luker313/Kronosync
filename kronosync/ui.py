"""Authenticated loopback control UI. No browser traffic reaches the LAN listener."""

import hmac
import json
import secrets
import subprocess
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler
from importlib.resources import files
from threading import Lock, Thread
from urllib.parse import parse_qs, urlsplit

from .lan import Server, read_request, respond

PORT = 52157
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "connect-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'"
)


def autostart(enabled=None):
    try:
        if enabled is None:
            result = subprocess.run(
                ["systemctl", "--user", "is-enabled", "--quiet", "kronosync.service"],
                capture_output=True, timeout=2,
            )
            return result.returncode == 0
        result = subprocess.run(
            ["systemctl", "--user", "enable" if enabled else "disable", "kronosync.service"],
            capture_output=True, text=True, timeout=6,
        )
        if result.returncode:
            raise ValueError("Start at login is available after running the installer in your desktop session.")
        return enabled
    except (OSError, subprocess.TimeoutExpired):
        if enabled is None:
            return False
        raise ValueError("The systemd user session is unavailable.") from None


class Web:
    def __init__(self, sync, network, port):
        self.sync, self.network = sync, network
        self.unlock = secrets.token_urlsafe(32)
        self.session = secrets.token_urlsafe(32)
        self.tickets = {}
        self.lock = Lock()
        self.server = Server(("127.0.0.1", port), self.handler())
        self.port = self.server.server_address[1]
        self.host = f"127.0.0.1:{self.port}"
        self.origin = f"http://{self.host}"
        self.cookie = f"kronosync_{self.port}"
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.start_at_login = autostart() if not sync.demo else True

    def start(self):
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def ticket(self):
        result = secrets.token_urlsafe(32)
        with self.lock:
            now = time.monotonic()
            self.tickets = {key: expiry for key, expiry in self.tickets.items() if expiry > now}
            self.tickets[result] = now + 120
        return result

    def authorize(self, handler):
        try:
            cookie = SimpleCookie(handler.headers.get("Cookie", "")).get(self.cookie)
            return cookie is not None and hmac.compare_digest(cookie.value, self.session)
        except (ValueError, TypeError):
            return False

    def state(self):
        return {
            **self.sync.view(),
            "discoveries": [{"id": key, "name": item["name"], "address": item["address"]}
                            for key, item in self.network.discover_list().items()],
            "start_at_login": self.start_at_login,
        }

    def handler(self):
        web = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def end_headers(self):
                self.send_header("Content-Security-Policy", CSP)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                super().end_headers()

            def host_ok(self):
                if self.headers.get("Host") == web.host:
                    return True
                respond(self, 403, {"error": "Open Kronosync from the local app launcher."})
                return False

            def do_GET(self):
                if not self.host_ok():
                    return
                parsed = urlsplit(self.path)
                if parsed.path in ASSETS:
                    filename, mime = ASSETS[parsed.path]
                    contents = files("kronosync").joinpath("web", filename).read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(len(contents)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(contents)
                    return
                if not web.authorize(self):
                    respond(self, 401, {"error": "Open Kronosync using your application menu."})
                    return
                if parsed.path == "/api/state":
                    respond(self, 200, web.state())
                elif parsed.path == "/api/backups":
                    respond(self, 200, {"backups": web.sync.backups.history()})
                elif parsed.path == "/api/backup":
                    try:
                        name = parse_qs(parsed.query).get("name", [""])[0]
                        data = web.sync.backups.get(name)
                        contents = (json.dumps(data, indent=2) + "\n").encode()
                    except (ValueError, OSError):
                        respond(self, 404, {"error": "Backup was not found."})
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(contents)))
                    self.end_headers()
                    self.wfile.write(contents)
                else:
                    respond(self, 404, {"error": "Not found."})

            def do_POST(self):
                if not self.host_ok():
                    return
                path = self.path
                if path == "/api/launch":
                    if self.headers.get("Authorization") != f"Bearer {web.unlock}":
                        respond(self, 403, {"error": "The launcher is not authorized."})
                        return
                    respond(self, 200, {"url": web.origin + "/#launch=" + web.ticket()})
                    return
                if self.headers.get("Origin") != web.origin:
                    respond(self, 403, {"error": "Open Kronosync from its own window."})
                    return
                if path != "/api/session" and not web.authorize(self):
                    respond(self, 401, {"error": "Open Kronosync using your application menu."})
                    return
                try:
                    data = read_request(self, 64 * 1024)
                    if not isinstance(data, dict):
                        raise ValueError("Expected a JSON object.")
                    if path == "/api/session":
                        ticket = data.get("ticket")
                        if not isinstance(ticket, str):
                            raise ValueError("Invalid launcher ticket.")
                        with web.lock:
                            expiry = web.tickets.pop(ticket, 0)
                        if time.monotonic() > expiry:
                            raise ValueError("This launch expired. Open Kronosync again.")
                        self.send_response(204)
                        self.send_header(
                            "Set-Cookie", f"{web.cookie}={web.session}; HttpOnly; SameSite=Strict; Path=/"
                        )
                        self.end_headers()
                        return
                    result = web.command(path, data)
                    respond(self, 200, result)
                except (ValueError, TypeError, KeyError) as exc:
                    respond(self, 400, {"error": str(exc)})
                except OSError as exc:
                    respond(self, 503, {"error": f"Could not save or connect: {exc.strerror or exc}."})

        return Handler

    def command(self, path, data):
        if path == "/api/sync":
            self.sync.refresh(force=True)
            self.network.sync_now()
        elif path == "/api/calibrate":
            self.sync.calibrate(data)
            self.network.kick.set()
        elif path == "/api/start":
            self.sync.start(data)
            self.network.kick.set()
        elif path == "/api/settings":
            self.sync.settings(data)
            enabled = data.get("start_at_login")
            if type(enabled) is bool and enabled != self.start_at_login and not self.sync.demo:
                self.start_at_login = autostart(enabled)
            self.network.kick.set()
        elif path == "/api/invite":
            return {"invite": self.network.make_invite()}
        elif path == "/api/join":
            return self.network.join(data.get("code"), data.get("address", ""))
        elif path == "/api/forget":
            self.sync.forget(data.get("id"))
        elif path == "/api/restore":
            count = self.sync.restore(data.get("name", ""))
            self.network.kick.set()
            return {"restored": count}
        else:
            raise ValueError("Unknown action.")
        return self.state()
