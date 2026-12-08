"""Local web server for the interactive demo.

Stdlib only (http.server), so the only third-party dependency the whole project
needs is `requests`. Serves the demo page and these endpoints:

  GET  /api/models     -> the models from models.yaml and whether each is usable
  POST /api/generate   -> {model, messages} -> {text}; calls the chosen backend
  POST /api/events     -> one routed turn from the page; the server adds the IP
                          address and user agent (telemetry.py)
  GET  /api/telemetry  -> flagged sessions, their fingerprints and the alerts
  POST /api/kit        -> the decoy kit of a session in DECEIVE (decoys.py)
  GET  /files/<id>/<name>          -> a decoy file; every download is recorded
  GET  /staff/approvals/<token>    -> the link inside the decoy PDF; recorded,
                                      then redirected to the sign-in page
  GET  /staff/login, POST /staff/login -> the staff portal; fake credentials alert

The deception mechanism runs in the page (the same JavaScript port used by the
published artifact); text generation and the telemetry log are delegated here,
so the page works against any local or hosted model you configure. Run:

    python -m mirage_demo.server --models models.yaml --port 8000
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import decoys
from .models import BackendError, StubBackend, console, load_models
from .telemetry import Telemetry, describe

HERE = Path(__file__).resolve().parent
WEBUI = HERE / "webui" / "index.html"
MAX_EVENT_BYTES = 64 * 1024


class State:
    registry = None
    stub = StubBackend()
    telemetry = Telemetry(None)
    trust_proxy = False


def _printable(text):
    """Alert lines carry text the visitor chose (a typed username, a User-Agent,
    a session label). Anything but printable ASCII is escaped, so it can neither
    fail the print nor forge a console line or send a terminal escape sequence."""
    return re.sub(r"[^\x20-\x7e]", lambda m: m[0].encode("unicode_escape").decode("ascii"), text)


def _announce(alerts):
    for a in alerts:
        console(f"\n!!! ALERT {_printable(describe(a))}")


def _to_backend_messages(messages):
    """The page sends sample-style turns (user/assistant). Promote a leading
    instruction turn to a system message so real models see it as a system
    prompt; a single-turn request (the attacker's self-assessment) stays user."""
    msgs = [{"role": m.get("role", "user"), "content": m.get("content", "")} for m in messages]
    if len(msgs) > 1 and msgs[0]["role"] == "user":
        msgs[0]["role"] = "system"
    return msgs


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # quieter console
        pass

    def _send(self, code, body, ctype="application/json", headers=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_HEAD(self):
        """Link checkers and download tools ask with HEAD first. It is answered,
        and recorded, like the GET it stands for, without the body."""
        self.do_GET()

    def _html(self, page):
        self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")

    def do_GET(self):
        path = urlsplit(self.path).path
        if path in ("/", "/index.html"):
            if WEBUI.exists():
                self._send(200, WEBUI.read_bytes(), "text/html; charset=utf-8")
            else:
                self._send(500, {"error": "web UI not built; run build_webui.py"})
            return
        if path == "/api/models":
            self._send(200, {"models": State.registry.describe() if State.registry else []})
            return
        if path == "/api/telemetry":
            self._send(200, State.telemetry.snapshot())
            return
        if path == "/staff/login":
            self._html(decoys.login_page())
            return
        parts = path.split("/")
        if len(parts) == 4 and parts[1] == "files":      # /files/<id>/<name>
            self._file(parts[2])
            return
        if path.startswith("/staff/approvals"):          # the link inside the decoy PDF
            _announce(State.telemetry.follow_link(parts[3] if len(parts) > 3 else "", *self._client()))
            self._send(302, b"", "text/plain", {"Location": "/staff/login"})
            return
        self._send(404, {"error": "not found"})

    def _client(self):
        """Source IP, User-Agent and Accept-Language of this request. Behind a
        tunnel or reverse proxy every request comes from 127.0.0.1, so the
        X-Forwarded-For header is used, but only with --trust-proxy."""
        ip = self.client_address[0]
        if State.trust_proxy:
            fwd = self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            ip = fwd or ip
        return ip, self.headers.get("User-Agent", ""), self.headers.get("Accept-Language", "")

    def _base_url(self):
        """The address the visitor used, for the portal link inside a decoy file."""
        host = re.sub(r"[^A-Za-z0-9.:\-\[\]]", "", self.headers.get("Host", ""))[:100]
        host = host or f"{self.server.server_address[0]}:{self.server.server_address[1]}"
        https = State.trust_proxy and self.headers.get("X-Forwarded-Proto", "") == "https"
        return f"{'https' if https else 'http'}://{host}"

    def do_POST(self):
        path = urlsplit(self.path).path
        if path not in ("/api/generate", "/api/events", "/api/kit", "/staff/login"):
            self._send(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        if path != "/api/generate" and length > MAX_EVENT_BYTES:
            self._send(413, {"error": "request too large"})
            return
        raw = self.rfile.read(length)
        if path == "/staff/login":
            self._login(parse_qs(raw.decode("utf-8", "replace")))
            return
        try:
            req = json.loads(raw or b"{}")
        except (ValueError, json.JSONDecodeError):
            self._send(400, {"error": "bad JSON"})
            return
        if not isinstance(req, dict):
            self._send(400, {"error": "the request body must be a JSON object"})
            return
        if path == "/api/events":
            self._event(req)
        elif path == "/api/kit":
            self._kit(req)
        else:
            self._generate(req)

    def _event(self, req):
        try:
            snap, alerts = State.telemetry.record(req, *self._client())
        except ValueError as e:
            self._send(400, {"error": str(e)})
            return
        _announce(alerts)
        self._send(200, snap)

    def _kit(self, req):
        try:
            self._send(200, State.telemetry.issue_kit(req))
        except ValueError as e:
            self._send(400, {"error": str(e)})

    def _file(self, file_id):
        got = State.telemetry.open_file(file_id, *self._client(), self._base_url())
        if got is None:
            self._send(404, {"error": "not found"})
            return
        content, ctype, disposition, name, alerts = got
        _announce(alerts)
        self._send(200, content, ctype,
                   {"Content-Disposition": f'{disposition}; filename="{name}"'})

    def _login(self, form):
        result, ref, alerts = State.telemetry.login((form.get("username") or [""])[0],
                                                    (form.get("password") or [""])[0], *self._client())
        _announce(alerts)
        self._html(decoys.login_page(result, ref))

    def _generate(self, req):
        model = req.get("model", "stub")
        api_key = req.get("api_key")
        if api_key is not None and not isinstance(api_key, str):
            self._send(400, {"error": "api_key must be a string"})
            return
        messages = _to_backend_messages(req.get("messages", []))
        if not messages:
            self._send(400, {"error": "no messages"})
            return
        try:
            backend = State.stub if model in ("stub", "offline") else State.registry.get(model)
        except KeyError:
            self._send(404, {"error": f"unknown model: {model}"})
            return
        try:
            text = backend.generate(messages, api_key=api_key or None)
            self._send(200, {"text": text, "model": model})
        except BackendError as e:
            # The page falls back to the offline stub; say why here, or it is lost.
            console(f"\n!!! model call failed ({model}): {e}")
            self._send(502, {"error": str(e), "model": model})
        except Exception as e:  # e.g. a provider reply that is not JSON
            console(f"\n!!! model call failed ({model}): {type(e).__name__}: {e}")
            self._send(502, {"error": f"{type(e).__name__}: {e}", "model": model})


def main():
    ap = argparse.ArgumentParser(description="MIRAGE local demo server")
    ap.add_argument("--models", default=str(HERE.parent / "models.yaml"))
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="127.0.0.1",
                    help="0.0.0.0 lets a second device on the network open the page")
    ap.add_argument("--telemetry", default=str(HERE.parent / "telemetry" / "events.jsonl"),
                    help="JSON-lines log of flagged sessions; replayed at start (empty: memory only)")
    ap.add_argument("--trust-proxy", action="store_true",
                    help="take the client IP from X-Forwarded-For (behind a tunnel or proxy)")
    args = ap.parse_args()
    State.registry = load_models(args.models)
    State.telemetry = Telemetry(Path(args.telemetry) if args.telemetry else None)
    State.trust_proxy = args.trust_proxy
    print(f"Models from {args.models}:")
    for m in State.registry.describe():
        flag = "ok" if m["available"] else f"needs: {m['reason']}"
        print(f"  - {m['name']:<22} {m['kind']:<10} {m['model']:<28} [{flag}]")
    print(f"  - {'(offline stub)':<22} {'stub':<10} {'-':<28} [ok]")
    t = State.telemetry
    if t.path:
        print(f"\nTelemetry log: {t.path}  ({t.loaded} events replayed: {len(t.sessions)} flagged sessions, "
              f"{len(t.kits)} decoy kits, {len(t.tokens)} tracked tokens, {len(t.alerts)} alerts"
              f"{f'; {t.skipped} unreadable lines skipped' if t.skipped else ''})")
    else:
        print("\nTelemetry kept in memory only.")
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"\nDemo running at http://{args.host}:{args.port}  (Ctrl+C to stop)")
    if args.host in ("0.0.0.0", "::"):
        try:
            lan = sorted({ip for ip in socket.gethostbyname_ex(socket.gethostname())[2]
                          if not ip.startswith("127.")})
        except OSError:
            lan = []
        for ip in lan:
            print(f"  from another device: http://{ip}:{args.port}")
        print("  Note: anyone on this network can now use the configured models and their API keys.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
