#!/usr/bin/env python3
"""Webhook server — Phase 1: store usernames from Clay (no X API calls)."""

from __future__ import annotations

import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import stream_lib as lib  # noqa: E402


class WebhookHandler(BaseHTTPRequestHandler):
    server_version = "XStreamWebhook/2.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[webhook] {self.address_string()} - {fmt % args}")

    def _json_response(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, indent=2).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict | list:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        if not raw.strip():
            return {}
        return json.loads(raw)

    def _authorized(self) -> bool:
        secret = os.environ.get("WEBHOOK_SECRET", "")
        if not secret:
            return True
        auth = self.headers.get("Authorization", "")
        if auth == f"Bearer {secret}":
            return True
        if self.headers.get("X-Webhook-Secret") == secret:
            return True
        return False

    def _path(self) -> str:
        return urlparse(self.path).path.rstrip("/") or "/"

    def do_GET(self) -> None:  # noqa: N802
        if not self._authorized():
            self._json_response(401, {"ok": False, "error": "unauthorized"})
            return

        path = self._path()
        if path == "/health":
            self._json_response(200, {"ok": True, "service": "x-stream-webhook", "phase": 1})
            return
        if path == "/webhook/stream/users":
            self._json_response(200, {"ok": True, **lib.get_store_summary()})
            return
        self._json_response(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        path = self._path()
        if path != "/webhook/stream/users":
            self._json_response(404, {"ok": False, "error": "not_found"})
            return

        if not self._authorized():
            self._json_response(401, {"ok": False, "error": "unauthorized"})
            return

        try:
            payload = self._read_json()

            # Optional escape hatch — immediately push to X (old behavior).
            if isinstance(payload, dict) and payload.get("sync_to_x") is True:
                action = lib.extract_usernames_from_payload(payload)
                dry_run = payload.get("dry_run") is True
                if action["mode"] == "sync":
                    result = lib.apply_stream_changes(
                        mode="sync",
                        usernames=action["usernames"],
                        dry_run=dry_run,
                    )
                else:
                    result = lib.apply_stream_changes(
                        mode="patch",
                        to_add=action["add"],
                        to_remove=action["remove"],
                        dry_run=dry_run,
                    )
                self._json_response(200, {"ok": True, "phase": "sync_to_x", **result})
                return

            result = lib.store_users_from_payload(payload)
            self._json_response(200, {"ok": True, **result})
        except json.JSONDecodeError:
            self._json_response(400, {"ok": False, "error": "invalid_json"})
        except ValueError as exc:
            self._json_response(400, {"ok": False, "error": str(exc)})
        except lib.StreamApiError as exc:
            print(f"[webhook] X API error {exc.status}: {exc.payload}", flush=True)
            status = 429 if exc.status == 429 else 502
            self._json_response(
                status, {"ok": False, "error": "x_api_error", "detail": exc.payload}
            )
        except Exception as exc:  # pragma: no cover
            self._json_response(500, {"ok": False, "error": str(exc)})


def main() -> None:
    lib.load_env()
    host = os.environ.get("WEBHOOK_HOST", "0.0.0.0")
    port = int(os.environ.get("WEBHOOK_PORT", "8787"))
    secret = os.environ.get("WEBHOOK_SECRET", "")
    server = ThreadingHTTPServer((host, port), WebhookHandler)
    print(f"X stream webhook (phase 1: store only) on http://{host}:{port}")
    print("  POST /webhook/stream/users   — Clay sends usernames here")
    print("  GET  /webhook/stream/users   — list stored usernames")
    print("  GET  /health")
    if secret:
        print("  Auth: Authorization: Bearer <WEBHOOK_SECRET>")
    else:
        print("  Warning: WEBHOOK_SECRET not set")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
