"""Loopback dashboard with optional authenticated owner decisions."""

import hmac
import json
import logging
import re
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from paw.dashboard import inbox
from paw.dashboard.page import render, render_main
from paw.store.repo import StaleJob

log = logging.getLogger("paw.dashboard")
REFRESH_S = 10
_PENDING = ('<!doctype html><meta charset="utf-8"><meta name="viewport" '
            'content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="10">'
            "<p style='font:16px sans-serif;padding:24px'>準備中です (GitHub から読み込み中)。"
            "10 秒後に自動で再読込します。</p>")


class Cached:
    """Requests read the last built model at once; building runs in the background.
    A failed build keeps the previous model."""

    def __init__(self, build):
        self._build = build
        self._model = None
        self._lock = threading.Lock()

    def get(self):
        return self._model

    def refresh(self) -> None:
        try:
            with self._lock:
                self._model = self._build(datetime.now(UTC).isoformat())
        except Exception:
            log.exception("dashboard build failed; keeping the previous model")

    def start(self, every=REFRESH_S) -> None:
        def loop():
            while True:
                self.refresh()
                stop.wait(every)
        stop = threading.Event()
        threading.Thread(target=loop, daemon=True).start()


_SHOT = re.compile(r"^/evidence/([\w.-]+\.png)$")


def make_server(page: Cached, port: int, evidence_dir=None, *, decision_token=None,
                decide=None) -> ThreadingHTTPServer:
    if decide is not None and not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", decision_token or ""):
        raise ValueError("Set PAW_DASHBOARD_TOKEN to an operation key of 32–128 URL-safe characters.")
    expected = ("Bearer " + decision_token).encode("ascii") if decide is not None else None
    shots = Path(evidence_dir) if evidence_dir else None

    class Handler(BaseHTTPRequestHandler):
        def _png(self, name):
            f = shots / name if shots else None
            if not (f and f.is_file() and f.resolve().parent == shots.resolve()):
                self.send_error(404)
                return
            data = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if (m_shot := _SHOT.match(self.path)):
                self._png(m_shot[1])
                return
            m = page.get()
            if self.path in ("/", "/index.html"):
                html = render(m, inbox=expected is not None) if m is not None else _PENDING
            elif self.path == "/main":
                html = render_main(m) if m is not None else "<p>準備中です</p>"
            elif expected is not None and self.path == "/inbox":
                html = inbox.render(m)
            elif expected is not None and self.path == "/inbox/cards":
                html = inbox.cards(m)
            else:
                self.send_error(404)
                return
            body = html.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if expected is None or self.path != "/inbox/decision":
                self.send_error(404)
                return
            try:
                origin = urlsplit(self.headers.get("Origin", ""))
            except ValueError:
                self.send_error(403)
                return
            authorization = self.headers.get("Authorization", "").encode("latin-1")
            if (origin.scheme not in ("https", "http") or not origin.netloc
                    or origin.netloc != self.headers.get("Host") or origin.path or origin.query
                    or origin.fragment or not hmac.compare_digest(authorization, expected)):
                self.send_error(403)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 32768 or self.headers.get_content_type() != "application/json":
                    raise ValueError("Invalid request body")
                self.connection.settimeout(5)
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict):
                    raise ValueError("Invalid decision")
                decide(data.get("job_id"), data.get("version"), data.get("action"), data.get("answer"))
            except (KeyError, StaleJob):
                self.send_error(409, "Job changed")
                return
            except (OSError, ValueError):
                self.send_error(400, "Invalid decision")
                return
            page.refresh()
            self.send_response(204)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def log_message(self, fmt, *args):
            log.debug("http " + fmt, *args)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)
