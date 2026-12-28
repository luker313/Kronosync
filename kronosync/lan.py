"""LAN discovery and certificate-pinned HTTPS between paired devices."""

import base64
import fcntl
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import os
import secrets
import socket
import ssl
import struct
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import BoundedSemaphore, Event, Lock, Thread

from .core import PROTOCOL, valid_id, valid_name
from .storage import replace_bytes

LOG = logging.getLogger(__name__)
PORT = 52156
PACKET = "kronosync-lan-1"
MAX_BODY = 8 * 1024 * 1024


def encode(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode()


def read_request(handler, limit=MAX_BODY):
    if handler.headers.get("Content-Type", "").partition(";")[0].strip() != "application/json":
        raise ValueError("Expected JSON.")
    size = int(handler.headers.get("Content-Length", "-1"))
    if not 0 <= size <= limit:
        raise ValueError("Request exceeds the supported size.")
    return json.loads(handler.rfile.read(size))


def respond(handler, status, data):
    payload = encode(data)
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(payload)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(payload)


def private_ip(address):
    try:
        ip = ipaddress.IPv4Address(address)
    except (ipaddress.AddressValueError, TypeError):
        return False
    return not ip.is_unspecified and not ip.is_multicast and (
        ip.is_private or ip.is_link_local or ip.is_loopback
    )


def interfaces():
    addresses = []
    try:
        names = [name for _, name in socket.if_nameindex()]
    except OSError:
        try:
            names = [line.split(":", 1)[0].strip()
                     for line in Path("/proc/net/dev").read_text().splitlines() if ":" in line]
        except OSError:
            return addresses
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for name in names:
            request = struct.pack("256s", os.fsencode(name)[:15])
            try:
                flags = struct.unpack_from("H", fcntl.ioctl(sock, 0x8913, request), 16)[0]
                if not flags & 1 or flags & 8:
                    continue
                ip = socket.inet_ntoa(fcntl.ioctl(sock, 0x8915, request)[20:24])
                if not private_ip(ip):
                    continue
                broadcast = (socket.inet_ntoa(fcntl.ioctl(sock, 0x8919, request)[20:24])
                             if flags & 2 else "")
                addresses.append((ip, broadcast))
            except OSError:
                continue
    return addresses


def valid_port(port):
    return type(port) is int and 1 <= port <= 65535


def fingerprint(cert_data):
    return hashlib.sha256(cert_data).hexdigest()


class Identity:
    def __init__(self, directory):
        self.cert = directory / "device.pem"
        self.key = directory / "device.key"
        if not self.cert.exists() or not self.key.exists():
            # OpenSSL creates a self-signed device identity. Pairing pins its fingerprint.
            from tempfile import TemporaryDirectory

            with TemporaryDirectory(dir=directory) as scratch:
                generated_cert = os.path.join(scratch, "cert")
                generated_key = os.path.join(scratch, "key")
                subprocess.run(
                    ["openssl", "req", "-x509", "-newkey", "ed25519", "-noenc",
                     "-keyout", generated_key, "-out", generated_cert,
                     "-subj", "/CN=Kronosync device", "-days", "3650"],
                    check=True, capture_output=True, timeout=10,
                )
                replace_bytes(self.key, Path(generated_key).read_bytes())
                replace_bytes(self.cert, Path(generated_cert).read_bytes())
        self.id = fingerprint(ssl.PEM_cert_to_DER_cert(self.cert.read_text()))

    def server_context(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.load_cert_chain(self.cert, self.key)
        return context


class Server(ThreadingHTTPServer):
    """Keep unattended request sockets and TLS handshakes bounded."""

    daemon_threads = True
    request_queue_size = 16

    def __init__(self, address, handler, context=None):
        self.context = context
        self.slots = BoundedSemaphore(16)
        super().__init__(address, handler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(4)
        return connection, address

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            if self.context:
                try:
                    request = self.context.wrap_socket(request, server_side=True)
                except (OSError, ssl.SSLError):
                    request.close()
                    return
            super().process_request_thread(request, address)
        finally:
            self.slots.release()

    def verify_request(self, request, address):
        return private_ip(address[0])

    def handle_error(self, request, address):
        if not isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError, ssl.SSLError)):
            super().handle_error(request, address)


class Network:
    def __init__(self, sync, identity, port=PORT, bind="0.0.0.0"):
        self.sync = sync
        self.identity = identity
        self.bind, self.port = bind, port
        self.discovered = {}
        self.invite = None
        self.invite_lock, self.discovery_lock = Lock(), Lock()
        self.kick, self.stop = Event(), Event()
        self.force_sync = Event()
        self.server = None
        self.udp = None
        self.thread = []

    def start(self):
        network = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                if self.path not in ("/v1/pair", "/v1/sync"):
                    respond(self, 404, {"error": "Not found."})
                    return
                try:
                    if self.path == "/v1/pair":
                        data = read_request(self, 8 * 1024)
                        result = network.accept_invite(data, self.client_address[0])
                    else:
                        device = self.headers.get("X-Kronosync-Device", "")
                        peer = network.sync.peer_config().get(device)
                        if not peer or not hmac.compare_digest(
                            self.headers.get("Authorization", ""), f'Bearer {peer["secret"]}'
                        ):
                            respond(self, 403, {"error": "Device is not paired."})
                            return
                        network.sync.receive(device, read_request(self))
                        result = network.sync.payload()
                    respond(self, 200, result)
                except PermissionError as exc:
                    respond(self, 403, {"error": str(exc)})
                except (ValueError, TypeError, KeyError) as exc:
                    respond(self, 400, {"error": str(exc)})
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    pass
                except OSError:
                    LOG.exception("Could not handle LAN update")
                    respond(self, 503, {"error": "Peer could not save its state."})

        self.server = Server((self.bind, self.port), Handler, self.identity.server_context())
        self.port = self.server.server_address[1]
        self.thread.append(Thread(target=self.server.serve_forever, daemon=True))
        self.thread.append(Thread(target=self.discovery_loop, daemon=True))
        self.thread.append(Thread(target=self.poll_loop, daemon=True))
        for task in self.thread:
            task.start()

    def close(self):
        self.stop.set()
        self.kick.set()
        if self.server:
            self.server.shutdown()
            self.server.server_close()
        if self.udp:
            self.udp.close()
        for thread in self.thread:
            thread.join(timeout=2)

    def sync_now(self):
        self.force_sync.set()
        self.kick.set()

    def discover_list(self):
        with self.discovery_lock:
            now = time.monotonic()
            return {
                key: value.copy() for key, value in self.discovered.items()
                if now - value["seen"] < 40
            }

    def discovery_loop(self):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.udp = sock
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self.bind, self.port))
            sock.settimeout(1)
        except OSError as exc:
            self.sync.net_error = f"LAN discovery is unavailable: {exc.strerror or exc}."
            return
        next_announce = 0.0
        while not self.stop.is_set():
            now = time.monotonic()
            if now >= next_announce:
                next_announce = now + 9
                if self.sync.config["discover"]:
                    packet = encode({"app": PACKET, "id": self.identity.id,
                                     "name": self.sync.config["name"], "port": self.port})
                    for address in {broadcast for _, broadcast in interfaces() if broadcast}:
                        try:
                            sock.sendto(packet, (address, self.port))
                        except OSError:
                            continue
            try:
                packet, (address, _) = sock.recvfrom(2048)
            except TimeoutError:
                continue
            except OSError:
                return
            if not self.sync.config["discover"] or not private_ip(address):
                continue
            try:
                info = json.loads(packet)
                device = info["id"]
                if (info["app"] != PACKET or not valid_id(device) or device == self.identity.id
                        or not valid_name(info["name"]) or not valid_port(info["port"])):
                    continue
            except (ValueError, TypeError, KeyError):
                continue
            with self.discovery_lock:
                if len(self.discovered) > 256:
                    self.discovered = {
                        key: value for key, value in self.discovered.items()
                        if now - value["seen"] < 40
                    }
                if len(self.discovered) <= 256:
                    self.discovered[device] = {
                        "name": info["name"], "address": address, "port": info["port"],
                        "seen": now,
                    }

    def make_invite(self):
        if self.server is None:
            raise ValueError("The LAN service is unavailable.")
        addresses = ([ip for ip, _ in interfaces()] if self.bind == "0.0.0.0" else [self.bind])
        if not addresses:
            raise ValueError("No private IPv4 network connection was found.")
        value = secrets.token_urlsafe(32)
        with self.invite_lock:
            self.invite = {"secret": value, "expires": time.monotonic() + 300}
        body = {"id": self.identity.id, "secret": value, "port": self.port,
                "addresses": addresses[:8], "name": self.sync.config["name"]}
        return "KS1." + base64.urlsafe_b64encode(encode(body)).decode().rstrip("=")

    def accept_invite(self, data, address):
        if not isinstance(data, dict):
            raise ValueError("Invalid pairing request.")
        device, secret, name, port = (data.get(field) for field in ("id", "invite", "name", "port"))
        if (not valid_id(device) or device == self.identity.id or not isinstance(secret, str)
                or not valid_name(name) or not valid_port(port)):
            raise ValueError("Invalid pairing request.")
        with self.invite_lock:
            invite = self.invite
            if (not invite or time.monotonic() > invite["expires"]
                    or not hmac.compare_digest(secret, invite["secret"])
                    or invite.get("used_by", device) != device):
                raise PermissionError("The invite expired or was already used. Generate a new one.")
            key = invite.get("peer_key") or secrets.token_urlsafe(32)
            self.sync.set_peer(device, {"secret": key, "address": address, "port": port, "name": name})
            invite.update(used_by=device, peer_key=key)
        self.kick.set()
        return {"secret": key, "name": self.sync.config["name"]}

    def request(self, address, port, expected, path, data, secret=None):
        if not private_ip(address) or not valid_port(port) or not valid_id(expected):
            raise ValueError("Use a private IPv4 address and a valid pairing fingerprint.")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        # Verify the pinned leaf certificate before sending invites, tokens, or game data.
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        connection = http.client.HTTPSConnection(address, port, timeout=2.5, context=context)
        try:
            connection.connect()
            actual = fingerprint(connection.sock.getpeercert(binary_form=True))
            if not hmac.compare_digest(expected, actual):
                raise ValueError("Device certificate does not match the pairing fingerprint.")
            headers = {"Content-Type": "application/json"}
            if secret:
                headers.update({"X-Kronosync-Device": self.identity.id,
                                "Authorization": f"Bearer {secret}"})
            connection.request("POST", path, encode(data), headers)
            response = connection.getresponse()
            body = response.read(MAX_BODY + 1)
            if len(body) > MAX_BODY:
                raise ValueError("Peer reply exceeds the supported size.")
            result = json.loads(body)
            if response.status != 200:
                raise ValueError(result.get("error", "Peer refused the request."))
            return result
        finally:
            connection.close()

    def join(self, code, override=""):
        if self.server is None:
            raise ValueError("The LAN service is unavailable.")
        if not isinstance(code, str) or not code.startswith("KS1.") or len(code) > 4096:
            raise ValueError("Paste the full Kronosync invite code.")
        try:
            raw = code[4:]
            info = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
            remote, port, secret, addresses = (info[key] for key in ("id", "port", "secret", "addresses"))
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError("The invite code is malformed.") from exc
        if (not valid_id(remote) or remote == self.identity.id or not valid_port(port)
                or not isinstance(secret, str) or len(secret) != 43
                or not isinstance(addresses, list) or len(addresses) > 8):
            raise ValueError("The invite is invalid or belongs to this device.")
        found = self.discover_list().get(remote)
        if found:
            addresses = [found["address"], *addresses]
        if override:
            if not private_ip(override):
                raise ValueError("Enter the other machine’s private IPv4 address.")
            addresses = [override]
        errors = []
        for address in list(dict.fromkeys(ip for ip in addresses if private_ip(ip)))[:4]:
            try:
                result = self.request(address, port, remote, "/v1/pair", {
                    "id": self.identity.id, "name": self.sync.config["name"],
                    "port": self.port, "invite": secret,
                })
                key, name = result["secret"], result["name"]
                if not isinstance(key, str) or len(key) != 43 or not valid_name(name):
                    raise ValueError("Peer returned an invalid pairing response.")
                self.sync.set_peer(remote, {"secret": key, "address": address, "port": port, "name": name})
                self.kick.set()
                return {"name": name}
            except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as exc:
                errors.append(str(exc))
        message = errors[-1] if errors else "No private address in the invite."
        raise ValueError(f"Could not pair. {message}")

    def poll(self):
        peers, known = self.sync.peer_config(), self.discover_list()
        for device, peer in peers.items():
            if self.stop.is_set():
                return
            entries = [(peer["address"], peer["port"])]
            if self.sync.config["discover"] and device in known:
                entries.insert(0, (known[device]["address"], known[device]["port"]))
            for address, port in dict.fromkeys(entries):
                try:
                    payload = self.request(
                        address, port, device, "/v1/sync", self.sync.payload(), peer["secret"]
                    )
                    self.sync.receive(device, payload)
                    if (address, port) != (peer["address"], peer["port"]):
                        self.sync.update_peer_address(device, peer["secret"], address, port)
                    break
                except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException) as exc:
                    LOG.debug("Exchange with %s failed: %s", peer["name"], exc)

    def poll_loop(self):
        while not self.stop.is_set():
            self.kick.clear()
            force = self.force_sync.is_set()
            self.force_sync.clear()
            self.poll()
            if force and not self.stop.is_set():
                self.sync.refresh(force=True)
            self.kick.wait(10)
