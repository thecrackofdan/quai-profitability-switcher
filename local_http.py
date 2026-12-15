"""Authenticated loopback HTTP primitives for the Quai dashboards."""

import base64
import hmac
import json
import os
import secrets
import stat
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import BoundedSemaphore

from collect import decode_telemetry


class LocalHandler(BaseHTTPRequestHandler):
    server_version = "QuaiLocal"
    sys_version = ""

    def log_message(self, *_):
        pass

    def reply(self, status, body, content_type="application/json", *, authenticate=False):
        self.close_connection = True
        self.send_response(status)
        headers = {
            "Content-Type": content_type, "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
                                       "connect-src 'self'; img-src 'self'; form-action 'self'; "
                                       "base-uri 'none'; frame-ancestors 'none'",
            "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY", "Connection": "close",
            "Content-Length": str(len(body)),
        }
        if authenticate:
            headers["WWW-Authenticate"] = 'Basic realm="Quai local dashboard", charset="UTF-8"'
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, status, payload, **kwargs):
        self.reply(status, json.dumps(payload, allow_nan=False).encode(), **kwargs)

    def send_error(self, code, message=None, explain=None):
        self.json(code, {"error": "Request rejected."})

    def header_is(self, name, expected):
        values = self.headers.get_all(name, [])
        return len(values) == 1 and hmac.compare_digest(values[0].encode("utf-8"), expected.encode("utf-8"))

    def authorized(self):
        if not self.header_is("Host", self.server.authority):
            self.json(403, {"error": "Use the configured loopback address."})
            return False
        if not self.header_is("Authorization", self.server.authorization):
            self.json(401, {"error": "Operator credentials required."}, authenticate=True)
            return False
        return True

    def read_json(self, max_body=16384):
        lengths = self.headers.get_all("Content-Length", [])
        if (self.headers.get_all("Transfer-Encoding") or not self.header_is("Content-Type", "application/json")
                or len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit()
                or len(lengths[0]) > 5 or not 0 < (length := int(lengths[0])) <= max_body):
            raise ValueError("Invalid JSON request.")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ValueError("Incomplete JSON request.")
        body = decode_telemetry(raw)
        if not isinstance(body, dict):
            raise ValueError("Expected a JSON object.")
        return body


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, password, application, handler):
        self.slots = BoundedSemaphore(16)
        self.application = application
        self.authorization = "Basic " + base64.b64encode(f"operator:{password}".encode()).decode()
        self.csrf = application.csrf
        super().__init__(("127.0.0.1", port), handler)
        self.authority = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.authority}"

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(5)
        return connection, address

    def process_request(self, request, address):
        if self.slots.acquire(blocking=False):
            try:
                super().process_request(request, address)
            except BaseException:
                self.slots.release()
                raise
        else:
            self.shutdown_request(request)

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()

    def handle_error(self, request, address):
        pass


def private_password(path):
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise PermissionError
            password = stream.read(256).strip()
            if len(password) < 32 or not password.isascii() or not password.isprintable():
                raise ValueError
            return password
    password = secrets.token_urlsafe(32)
    with os.fdopen(fd, "w") as stream:
        stream.write(password + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    return password
