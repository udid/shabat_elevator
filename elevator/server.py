"""Local microphone service, dashboard, and read-only public timing API."""

from __future__ import annotations

import argparse
import hmac
import json
import logging
import math
import os
import time
from collections import deque
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from threading import Lock, Thread
from urllib.parse import parse_qs, urlsplit

from .analytics import FLOORS, UNREPORTED_FLOOR, VisitorAnalytics
from .state import ObservationStore

ROOT = Path(__file__).resolve().parent.parent


class DashboardHTTPServer(ThreadingHTTPServer):
    # Many always-on screens can poll at the same instant after reconnecting.
    request_queue_size = 128

    def server_close(self):
        try:
            super().server_close()
        finally:
            if getattr(self, "owns_analytics", False) and self.analytics is not None:
                self.analytics.close()


def load_env(path):
    if path.exists():
        for raw in path.read_text(encoding="utf-8-sig").splitlines():
            line = raw.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


class StatsAccess:
    """Limit guesses per client and across the listener, using only short-lived memory."""

    window_seconds = 300
    client_limit = 5
    total_limit = 60

    def __init__(self, password):
        self._password = password.encode("utf-8") if password and not password.startswith("replace-") else None
        self._failures = deque()
        self._lock = Lock()

    def check(self, authorization, client):
        if self._password is None:
            return 503, 0
        scheme, _, password = authorization.partition(" ")
        if scheme.lower() != "bearer" or not password:
            return 401, 0
        with self._lock:
            now = time.monotonic()
            cutoff = now - self.window_seconds
            while self._failures and self._failures[0][0] <= cutoff:
                self._failures.popleft()
            recent = [timestamp for timestamp, address in self._failures if address == client]
            if len(recent) >= self.client_limit:
                return 429, math.ceil(recent[0] - cutoff)
            if len(self._failures) >= self.total_limit:
                return 429, math.ceil(self._failures[0][0] - cutoff)
            if hmac.compare_digest(password.encode("utf-8"), self._password):
                return 200, 0
            self._failures.append((now, client))
            return 401, 0


class DashboardHandler(SimpleHTTPRequestHandler):
    cache_control = "no-cache"
    extensions_map = {**SimpleHTTPRequestHandler.extensions_map, ".js": "text/javascript; charset=utf-8",
                      ".json": "application/json; charset=utf-8", ".html": "text/html; charset=utf-8",
                      ".css": "text/css; charset=utf-8"}

    def __init__(self, *args, store, config, stats_access, token="", allowed_origin="", analytics=None, **kwargs):
        self.store, self.config, self.token = store, config, token
        self.analytics = analytics
        self.stats_access = stats_access
        self.allowed_origin = allowed_origin
        super().__init__(*args, directory=str(ROOT / "web"), **kwargs)

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Cache-Control", self.cache_control)
        if self.allowed_origin and self.headers.get("Origin") == self.allowed_origin:
            self.send_header("Access-Control-Allow-Origin", self.allowed_origin)
            self.send_header("Vary", "Origin")
            if urlsplit(self.path).path == "/api/analytics":
                self.send_header("Access-Control-Expose-Headers", "X-Stats-Authenticated, Retry-After")
        super().end_headers()

    def send_json(self, value, status=200, *, headers=None):
        payload = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        for name, content in (headers or {}).items():
            self.send_header(name, content)
        self.end_headers()
        self.wfile.write(payload)

    def stats_client_address(self):
        return self.client_address[0]

    def serve_analytics(self, query):
        self.cache_control = "no-store"
        status, retry_after = self.stats_access.check(self.headers.get("Authorization", ""), self.stats_client_address())
        if status == 401:
            self.send_json({"error": "Unauthorized"}, 401, headers={"WWW-Authenticate": 'Bearer realm="Stats"'})
            return
        if status == 429:
            self.send_json({"error": "Too many attempts"}, 429, headers={"Retry-After": str(retry_after)})
            return
        if status == 503:
            self.send_json({"available": False, "error": "Stats access is not configured"}, 503)
            return
        headers = {"X-Stats-Authenticated": "1"}
        try:
            params = parse_qs(query, keep_blank_values=True, max_num_fields=2)
            if any(key not in ("start", "end") or len(values) != 1
                   for key, values in params.items()):
                raise ValueError("Use start and end date parameters only")
            if self.analytics is None:
                self.send_json({"available": False, "error": "Visitor analytics is unavailable"}, 503, headers=headers)
                return
            result = self.analytics.snapshot(**{key: value[0] for key, value in params.items()})
        except ValueError as error:
            self.send_json({"error": str(error)}, 400, headers=headers)
            return
        except Exception:
            self.send_json({"available": False, "error": "Visitor analytics is unavailable"}, 503, headers=headers)
            return
        self.send_json(result, headers=headers)

    def do_GET(self):
        url = urlsplit(self.path)
        path = url.path
        if path == "/api/state":
            self.cache_control = "no-store"
            if self.analytics is not None:
                try:
                    params = parse_qs(url.query, keep_blank_values=True, max_num_fields=8)
                    visitor = params.get("visitor", [])
                    if len(visitor) == 1:
                        selection = params.get("floor", [])
                        floor = UNREPORTED_FLOOR
                        if len(selection) == 1:
                            if selection[0] == "none":
                                floor = None
                            elif selection[0] in {str(value) for value in FLOORS}:
                                floor = int(selection[0])
                        self.analytics.record(visitor[0], floor=floor)
                except Exception:
                    # A failed statistics disk must never break elevator state.
                    pass
            state = self.store.snapshot()
            state["monitorOnly"] = self.config.get("monitorOnly", False)
            self.send_json(state)
        elif path == "/api/analytics":
            self.serve_analytics(url.query)
        elif path == "/api/health":
            self.send_json({"ok": True, "sourceMode": self.config["sourceMode"]})
        elif path == "/config.json":
            self.send_json(self.config)
        elif path.startswith("/api/"):
            self.send_json({"error": "Not found"}, 404)
        else:
            super().do_GET()

    def list_directory(self, path):
        self.send_error(404)
        return None

    def log_request(self, code="-", size="-"):
        # Do not log presence query identifiers or addresses, including errors.
        path = urlsplit(self.path).path
        if path in ("/api/state", "/api/analytics") or (str(code) == "200" and path == "/api/health"):
            return
        super().log_request(code, size)

    def do_OPTIONS(self):
        self.send_response(204)
        if urlsplit(self.path).path == "/api/analytics":
            self.cache_control = "no-store"
            self.send_header("Allow", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization")
        else:
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.end_headers()

    def do_POST(self):
        path = urlsplit(self.path).path
        if path not in ("/api/observations", "/api/heartbeat"):
            self.send_json({"error": "Not found"}, 404)
            return
        if not self.token or self.token.startswith("replace-"):
            self.send_json({"error": "Ingestion is disabled until INGEST_TOKEN is configured"}, 503)
            return
        supplied = self.headers.get("Authorization", "")
        if not hmac.compare_digest(supplied.encode("utf-8"), ("Bearer " + self.token).encode("utf-8")):
            self.send_json({"error": "Unauthorized"}, 401)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192:
                self.send_json({"error": "Body must contain 1..8192 bytes"}, 413)
                return
            self.connection.settimeout(5)
            payload = json.loads(self.rfile.read(length))
            result = self.store.observe(payload) if path.endswith("observations") else self.store.heartbeat(payload)
            self.send_json(result)
        except (ValueError, TypeError, UnicodeError) as error:
            self.send_json({"error": str(error)}, 400)
        except TimeoutError:
            self.send_json({"error": "Request body timed out"}, 408)


class PublicDashboardHandler(DashboardHandler):
    """Read-only endpoint for a tunnel; never serve files or accept device events."""

    cache_control = "no-store"
    public_paths = frozenset(("/api/state", "/api/health", "/api/analytics"))

    def stats_client_address(self):
        # This listener is bound to loopback behind the Cloudflare tunnel.
        forwarded = self.headers.get("CF-Connecting-IP")
        if forwarded:
            try:
                return str(ip_address(forwarded))
            except ValueError:
                pass
        return super().stats_client_address()

    def do_GET(self):
        if urlsplit(self.path).path in self.public_paths:
            super().do_GET()
        else:
            self.send_json({"error": "Not found"}, 404)

    def do_OPTIONS(self):
        path = urlsplit(self.path).path
        if path == "/api/analytics":
            return super().do_OPTIONS()
        if path not in self.public_paths:
            self.send_json({"error": "Not found"}, 404)
            return
        self.send_response(204)
        self.send_header("Allow", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.end_headers()

    def reject_method(self):
        self.send_response(405)
        self.send_header("Allow", "GET, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_HEAD = reject_method
    do_POST = reject_method
    do_PUT = reject_method
    do_PATCH = reject_method
    do_DELETE = reject_method
    do_CONNECT = reject_method
    do_TRACE = reject_method


def create_server(host="127.0.0.1", port=8000, *, live=False, state_path=None, token=None, stats_password=None,
                  store=None, public=False, runtime_config=None, monitor_only=False,
                  analytics=None, analytics_path=None, analytics_background=True):
    config = json.loads((ROOT / "web" / "config.json").read_text(encoding="utf-8"))
    if live:
        config["sourceMode"] = "live"
        config["liveApiUrl"] = ""
    config["monitorOnly"] = monitor_only
    if store is None:
        store = ObservationStore(state_path, device_id=os.getenv("DEVICE_ID", "begin17-floor7"),
                                 stale_after=config["staleAfterSeconds"], arrival_grace=config["arrivalGraceSeconds"],
                                 default_cycle_seconds=runtime_config["defaultCycleSeconds"] if runtime_config else None,
                                 cycle_tolerance_percent=runtime_config.get("cycleTolerancePercent", 15) if runtime_config else 15,
                                 event_kind="departure")
    handler_class = PublicDashboardHandler if public else DashboardHandler
    owns_analytics = False
    if analytics is None and analytics_path is not None:
        try:
            analytics = VisitorAnalytics(analytics_path, background=analytics_background)
            owns_analytics = True
        except Exception:
            logging.getLogger(__name__).exception("Visitor analytics is unavailable; elevator service will continue")
    handler = partial(handler_class, store=store, config=config,
                      analytics=analytics,
                      stats_access=StatsAccess(stats_password if stats_password is not None else os.getenv("STATS_PASSWORD")),
                      token=token if token is not None else os.getenv("INGEST_TOKEN", ""),
                      allowed_origin=os.getenv("ALLOWED_ORIGIN", ""))
    try:
        server = DashboardHTTPServer(("127.0.0.1" if public else host, port), handler)
    except Exception:
        if owns_analytics:
            analytics.close()
        raise
    server.store = store
    server.analytics = analytics
    server.owns_analytics = owns_analytics
    return server


def main():
    load_env(ROOT / ".env")
    parser = argparse.ArgumentParser(description="Single-elevator Shabbat dashboard")
    parser.add_argument("--host", default=os.getenv("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "8000")))
    parser.add_argument("--public-port", type=int, help="Expose a separate read-only API on 127.0.0.1")
    parser.add_argument("--live", action="store_true", help="Wait for real floor-seven observations")
    parser.add_argument("--detector-config", type=Path, default=os.getenv("DETECTOR_CONFIG"),
                        help="Enable continuous microphone detection using compact calibration JSON")
    parser.add_argument("--audio-device", default=os.getenv("AUDIO_DEVICE"),
                        help="PortAudio input name (recommended) or numeric device index")
    parser.add_argument("--sample-rate", type=int, default=44100)
    parser.add_argument("--monitor-only", action="store_true",
                        help="Test microphone and log candidates without publishing elevator observations")
    parser.add_argument("--diagnostics-dir", type=Path, default=ROOT / "data" / "diagnostics",
                        help="Private rolling recordings and diagnostic event logs for live detection")
    parser.add_argument("--recording-max-gb", type=float, default=16,
                        help="Maximum rolling audio size in decimal GB (default 16); always reserve 20%% free disk")
    parser.add_argument("--no-recording", action="store_true",
                        help="Disable diagnostic audio recording for debugging; retain event logs")
    args = parser.parse_args()
    if not math.isfinite(args.recording_max_gb) or not 0.001 <= args.recording_max_gb <= 1_000_000:
        parser.error("--recording-max-gb must be between 0.001 and 1000000")
    if args.monitor_only and not args.detector_config:
        parser.error("--monitor-only requires --detector-config")
    runtime_config = None
    if args.detector_config:
        if not args.live:
            parser.error("--detector-config requires --live")
        from .runtime_config import validate_runtime_config
        runtime_config = validate_runtime_config(json.loads(args.detector_config.read_text(encoding="utf-8")))
        if args.sample_rate <= 2 * runtime_config["detector"]["frequencyHighHz"]:
            parser.error("--sample-rate must exceed twice the highest detector frequency")
    device = args.audio_device
    if device is not None and device.isdecimal():
        device = int(device)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    server = create_server(args.host, args.port, live=args.live, state_path=ROOT / "data" / "state.json",
                           runtime_config=runtime_config, monitor_only=args.monitor_only,
                           analytics_path=ROOT / "data" / "analytics.sqlite3")
    public_server = None
    public_thread = None
    detector = None
    diagnostics = None
    try:
        if args.public_port is not None:
            if args.public_port == server.server_port:
                raise ValueError("The public API and local ingestion must use different ports")
            public_server = create_server(port=args.public_port, live=args.live, store=server.store, public=True,
                                           monitor_only=args.monitor_only, analytics=server.analytics)
            public_thread = Thread(target=public_server.serve_forever, name="elevator-public-api", daemon=True)
            public_thread.start()
            print(f"Public read-only API: http://127.0.0.1:{public_server.server_port}", flush=True)
        if runtime_config is not None:
            from .detector_service import DetectorSupervisor
            from .diagnostics import Diagnostics
            diagnostics = Diagnostics(args.diagnostics_dir,
                                      max_recording_bytes=max(1, int(args.recording_max_gb * 1_000_000_000)),
                                      recording_enabled=not args.no_recording)
            detector = DetectorSupervisor(server.store, runtime_config, device=device, sample_rate=args.sample_rate,
                                            monitor_only=args.monitor_only, diagnostics=diagnostics)
            detector.start()
        print(f"Elevator dashboard: http://{args.host}:{server.server_port} ({'live' if args.live else 'simulation'})", flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if detector is not None:
            detector.stop()
        if diagnostics is not None:
            diagnostics.close()
        if public_thread is not None and public_thread.is_alive():
            public_server.shutdown()
            public_thread.join()
        if public_server is not None:
            public_server.server_close()
        server.server_close()
