"""Serve the standalone Quai Mining Advisor on IPv4 loopback."""

import argparse
import fcntl
import os
import secrets
import sqlite3
import stat
from pathlib import Path
from threading import Thread

from advisor import Advisor
from chain_provider import OFFICIAL, RemoteNetwork
from local_http import LocalHandler, LocalServer as LoopbackServer, private_password
from market_valuation import GeckoTerminal

ASSETS = Path(__file__).resolve().parent / "advisor_web"
STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/style.css": ("style.css", "text/css; charset=utf-8"),
          "/app.js": ("app.js", "text/javascript; charset=utf-8")}


class Application:
    def __init__(self, advisor):
        self.advisor = advisor
        self.csrf = secrets.token_urlsafe(32)


class Handler(LocalHandler):
    server_version = "QuaiAdvisor"

    def do_GET(self):
        if not self.authorized():
            return
        try:
            if self.path in STATIC:
                name, content_type = STATIC[self.path]
                self.reply(200, (ASSETS / name).read_bytes(), content_type)
            elif self.path == "/api/status":
                app = self.server.application
                self.json(200, {**app.advisor.status(), "csrf": app.csrf})
            else:
                self.json(404, {"error": "Route unavailable."})
        except (OSError, sqlite3.Error):
            self.json(503, {"error": "Advisor data is unavailable."})

    def do_POST(self):
        if not self.authorized():
            return
        if not self.header_is("Origin", self.server.origin) or not self.header_is("X-CSRF-Token", self.server.csrf):
            self.json(403, {"error": "Same-origin request and CSRF token required."})
            return
        if self.path != "/api/preferences":
            self.json(404, {"error": "Route unavailable."})
            return
        try:
            self.server.application.advisor.update_preferences(self.read_json(2048))
            self.json(200, {"saved": True})
        except ValueError as exc:
            self.json(400, {"error": str(exc)})
        except (TypeError, RecursionError):
            self.json(400, {"error": "Invalid preferences."})
        except (OSError, sqlite3.Error):
            self.json(503, {"error": "Preferences could not be saved."})


class LocalServer(LoopbackServer):
    def __init__(self, port, password, application):
        super().__init__(port, password, application, Handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8766, help="Local dashboard port (default 8766)")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if os.environ.get("XDG_STATE_HOME"):
        root = Path(os.environ["XDG_STATE_HOME"])
        if not root.is_absolute():
            parser.error("XDG_STATE_HOME must be an absolute path")
    else:
        root = Path.home() / ".local" / "state"
    workspace = root / "quai-advisor"
    try:
        workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = workspace.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("The advisor state directory must be private and owned by the operator.")
        lock_fd = os.open(workspace / "advisor.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(lock_fd) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            database = workspace / "advisor.sqlite3"
            fd = os.open(database, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            with os.fdopen(fd) as db_file:
                info = os.fstat(db_file.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise PermissionError("The advisor database must be a private file owned by the operator.")
            feed = RemoteNetwork(OFFICIAL["url"], OFFICIAL["chain_id"], OFFICIAL["genesis_hash"],
                                 expected_location=OFFICIAL["location"])
            advisor = Advisor(database, feed, market_provider=GeckoTerminal())
            password_path = workspace / "operator-password"
            password = private_password(password_path)
            with LocalServer(args.port, password, Application(advisor)) as server:
                print(f"Quai Mining Advisor at {server.origin}/", flush=True)
                print(f"Sign in as operator. Password file {password_path}", flush=True)
                worker = Thread(target=advisor.run, daemon=True)
                worker.start()
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
                finally:
                    advisor.stop.set()
                    advisor.wake.set()
                    worker.join()
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"Advisor unavailable. {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
