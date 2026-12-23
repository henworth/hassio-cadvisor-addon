"""Run with: python3 -m unittest discover tests"""
import json
import os
import socketserver
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "cadvisor"))
import exporter  # noqa: E402

INFO = {"NCPU": 4, "MemTotal": 1000, "CgroupDriver": "systemd"}


def inspect(cid):
    return {
        "Id": cid, "Name": f"/{cid}", "Created": "2026-01-01T00:00:00.123456789Z",
        "Config": {"Image": "img", "Labels": None}, "HostConfig": {"Memory": 0},
    }


STATS = {
    "cpu_stats": {"cpu_usage": {"total_usage": 2_500_000_000}},
    "memory_stats": {"usage": 100, "stats": {"file": 40, "anon": 50, "inactive_file": 30}},
    "blkio_stats": {"io_service_bytes_recursive": None},
}


class FakeDocker(BaseHTTPRequestHandler):
    replies = {}

    def do_GET(self):
        status, body = self.replies.get(self.path.split("?")[0], (404, {}))
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def address_string(self):
        return "unix"

    def log_message(self, *args):
        pass


class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class ExporterTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        exporter.SOCKET = os.path.join(tmp.name, "docker.sock")
        exporter.log = lambda message: None
        docker = UnixServer(exporter.SOCKET, FakeDocker)
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), exporter.Handler)
        for server in (docker, self.http):
            threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        FakeDocker.replies = {"/info": (200, INFO), "/version": (200, {}), "/containers/json": (200, [])}

    def add(self, cid, stats=(200, STATS)):
        FakeDocker.replies["/containers/json"][1].append({"Id": cid})
        FakeDocker.replies[f"/containers/{cid}/json"] = (200, inspect(cid))
        FakeDocker.replies[f"/containers/{cid}/stats"] = stats

    def get(self, path):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.http.server_port}{path}") as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read().decode()

    def test_values(self):
        self.add("a")
        status, text = self.get("/metrics")
        self.assertEqual(status, 200)
        labels = 'id="/system.slice/docker-a.scope",image="img",name="a"'
        self.assertIn(f'container_cpu_usage_seconds_total{{{labels},cpu="total"}} 2.5\n', text)
        self.assertIn(f"container_memory_working_set_bytes{{{labels}}} 70\n", text)
        self.assertIn(f"container_start_time_seconds{{{labels}}} 1767225600\n", text)
        self.assertIn("container_scrape_error 0\n", text)

    def test_container_stopped_since_listed_is_not_an_error(self):
        self.add("a")
        self.add("gone", stats=(404, {}))
        text = self.get("/metrics")[1]
        self.assertIn('name="a"', text)
        self.assertNotIn('name="gone"', text)
        self.assertIn("container_scrape_error 0\n", text)

    def test_one_failing_container_keeps_the_others(self):
        self.add("a")
        self.add("bad", stats=(500, {}))
        status, text = self.get("/metrics")
        self.assertEqual(status, 200)
        self.assertIn('name="a"', text)
        self.assertIn("container_scrape_error 1\n", text)

    def test_stats_without_data(self):
        self.add("a", stats=(200, {"cpu_stats": {}, "memory_stats": {}, "blkio_stats": None}))
        status, text = self.get("/metrics")
        self.assertEqual(status, 200)
        self.assertNotIn("container_memory_usage_bytes", text)
        self.assertIn("container_scrape_error 0\n", text)

    def test_docker_unavailable(self):
        exporter.SOCKET = "/nonexistent.sock"
        self.assertEqual(self.get("/metrics")[0], 503)
        self.assertEqual(self.get("/healthz")[0], 503)

    def test_docker_error(self):
        FakeDocker.replies["/info"] = (500, {})
        self.assertEqual(self.get("/metrics")[0], 503)

    def test_label_escaping(self):
        self.assertEqual(exporter.escape('a"b\\c\nd'), 'a\\"b\\\\c\\nd')


if __name__ == "__main__":
    unittest.main()
