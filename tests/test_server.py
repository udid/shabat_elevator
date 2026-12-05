import json
import os
import socket
import tempfile
import threading
import unittest
from datetime import timedelta
from http.client import HTTPResponse
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from elevator.analytics import VisitorAnalytics
from elevator.server import create_server, main
from elevator.state import iso, utc_now


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = create_server(port=0, live=True, token="test-only-do-not-use-in-production")
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def test_live_config_and_public_state(self):
        with urlopen(self.base + "/config.json") as response:
            config = json.load(response)
        self.assertEqual(config["sourceMode"], "live")
        self.assertNotIn("INGEST_TOKEN", config)
        with urlopen(self.base + "/api/state") as response:
            self.assertEqual(json.load(response)["mode"], "live")

    def test_ingestion_requires_authentication(self):
        request = Request(self.base + "/api/observations", data=b"{}", method="POST")
        with self.assertRaises(HTTPError) as caught:
            urlopen(request)
        self.assertEqual(caught.exception.code, 401)

    def test_authenticated_observation_requires_configured_cycle(self):
        event = {"deviceId": "begin17-floor7", "eventId": "http-test", "floor": 7, "eventKind": "departure",
                 "observedAt": iso(utc_now()), "cycleSeconds": 570}
        request = Request(self.base + "/api/observations", data=json.dumps(event).encode(),
                          headers={"Authorization": "Bearer test-only-do-not-use-in-production",
                                   "Content-Type": "application/json"}, method="POST")
        with urlopen(request) as response:
            self.assertEqual(json.load(response), {"accepted": False, "reason": "missing_cycle_config"})
        with urlopen(self.base + "/api/state") as response:
            state = json.load(response)
        self.assertIsNone(state["lastDepartureAt"])
        self.assertIsNone(state["cycleSeconds"])
        self.assertIsNone(state["cycleSource"])

    def test_python_source_and_environment_are_not_public(self):
        for path in ("/run_metrics_server.py", "/.env", "/../.env", "/elevator/state.py",
                     "/data/diagnostics/logs/events.jsonl", "/data/diagnostics/recordings/1800000000000.wav"):
            with self.subTest(path=path), self.assertRaises(HTTPError) as caught:
                urlopen(self.base + path)
            self.assertEqual(caught.exception.code, 404)


class PublicServerTests(unittest.TestCase):
    origin = "https://udid.github.io"
    token = "test-only-public-is-read-only"

    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, {"ALLOWED_ORIGIN": cls.origin, "DEVICE_ID": "begin17-floor7"}):
            cls.local = create_server(port=0, live=True, token=cls.token,
                                      runtime_config={"defaultCycleSeconds": 570})
            cls.public = create_server("0.0.0.0", 0, live=True, token=cls.token,
                                       store=cls.local.store, public=True)
        cls.threads = []
        for server in (cls.local, cls.public):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            cls.threads.append(thread)

    @classmethod
    def tearDownClass(cls):
        for server, thread in zip((cls.local, cls.public), cls.threads):
            server.shutdown()
            thread.join()
            server.server_close()

    def request(self, server, path, *, method="GET", payload=None, headers=None):
        body = json.dumps(payload).encode() if payload is not None else b""
        request_headers = {"Host": f"127.0.0.1:{server.server_port}", "Connection": "close", **(headers or {})}
        if payload is not None:
            request_headers["Content-Length"] = str(len(body))
        head = f"{method} {path} HTTP/1.1\r\n"
        head += "".join(f"{name}: {value}\r\n" for name, value in request_headers.items()) + "\r\n"
        with socket.create_connection(("127.0.0.1", server.server_port), timeout=3) as connection:
            # Send each small request together: an HTTP/1.0 rejection can close
            # before a separately sent body, causing a Windows socket reset.
            connection.sendall(head.encode("latin-1") + body)
            with HTTPResponse(connection, method=method) as response:
                response.begin()
                return response.status, response.headers, response.read()

    def test_local_events_and_heartbeat_are_visible_publicly(self):
        observed = utc_now()
        event = {"deviceId": "begin17-floor7", "eventId": "shared-http-event", "floor": 7, "eventKind": "departure",
                 "observedAt": iso(observed), "cycleSeconds": 900}
        headers = {"Authorization": "Bearer " + self.token, "Content-Type": "application/json"}
        with patch.object(self.local.store, "clock", return_value=observed) as clock:
            status, _, body = self.request(self.local, "/api/observations", method="POST",
                                           payload=event, headers=headers)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"accepted": False, "reason": "awaiting_cycle_match"})
            status, _, body = self.request(self.public, "/api/state")
            waiting = json.loads(body)
            self.assertIsNone(waiting["lastDepartureAt"])
            self.assertEqual(waiting["measurementStatus"], "waiting")
            self.assertEqual(waiting["cycleSeconds"], 570)
            self.assertEqual(waiting["cycleSource"], "configured")

            for index, interval in enumerate((560, 580), start=1):
                for elapsed in range(60, interval, 60):
                    clock.return_value = observed + timedelta(seconds=elapsed)
                    status, _, _ = self.request(self.local, "/api/heartbeat", method="POST", headers=headers,
                                                payload={"deviceId": "begin17-floor7",
                                                         "observedAt": iso(clock.return_value)})
                    self.assertEqual(status, 200)
                observed += timedelta(seconds=interval)
                clock.return_value = observed
                event.update(eventId=f"shared-http-event-{index}", observedAt=iso(observed))
                status, _, body = self.request(self.local, "/api/observations", method="POST",
                                               payload=event, headers=headers)
                self.assertEqual(status, 200)
                self.assertTrue(json.loads(body)["accepted"])
                status, _, body = self.request(self.public, "/api/state")
                current = json.loads(body)
                self.assertEqual(current["lastDepartureAt"], iso(observed))
                self.assertEqual(current["cycleSeconds"], 570)
                self.assertEqual(current["cycleSource"], "configured")
                self.assertIsNone(current["latestCycleSeconds"])
            status, public_headers, body = self.request(self.public, "/api/state")
            self.assertEqual(status, 200)
            self.assertEqual(public_headers["Cache-Control"], "no-store")
            state = json.loads(body)
            self.assertEqual(state["lastDepartureAt"], iso(observed))
            self.assertIsNone(state["lastArrivalAt"])
            self.assertEqual(state["cycleSeconds"], 570)

            seen = observed + timedelta(seconds=15)
            clock.return_value = seen
            status, _, _ = self.request(self.local, "/api/heartbeat", method="POST", headers=headers,
                                        payload={"deviceId": "begin17-floor7", "observedAt": iso(seen)})
            self.assertEqual(status, 200)
            status, _, body = self.request(self.public, "/api/state")
            state = json.loads(body)
            self.assertEqual(status, 200)
            self.assertEqual(state["lastSeenAt"], iso(seen))
            self.assertEqual(state["lastDepartureAt"], iso(observed))
            self.assertTrue(state["sourceConnected"])

    def test_public_methods_cannot_write_even_with_valid_token(self):
        before = self.local.store.snapshot()
        event = {"deviceId": "begin17-floor7", "eventId": "must-not-be-accepted", "floor": 7,
                 "observedAt": iso(utc_now()), "cycleSeconds": 570}
        headers = {"Authorization": "Bearer " + self.token, "Content-Type": "application/json"}
        for method in ("POST", "PUT", "PATCH", "DELETE", "CONNECT", "TRACE"):
            for path in ("/api/observations", "/api/heartbeat", "/api/state", "/api/analytics"):
                with self.subTest(method=method, path=path):
                    status, response_headers, _ = self.request(self.public, path, method=method,
                                                               payload=event, headers=headers)
                    self.assertEqual(status, 405)
                    self.assertEqual(response_headers["Allow"], "GET, OPTIONS")
        after = self.local.store.snapshot()
        for field in ("lastArrivalAt", "lastSeenAt", "cycleSeconds"):
            self.assertEqual(after[field], before[field])

    def test_public_does_not_serve_files_or_other_api_routes(self):
        for path in ("/", "/index.html", "/config.json", "/app.js", "/.env", "/../.env",
                     "/api/observations", "/api/heartbeat", "/api/unknown",
                     "/data/diagnostics/logs/events.jsonl", "/data/diagnostics/recordings/1800000000000.wav"):
            with self.subTest(path=path):
                status, _, _ = self.request(self.public, path)
                self.assertEqual(status, 404)
                status, _, body = self.request(self.public, path, method="HEAD")
                self.assertEqual(status, 405)
                self.assertEqual(body, b"")
        status, _, body = self.request(self.public, "/api/state", method="HEAD")
        self.assertEqual(status, 405)
        self.assertEqual(body, b"")

    def test_public_cors_allows_only_configured_origin(self):
        for origin in (self.origin, "https://other.example", None):
            with self.subTest(origin=origin):
                headers = {"Origin": origin} if origin else {}
                status, response_headers, _ = self.request(self.public, "/api/state", headers=headers)
                self.assertEqual(status, 200)
                if origin == self.origin:
                    self.assertEqual(response_headers["Access-Control-Allow-Origin"], self.origin)
                    self.assertEqual(response_headers["Vary"], "Origin")
                else:
                    self.assertIsNone(response_headers["Access-Control-Allow-Origin"])

    def test_public_preflight_advertises_only_reading_on_allowed_paths(self):
        for path in ("/api/state", "/api/health", "/api/analytics"):
            with self.subTest(path=path):
                status, headers, body = self.request(self.public, path, method="OPTIONS",
                                                     headers={"Origin": self.origin,
                                                              "Access-Control-Request-Headers": "Authorization"})
                self.assertEqual(status, 204)
                self.assertEqual(headers["Access-Control-Allow-Methods"], "GET, OPTIONS")
                self.assertEqual(headers["Access-Control-Allow-Origin"], self.origin)
                expected = "Authorization" if path == "/api/analytics" else None
                self.assertEqual(headers["Access-Control-Allow-Headers"], expected)
                self.assertEqual(body, b"")
        for path in ("/config.json", "/api/observations", "/api/heartbeat"):
            with self.subTest(path=path):
                status, headers, _ = self.request(self.public, path, method="OPTIONS")
                self.assertEqual(status, 404)
                self.assertIsNone(headers["Access-Control-Allow-Methods"])

    def test_public_is_loopback_only_and_local_site_still_works(self):
        self.assertEqual(self.public.server_address[0], "127.0.0.1")
        self.assertIs(self.public.store, self.local.store)
        self.assertNotEqual(self.public.server_port, self.local.server_port)
        status, _, body = self.request(self.public, "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True, "sourceMode": "live"})
        status, _, body = self.request(self.local, "/config.json")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["sourceMode"], "live")


class ServerLifecycleTests(unittest.TestCase):
    def test_runtime_cycle_tolerance_controls_candidate_acceptance(self):
        for tolerance, accepted in ((None, True), (10, False)):
            with self.subTest(tolerance=tolerance):
                runtime = {"defaultCycleSeconds": 570}
                if tolerance is not None:
                    runtime["cycleTolerancePercent"] = tolerance
                server = create_server(port=0, runtime_config=runtime)
                try:
                    observed = utc_now()
                    event = {"deviceId": server.store.device_id, "eventId": "first", "floor": 7,
                             "eventKind": "departure", "observedAt": iso(observed)}
                    with patch.object(server.store, "clock", return_value=observed) as clock:
                        self.assertEqual(server.store.observe(event),
                                         {"accepted": False, "reason": "awaiting_cycle_match"})
                        for elapsed in range(50, 501, 50):
                            clock.return_value = observed + timedelta(seconds=elapsed)
                            server.store.heartbeat({"deviceId": server.store.device_id,
                                                    "observedAt": iso(clock.return_value)})
                        event.update(eventId="second", observedAt=iso(clock.return_value))
                        self.assertEqual(server.store.observe(event)["accepted"], accepted)
                        self.assertEqual(server.store.snapshot()["cycleSeconds"], 570)
                finally:
                    server.server_close()

    def test_live_diagnostics_start_automatically_and_close_on_shutdown(self):
        runtime = {"floor": 7, "defaultCycleSeconds": 560, "detector": {"frequencyHighHz": 3800}}
        for extra, recording in (([], True), (["--no-recording"], False)):
            with self.subTest(recording=recording):
                local = Mock()
                local.serve_forever.side_effect = KeyboardInterrupt
                args = ["run_metrics_server.py", "--live", "--detector-config", "dummy.json", *extra]
                with patch("sys.argv", args), patch("elevator.server.load_env"), \
                        patch("elevator.server.Path.read_text", return_value="{}"), \
                        patch("elevator.runtime_config.validate_runtime_config", return_value=runtime), \
                        patch("elevator.server.create_server", return_value=local), \
                        patch("elevator.diagnostics.Diagnostics") as storage, \
                        patch("elevator.detector_service.DetectorSupervisor") as detector, \
                        patch("builtins.print"):
                    main()
                self.assertEqual(storage.call_args.kwargs["max_recording_bytes"], 16_000_000_000)
                self.assertEqual(storage.call_args.kwargs["recording_enabled"], recording)
                self.assertIs(detector.call_args.kwargs["diagnostics"], storage.return_value)
                detector.return_value.start.assert_called_once()
                detector.return_value.stop.assert_called_once()
                storage.return_value.close.assert_called_once()
                local.server_close.assert_called_once()

    def test_same_public_and_local_port_is_rejected(self):
        local = create_server(port=0)
        self.addCleanup(local.server_close)
        args = ["run_metrics_server.py", "--public-port", str(local.server_port)]
        with patch("sys.argv", args), patch("elevator.server.load_env"), \
                patch("elevator.server.create_server", return_value=local):
            with self.assertRaisesRegex(ValueError, "different ports"):
                main()
        self.assertEqual(local.socket.fileno(), -1)

    def test_public_bind_failure_closes_local_listener(self):
        occupied = socket.socket()
        self.addCleanup(occupied.close)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            occupied.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        created = []

        def capture_server(*args, **kwargs):
            kwargs["state_path"] = None
            kwargs["analytics_path"] = None
            server = create_server(*args, **kwargs)
            created.append(server)
            return server

        args = ["run_metrics_server.py", "--port", "0", "--public-port", str(occupied.getsockname()[1])]
        with patch("sys.argv", args), patch("elevator.server.load_env"), \
                patch("elevator.server.create_server", side_effect=capture_server):
            with self.assertRaises(OSError):
                main()
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].socket.fileno(), -1)

    def test_interrupt_stops_public_thread_and_closes_both_listeners(self):
        local = create_server(port=0)
        public = create_server(port=0, store=local.store, public=True)
        self.addCleanup(local.server_close)
        self.addCleanup(public.server_close)
        threads = []

        def capture_thread(*args, **kwargs):
            thread = threading.Thread(*args, **kwargs)
            threads.append(thread)
            return thread

        with patch("sys.argv", ["run_metrics_server.py", "--public-port", "0"]), \
                patch("elevator.server.load_env"), patch("builtins.print"), \
                patch("elevator.server.create_server", side_effect=[local, public]), \
                patch("elevator.server.Thread", side_effect=capture_thread), \
                patch.object(local, "serve_forever", side_effect=KeyboardInterrupt):
            main()
        self.assertEqual(len(threads), 1)
        self.assertFalse(threads[0].is_alive())
        self.assertEqual(local.socket.fileno(), -1)
        self.assertEqual(public.socket.fileno(), -1)

    def test_public_thread_start_failure_closes_both_listeners(self):
        local = create_server(port=0)
        public = create_server(port=0, store=local.store, public=True)
        self.addCleanup(local.server_close)
        self.addCleanup(public.server_close)
        with patch("sys.argv", ["run_metrics_server.py", "--public-port", "0"]), \
                patch("elevator.server.load_env"), \
                patch("elevator.server.create_server", side_effect=[local, public]), \
                patch("elevator.server.Thread.start", side_effect=RuntimeError("Cannot start thread")):
            with self.assertRaisesRegex(RuntimeError, "Cannot start thread"):
                main()
        self.assertEqual(local.socket.fileno(), -1)
        self.assertEqual(public.socket.fileno(), -1)


class AnalyticsServerTests(unittest.TestCase):
    password = "test-only-stats-access"
    ingest_token = "test-only-device-access"

    def setUp(self):
        self.analytics = VisitorAnalytics()
        self.server = create_server(port=0, analytics=self.analytics,
                                    stats_password=self.password, token=self.ingest_token)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.analytics.close()

    def read_stats(self, query=""):
        return urlopen(Request(self.base + "/api/analytics" + query,
                               headers={"Authorization": "Bearer " + self.password}))

    def test_stats_password_is_separate_from_the_ingestion_token(self):
        for authorization in (None, "Bearer incorrect", "Bearer " + self.ingest_token):
            with self.subTest(authorization=authorization):
                headers = {"Authorization": authorization} if authorization else {}
                with self.assertRaises(HTTPError) as caught:
                    urlopen(Request(self.base + "/api/analytics?start=invalid", headers=headers))
                self.assertEqual(caught.exception.code, 401)
                self.assertIsNone(caught.exception.headers.get("X-Stats-Authenticated"))
                self.assertNotIn("hours", json.load(caught.exception))
        with urlopen(self.base + "/config.json") as response:
            body = response.read().decode()
            self.assertNotIn(self.password, body)
            self.assertNotIn(self.ingest_token, body)
        with self.assertRaises(HTTPError) as caught:
            urlopen(Request(self.base + "/api/heartbeat", data=b"{}",
                            headers={"Authorization": "Bearer " + self.password}))
        self.assertEqual(caught.exception.code, 401)

    def test_repeated_incorrect_passwords_throttle_only_analytics(self):
        for _ in range(5):
            with self.assertRaises(HTTPError) as caught:
                urlopen(Request(self.base + "/api/analytics", headers={"Authorization": "Bearer wrong"}))
            self.assertEqual(caught.exception.code, 401)
        with self.assertRaises(HTTPError) as caught:
            self.read_stats()
        self.assertEqual(caught.exception.code, 429)
        self.assertGreater(int(caught.exception.headers["Retry-After"]), 0)
        with urlopen(self.base + "/api/state") as response:
            self.assertEqual(response.status, 200)

    def test_unconfigured_stats_fail_closed_with_a_working_collector(self):
        server = create_server(port=0, analytics=self.analytics, stats_password="")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with self.assertRaises(HTTPError) as caught:
                urlopen(Request(f"http://127.0.0.1:{server.server_port}/api/analytics",
                                headers={"Authorization": "Bearer " + self.password}))
            self.assertEqual(caught.exception.code, 503)
            self.assertNotIn("hours", json.load(caught.exception))
            self.assertTrue(self.analytics.snapshot()["available"])
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_presence_is_optional_and_statistics_read_does_not_register_a_visit(self):
        with urlopen(self.base + "/api/state") as response:
            self.assertEqual(response.status, 200)
        with self.read_stats() as response:
            initial = json.load(response)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.headers["X-Stats-Authenticated"], "1")
        self.assertEqual(initial["activeNow"], 0)
        visitor = "a" * 32
        for query in (f"visitor={visitor}", f"visitor={visitor}", "visitor=bad",
                      f"visitor={'b' * 32}&visitor={'c' * 32}"):
            with urlopen(self.base + "/api/state?" + query) as response:
                self.assertEqual(response.status, 200)
        with self.read_stats() as response:
            result = json.load(response)
        self.assertEqual(result["activeNow"], 1)
        self.assertEqual(result["hours"][-1]["uniqueVisitors"], 1)

    def test_invalid_statistics_queries_return_400(self):
        for query in ("start=bad&end=bad", "start=2026-10-24", "unknown=1", "start=&end=",
                      "start=2026-10-24&start=2026-10-24", "a=1&b=2&c=3"):
            with self.subTest(query=query), self.assertRaises(HTTPError) as caught:
                self.read_stats("?" + query)
            self.assertEqual(caught.exception.code, 400)

    def test_floor_query_supports_basement_zero_and_clearing_but_rejects_invalid_values(self):
        visitor = "a" * 32
        for query, expected in (("floor=-1", -1), ("floor=0", 0), ("floor=12", 12), ("floor=none", None)):
            with self.subTest(query=query):
                with urlopen(self.base + f"/api/state?visitor={visitor}&{query}"):
                    pass
                usage = self.analytics.snapshot()["floorUsage"]
                self.assertEqual(next(row["activeNow"] for row in usage["floors"] if row["floor"] == expected), 1)
                self.assertEqual(usage["unreportedActiveNow"], 0)
        for query in ("", "floor=", "floor=13", "floor=-2", "floor=7&floor=8", "floor=7&floor=", "floor=07", "floor=7.0", "floor=null"):
            with self.subTest(query=query):
                with urlopen(self.base + f"/api/state?visitor={visitor}&{query}") as response:
                    self.assertEqual(response.status, 200)
                usage = self.analytics.snapshot()["floorUsage"]
                self.assertEqual(usage["unreportedActiveNow"], 1)
                self.assertEqual(sum(row["activeNow"] for row in usage["floors"]), 0)

    def test_analytics_failure_does_not_affect_elevator_state(self):
        with patch.object(self.analytics, "record", side_effect=OSError("broken disk")), \
                patch.object(self.analytics, "snapshot", side_effect=OSError("broken disk")):
            with urlopen(self.base + "/api/state?visitor=" + "a" * 32) as response:
                self.assertEqual(response.status, 200)
                self.assertIn("mode", json.load(response))
            with self.assertRaises(HTTPError) as caught:
                self.read_stats()
            self.assertEqual(caught.exception.code, 503)
            self.assertFalse(json.load(caught.exception)["available"])

    def test_backward_clock_suspension_returns_unavailable_and_state_still_works(self):
        before = self.analytics.clock()
        with patch.object(self.analytics, "clock", return_value=before - timedelta(minutes=1)):
            with urlopen(self.base + "/api/state?visitor=" + "a" * 32) as response:
                self.assertEqual(response.status, 200)
                self.assertIn("mode", json.load(response))
            with self.assertRaises(HTTPError) as caught:
                self.read_stats()
            self.assertEqual(caught.exception.code, 503)
            self.assertFalse(json.load(caught.exception)["available"])
        with self.read_stats() as response:
            self.assertTrue(json.load(response)["available"])

    def test_shared_public_stats_instance_and_local_read_only_preflight(self):
        with patch.dict(os.environ, {"STATS_PASSWORD": self.password, "ALLOWED_ORIGIN": PublicServerTests.origin}):
            public = create_server(port=0, public=True, store=self.server.store, analytics=self.analytics)
        thread = threading.Thread(target=public.serve_forever, daemon=True)
        thread.start()
        try:
            public_base = f"http://127.0.0.1:{public.server_port}"
            with urlopen(public_base + "/api/state?visitor=" + "a" * 32):
                pass
            with self.read_stats() as response:
                self.assertEqual(json.load(response)["activeNow"], 1)
            with self.assertRaises(HTTPError) as caught:
                urlopen(public_base + "/api/analytics")
            self.assertEqual(caught.exception.code, 401)
            headers = {"Origin": PublicServerTests.origin, "Authorization": "Bearer " + self.password}
            with urlopen(Request(public_base + "/api/analytics", headers=headers)) as response:
                self.assertEqual(response.headers["X-Stats-Authenticated"], "1")
                self.assertIn("X-Stats-Authenticated", response.headers["Access-Control-Expose-Headers"])
                self.assertEqual(response.headers["Access-Control-Allow-Origin"], PublicServerTests.origin)
                self.assertEqual(json.load(response)["activeNow"], 1)
            with urlopen(Request(self.base + "/api/analytics", method="OPTIONS")) as response:
                self.assertEqual(response.headers["Access-Control-Allow-Methods"], "GET, OPTIONS")
                self.assertEqual(response.headers["Access-Control-Allow-Headers"], "Authorization")
        finally:
            public.shutdown()
            thread.join()
            public.server_close()
        self.assertTrue(self.analytics.snapshot()["available"])

    def test_owned_analytics_worker_closes_with_server(self):
        with tempfile.TemporaryDirectory() as directory:
            server = create_server(port=0, analytics_path=Path(directory) / "analytics.sqlite3")
            worker = server.analytics._thread
            self.assertTrue(worker.is_alive())
            server.server_close()
            self.assertFalse(worker.is_alive())
            server.server_close()

    def test_storage_startup_failure_leaves_state_service_available(self):
        with patch("elevator.server.VisitorAnalytics", side_effect=OSError("disk unavailable")), \
                self.assertLogs("elevator.server", level="ERROR"):
            server = create_server(port=0, analytics_path="unused.sqlite3")
        try:
            self.assertIsNone(server.analytics)
            self.assertIn("mode", server.store.snapshot())
        finally:
            server.server_close()

if __name__ == "__main__":
    unittest.main()
