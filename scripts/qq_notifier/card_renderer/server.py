"""Lightweight stdlib HTTP microservice for rendering GitHub notification PNG cards."""
from __future__ import annotations

import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import sys
import time

from channel_sync import handle_channel_sync
from render_github_card import render_github_card_png

HOST = os.environ.get("CARD_RENDERER_HOST", "127.0.0.1")
PORT = int(os.environ.get("CARD_RENDERER_PORT", "9345"))
TOKEN = os.environ.get("CARD_RENDERER_TOKEN", "").strip()
MAX_BODY_BYTES = 256 * 1024


def _authorized(header_value: str) -> bool:
    if not TOKEN:
        return True
    expected = f"Bearer {TOKEN}"
    return hmac.compare_digest(header_value.strip(), expected)


class CardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        sys.stdout.write(f"[qq-card-renderer] {self.address_string()} - {fmt % args}\n")
        sys.stdout.flush()

    def _send_json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path.rstrip("/") in ("/health", "/qq-card-render/health"):
            self._send_json(200, {"ok": True, "service": "qq-card-renderer"})
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        route = self.path.rstrip("/")
        if route not in ("/render", "/qq-card-render", "/channel-sync", "/qq-channel-sync"):
            self._send_json(404, {"error": "not_found"})
            return
        if not _authorized(self.headers.get("Authorization", "")):
            self._send_json(401, {"error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "invalid_content_length"})
            return
        if length <= 0 or length > MAX_BODY_BYTES:
            self._send_json(413 if length > MAX_BODY_BYTES else 400, {"error": "invalid_body_size"})
            return
        try:
            body = self.rfile.read(length)
            spec = json.loads(body.decode("utf-8"))
            if not isinstance(spec, dict):
                raise ValueError("payload must be an object")
        except Exception as exc:
            self._send_json(400, {"error": f"invalid_json: {exc}"})
            return

        if route in ("/channel-sync", "/qq-channel-sync"):
            t0 = time.monotonic()
            try:
                res = handle_channel_sync(spec)
            except Exception as exc:
                sys.stderr.write(f"[qq-card-renderer] channel_sync_error: {exc}\n")
                sys.stderr.flush()
                self._send_json(500, {"ok": False, "error": "channel_sync_failed"})
                return
            res["ms"] = int((time.monotonic() - t0) * 1000)
            self._send_json(200 if res.get("ok") else 502, res)
            return

        t0 = time.monotonic()
        try:
            png = render_github_card_png(spec)
        except Exception as exc:
            sys.stderr.write(f"[qq-card-renderer] render_error: {exc}\n")
            sys.stderr.flush()
            self._send_json(500, {"error": "render_failed"})
            return

        dt_ms = int((time.monotonic() - t0) * 1000)
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(png)))
        self.send_header("X-Render-Ms", str(dt_ms))
        self.end_headers()
        self.wfile.write(png)


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), CardHandler)
    sys.stdout.write(f"[qq-card-renderer] listening on http://{HOST}:{PORT}\n")
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
