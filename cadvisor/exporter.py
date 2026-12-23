#!/usr/bin/env python3
"""Export per-container metrics from the Docker API, named and labelled like cAdvisor's.

cAdvisor reads the host's cgroup files, which a Home Assistant app can't see. The Docker
API serves the main numbers over its socket. This only ever sends GET requests.
"""
import http.client
import json
import os
import re
import signal
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SOCKET = os.environ.get("DOCKER_SOCKET", "/run/docker.sock")
PORT = int(os.environ.get("PORT", "8080"))
TIMEOUT = 5  # seconds per Docker request; Prometheus gives up on a scrape after 10

NETWORK = {
    "container_network_receive_bytes_total": "rx_bytes",
    "container_network_receive_packets_total": "rx_packets",
    "container_network_receive_errors_total": "rx_errors",
    "container_network_receive_packets_dropped_total": "rx_dropped",
    "container_network_transmit_bytes_total": "tx_bytes",
    "container_network_transmit_packets_total": "tx_packets",
    "container_network_transmit_errors_total": "tx_errors",
    "container_network_transmit_packets_dropped_total": "tx_dropped",
}
# metric: (cgroup v2 key, cgroup v1 key) in memory_stats.stats
MEMORY = {
    "container_memory_cache": ("file", "total_cache"),
    "container_memory_rss": ("anon", "total_rss"),
    "container_memory_mapped_file": ("file_mapped", "total_mapped_file"),
    "container_memory_total_active_file_bytes": ("active_file", "total_active_file"),
    "container_memory_total_inactive_file_bytes": ("inactive_file", "total_inactive_file"),
}


class DockerError(Exception):
    def __init__(self, status, path):
        super().__init__(f"Docker API returned {status} for {path}")
        self.status = status


class DockerConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(SOCKET)


def docker(path):
    conn = DockerConnection("docker", timeout=TIMEOUT)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read()
        if resp.status != 200:
            raise DockerError(resp.status, path)
        return json.loads(body)
    finally:
        conn.close()


def device_name(major, minor):
    """/dev name of a block device. Every container can read this part of /sys."""
    try:
        with open(f"/sys/dev/block/{major}:{minor}/uevent") as f:
            for line in f:
                if line.startswith("DEVNAME="):
                    return "/dev/" + line.strip().split("=", 1)[1]
    except OSError:
        pass
    return ""


def container_labels(info, driver):
    cid = info["Id"]
    labels = {
        "id": f"/system.slice/docker-{cid}.scope" if driver == "systemd" else f"/docker/{cid}",
        "image": info["Config"]["Image"],
        "name": info["Name"].lstrip("/"),
    }
    for key, value in (info["Config"].get("Labels") or {}).items():
        labels["container_label_" + re.sub(r"[^a-zA-Z0-9_]", "_", key)] = value
    return labels


def container_samples(info, stats, labels):
    """Yield (metric, labels, value) for one container. Skips what Docker doesn't report."""

    def sample(name, value, **extra):
        if value is not None:
            yield name, {**labels, **extra}, value

    yield from sample("container_last_seen", int(time.time()))
    # cAdvisor reports when the container was created here, not when it last started.
    yield from sample("container_start_time_seconds", int(datetime.fromisoformat(info["Created"]).timestamp()))

    cpu = (stats.get("cpu_stats") or {}).get("cpu_usage") or {}
    for name, key, extra in (
        ("container_cpu_usage_seconds_total", "total_usage", {"cpu": "total"}),
        ("container_cpu_user_seconds_total", "usage_in_usermode", {}),
        ("container_cpu_system_seconds_total", "usage_in_kernelmode", {}),
    ):
        if key in cpu:
            yield from sample(name, cpu[key] / 1e9, **extra)

    memory = stats.get("memory_stats") or {}
    if "usage" in memory:
        detail = memory.get("stats") or {}
        inactive = detail.get("inactive_file", 0) if "file" in detail else detail.get("total_inactive_file", 0)
        yield from sample("container_memory_usage_bytes", memory["usage"])
        yield from sample("container_memory_working_set_bytes", max(0, memory["usage"] - inactive))
        for name, (v2, v1) in MEMORY.items():
            yield from sample(name, detail.get(v2 if "file" in detail else v1))
    yield from sample("container_spec_memory_limit_bytes", info["HostConfig"].get("Memory"))

    # Absent for containers on the host's network.
    for interface, counters in (stats.get("networks") or {}).items():
        for name, key in NETWORK.items():
            yield from sample(name, counters.get(key), interface=interface)

    for entry in (stats.get("blkio_stats") or {}).get("io_service_bytes_recursive") or []:
        operation = entry["op"].lower()
        major, minor = entry["major"], entry["minor"]
        device = device_name(major, minor)
        if operation in ("read", "write"):
            yield from sample(f"container_fs_{operation}s_bytes_total", entry["value"], device=device)
            yield from sample(
                "container_blkio_device_usage_total", entry["value"],
                device=device, major=major, minor=minor, operation=operation.capitalize(),
            )


def scrape_container(cid, driver):
    info = docker(f"/containers/{cid}/json")
    stats = docker(f"/containers/{cid}/stats?stream=false&one-shot=true")
    return list(container_samples(info, stats, container_labels(info, driver)))


def collect():
    """All samples. Raises if Docker can't be reached; one failing container is only counted."""
    host = docker("/info")
    containers = docker("/containers/json")
    samples = [("machine_cpu_cores", {}, host["NCPU"]), ("machine_memory_bytes", {}, host["MemTotal"])]
    errors = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs = [(c["Id"], pool.submit(scrape_container, c["Id"], host.get("CgroupDriver"))) for c in containers]
        for cid, job in jobs:
            try:
                samples += job.result()
            except DockerError as e:
                if e.status not in (404, 409):  # stopped since it was listed
                    errors += 1
                    log(e)
            except Exception as e:
                errors += 1
                log(f"container {cid[:12]}: {type(e).__name__}: {e}")
    samples.append(("container_scrape_error", {}, int(errors > 0)))
    return samples


def render(samples):
    """Prometheus text format, which wants each metric's samples together."""
    metrics = {}
    for name, labels, value in samples:
        metrics.setdefault(name, []).append((labels, value))
    lines = []
    for name, rows in metrics.items():
        lines.append(f"# TYPE {name} {'counter' if name.endswith('_total') else 'gauge'}")
        for labels, value in rows:
            text = ",".join(f'{k}="{escape(v)}"' for k, v in labels.items())
            lines.append(f"{name}{{{text}}} {value}" if text else f"{name} {value}")
    return "\n".join(lines) + "\n"


def escape(value):
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def log(message):
    print(message, file=sys.stderr, flush=True)


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        try:
            if path == "/metrics":
                self.reply(200, render(collect()), "text/plain; version=0.0.4; charset=utf-8")
            elif path == "/healthz":
                docker("/version")
                self.reply(200, "ok\n")
            elif path == "/":
                self.reply(200, '<a href="/metrics">Metrics</a>\n', "text/html; charset=utf-8")
            else:
                self.reply(404, "not found\n")
        except (OSError, http.client.HTTPException, DockerError, ValueError) as e:
            log(f"{path}: {type(e).__name__}: {e}")
            self.reply(503, "Docker API unavailable, see the log\n")

    def reply(self, status, text, content_type="text/plain; charset=utf-8"):
        body = text.encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass  # the client hung up

    def log_message(self, *args):
        pass  # don't log every scrape


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    log(f"Listening on port {PORT}, reading {SOCKET}")
    ThreadingHTTPServer(("", PORT), Handler).serve_forever()
