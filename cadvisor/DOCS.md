# Container Metrics Exporter

Exports CPU, memory, network and disk metrics for every container on a Home Assistant host, for
Prometheus to scrape at `http://<home-assistant>:8080/metrics`.

The metrics have the same names and labels as cAdvisor's, so cAdvisor dashboards work with them.
Up to v0.1.3 this app ran cAdvisor itself. That can't work here: cAdvisor reads the host's cgroup
files, which Home Assistant doesn't let an app see. This version asks the Docker API instead.

## Setup

1. Turn off **Protection mode** for the app. Without that it can't reach Docker.
2. Start it and open `/metrics`.

Anything that can use the Docker socket can control Docker, even when the socket is mounted read-only.
This app only sends GET requests. Port 8080 has no login, so anyone on your network can read the metrics,
including container names, images and labels.

## Differences from cAdvisor

- Containers on the host's network have no network metrics.
- There is no series for the whole machine (`id="/"`). Use node_exporter for that.
- Per-container filesystem usage, disk operation counts, swap, pressure and CPU throttling aren't exported.
- `container_scrape_error` is 1 when Docker failed to answer for at least one container. The log says which.
