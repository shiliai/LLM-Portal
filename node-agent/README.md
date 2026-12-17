# Private node metrics agent

This bundle runs VictoriaMetrics `vmagent` beside the private LLM service. It
scrapes the service's Prometheus endpoint every 5 seconds, buffers samples on
disk while the VPS is unavailable, and sends Prometheus remote_write samples to
the Portal VictoriaMetrics instance.

Each private node runs one copy of this bundle. The current deployments:

| host | env file | `NODE_INSTANCE` | WireGuard IP | LLM `/metrics` |
|---|---|---|---|---|
| GB10 Head | deployments/gb10-head.env.example | gb10-head | 10.77.0.11 | :8891 (via [metrics-adapter](metrics-adapter/), engine :8890) |
| GB10 Worker | `deployments/gb10-worker.env.example` | `gb10-worker` | none (relayed by gb10-head; its `10.77.0.15` tunnel receives nothing) | none (worker overlay) |
| Fulander Head | `deployments/fulander-head.env.example` | `fulander-head` | `10.77.0.17` | `:8891` (via metrics-adapter, engine :8890) |
| Fulander Worker | `deployments/fulander-worker.env.example` | `fulander-worker` | none (relayed by fulander-head) | none (worker + no-dcgm overlays) |
| Dell Precision 7960 Tower | `deployments/dell-shili-7960.env.example` | `dell-shili-7960-llm` | `10.77.0.14` | `:8005` |
| M2S2VMUbuntuA6000 | `deployments/m2s2NasUbuntuVM-shili-dev.env.example` | `m2s2NasUbuntuVM-shili-dev-llm` | `10.77.0.13` | `:8006` |
| x570 workstation | `deployments/workstation.env.example` | `workstation-llm` | `10.78.0.14` | `:18001` |

The x570 workstation writes to the nasubuntu portal instance instead of the
Tokyo VPS: its `VM_REMOTE_WRITE_URL` points at `10.78.0.1:8428` (the
nasubuntu WireGuard gateway), and its `site` label matches the historical
`workstation` registration key. The portal displays that node as `x570`.

On each host, copy the matching env file to `.env` (and adjust the
remote-write URL if the site uses a different WireGuard address), then run
`docker compose up -d`. The model server must expose `/metrics` on localhost.
A TensorFold worker (rank 1) serves no HTTP, so it runs with
`docker compose -f docker-compose.yml -f docker-compose.worker.yml up -d`,
which scrapes only DCGM and node-exporter (`prometheus-worker.yml`).
The two GB10 agents share the `site=gb10` label while `instance` keeps their
telemetry separate in VictoriaMetrics; the Dell and M2S2 nodes use
`<site>-llm` for both `site` and `instance`.

The compose stack also runs NVIDIA DCGM exporter on port `9400`. vmagent
scrapes both the LLM endpoint and DCGM metrics, including GPU temperature,
power usage, and utilization, and forwards them with the node's external
`site` and `instance` labels. GPU access is requested through a Compose device
reservation instead of `runtime: nvidia`, so hosts whose
nvidia-container-toolkit runs in CDI mode (no `nvidia` runtime registered in
Docker) work unchanged.

It also runs Prometheus node-exporter on `127.0.0.1:9100` with only the
`meminfo`, `pressure`, `loadavg` and `filesystem` (root mount only) collectors,
for `node_memory_MemAvailable_bytes`, PSI memory pressure and root-disk usage.
A GB10 serves a few GiB above its memguard floor, so MemAvailable is the series
that warns before a kill. `DCGM_GOMEMLIMIT` (default `128MiB`) caps the DCGM
exporter's Go heap for the same reason.

**Relay for a worker without a working tunnel.** Neither GB10 worker sends to
VictoriaMetrics directly: fulander-worker has no WireGuard tunnel, and
gb10-worker's receives nothing. Each worker's vmagent remote-writes to its
head's vmagent over the point-to-point CX7 link
(`VM_REMOTE_WRITE_URL=http://<head fabric address>:8429/api/v1/write`; gb10-head
is `192.168.192.181`, fulander-head `192.168.192.200`), and the head also listens
there (`VMAGENT_LISTEN_ADDR=127.0.0.1:8429,<head fabric address>:8429`) and
forwards to every remote-write URL it has. Pushed samples keep the worker's
`site`/`instance` labels, because vmagent adds `external_labels` only to what it
scrapes itself. The head's buffer (`-remoteWrite.maxDiskUsagePerURL`) covers the
relayed samples during a VPS outage; the worker buffers its own while the head
is down. Only add the fabric address on a link that reaches nothing but the pair.

Overlays (pass with extra `-f` after `docker-compose.yml`):

| overlay | used on | effect |
|---|---|---|
| `docker-compose.worker.yml` | both GB10 workers | scrape `prometheus-worker.yml` (DCGM + node, no `llm` job) |
| `docker-compose.portal-dualwrite.yml` | gb10-head | also write to `PORTAL_REMOTE_WRITE_URL` (nasubuntu Portal VM); a relaying head forwards its worker there too, so the worker does not use it |
| `docker-compose.no-dcgm.yml` | fulander-worker | no DCGM exporter (~0.4 GiB RSS that `GOMEMLIMIT` does not bound); scrape `prometheus-node-only.yml` |

Keep labels low cardinality (`site`, `instance`, and exporter labels). Never
add request IDs, API keys, or user identifiers to metric labels.

## Metrics adapter (engine swap isolation)

 freezes the dashboard contract ( series) behind a
small translator so serving engines can be swapped without touching dashboards,
alerts or scrape configs. vmagent scrapes the adapter port, not the engine.
See [metrics-adapter/README.md](metrics-adapter/README.md) for the contract and
the engine-swap checklist.
