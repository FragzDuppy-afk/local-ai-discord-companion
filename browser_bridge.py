# browser_bridge.py
# Localhost-only receiver (127.0.0.1) for the Firefox bookmarklet.
# Buffers up to 4 highlighted tab captures for multi-tab synthesis in AI_Bot.py.

from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import threading
import time

BRIDGE_HOST = "127.0.0.1"
BRIDGE_PORT = int(os.getenv("BROWSER_BRIDGE_PORT", "8765"))
MAX_CAPTURE_CHARS = 3500
MAX_BUFFERED_TABS = 4

_state_lock = threading.Lock()
_tab_buffer: deque[dict] = deque(maxlen=MAX_BUFFERED_TABS)


def _get_bridge_token() -> str:
    """Reads the shared token live so .env load order never blanks it."""
    return os.getenv("BROWSER_BRIDGE_TOKEN", "").strip()


class _BridgeHandler(BaseHTTPRequestHandler):
    def _send_json(self, status_code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        # Required so Firefox bookmarklets can POST from HTTPS webpages to 127.0.0.1.
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Bridge-Token")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        self._send_json(204, {})

    def do_GET(self) -> None:
        from urllib.parse import parse_qs, urlparse

        parsed = urlparse(self.path)
        if parsed.path != "/send":
            self._send_json(404, {"ok": False, "error": "ERR_UNKNOWN_PATH"})
            return

        qs = parse_qs(parsed.query)
        token = (qs.get("token") or [""])[0].strip()
        expected = _get_bridge_token()
        if not expected or token != expected:
            self._send_json(401, {"ok": False, "error": "ERR_UNAUTHORIZED"})
            return

        text = (qs.get("text") or [""])[0].strip()[:MAX_CAPTURE_CHARS]
        if not text:
            self._send_json(422, {"ok": False, "error": "ERR_EMPTY_SELECTION"})
            return

        entry = {
            "title": (qs.get("title") or [""])[0].strip()[:200],
            "url": (qs.get("url") or [""])[0].strip()[:500],
            "text": text,
            "captured_at": time.time(),
        }
        with _state_lock:
            _tab_buffer.append(entry)
            count = len(_tab_buffer)

        body = (
            f"<html><body style='font-family:sans-serif;padding:16px'>"
            f"Queued tab #{count} ({len(text)} chars). You can close this tab."
            f"<script>setTimeout(()=>window.close(),900);</script></body></html>"
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        if self.path != "/tab":
            self._send_json(404, {"ok": False, "error": "ERR_UNKNOWN_PATH"})
            return

        expected = _get_bridge_token()
        if not expected or self.headers.get("X-Bridge-Token", "") != expected:
            self._send_json(401, {"ok": False, "error": "ERR_UNAUTHORIZED"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"ok": False, "error": "ERR_BAD_JSON"})
            return

        text = str(data.get("text", "")).strip()[:MAX_CAPTURE_CHARS]
        if not text:
            self._send_json(422, {"ok": False, "error": "ERR_EMPTY_SELECTION"})
            return

        entry = {
            "title": str(data.get("title", "")).strip()[:200],
            "url": str(data.get("url", "")).strip()[:500],
            "text": text,
            "captured_at": time.time(),
        }
        with _state_lock:
            _tab_buffer.append(entry)
            count = len(_tab_buffer)

        self._send_json(200, {"ok": True, "buffered_tabs": count, "chars": len(text)})

    def log_message(self, format: str, *args) -> None:
        return


def start_bridge_thread() -> ThreadingHTTPServer:
    """Starts the loopback server on a daemon thread so shutdown stays automatic."""
    server = ThreadingHTTPServer((BRIDGE_HOST, BRIDGE_PORT), _BridgeHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def consume_tab_context(max_age_seconds: int = 900) -> str:
    """Formats and clears fresh tab captures (default 15 min window) for one synthesis turn."""
    now = time.time()
    with _state_lock:
        fresh = [
            item
            for item in _tab_buffer
            if (now - item["captured_at"]) <= max_age_seconds
        ]
        _tab_buffer.clear()

    if not fresh:
        return ""

    blocks = []
    for idx, item in enumerate(fresh, start=1):
        blocks.append(
            f"[Tab {idx}] {item['title']} ({item['url']})\n{item['text']}"
        )
    return "\n\n".join(blocks)
