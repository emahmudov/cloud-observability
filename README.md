# Unikraft Cloud observability

A local observability stack for a Unikraft Cloud account, built on the Grafana stack: Alloy collects, Mimir stores the metrics and evaluates the rules, Loki keeps the logs and Grafana shows both. It scrapes the platform metrics of all five metros, probes three scale-to-zero endpoints from outside, ships the unikernel console logs, and defines a service level objective (SLO) for wakeup latency with multi-window burn-rate alerts and a runbook for every alert.

Everything runs in Docker on one machine and listens on 127.0.0.1 only. The workloads are three nginx instances on Unikraft Cloud with scale-to-zero turned on. There is no Tempo, because the platform exposes metrics and logs but no traces.

## What it found

Measured on 5 December 2026 between 22:13 and 22:35 UTC, about 85 wakeups per instance. Every number below comes from the queries and dashboards in this repository.

| Instance | Metro | Scale-to-zero | Wakeup latency | Cold request from Baku, average |
|---|---|---|---|---|
| demo-nginx-stateful | fra | stateful | every wakeup 8–16 ms | 0.43 s |
| demo-nginx | fra | stateless | every wakeup 16–32 ms | 0.38 s |
| demo-nginx-was | was | stateless | nearly every wakeup 32–64 ms | 0.74 s |

1. **Wakeup latency depends on the metro and on the mode.** The stateful instance resumed in 8–16 ms, the stateless one in fra in 16–32 ms, and the same image in was took 32–64 ms. The histogram has power-of-two buckets, so these are bucket ranges rather than averages.
2. **One objective for all metros was wrong.** The first version of the SLO asked for 99 % of wakeups within 32 ms everywhere, and it paged for was within the first hour although nothing was broken there. The objectives are now data, one line per metro, and a metro without an objective raises an alert that asks for one. The reasoning is in [Wakeup SLO](#wakeup-slo).
3. **For a distant client the network dominates, not the wakeup.** A cold request from Baku took 0.38–0.74 s on average, and the wakeup was 8–64 ms of it. The TCP connect, the TLS handshake and the wait for the first byte took 0.10–0.20 s each on fra and 0.18–0.34 s each on was. An earlier spot check with curl found warm requests no faster than cold ones from the same place.
4. **`instance_start_count` grows by two for every wakeup**, on the stateful and the stateless instances alike: 80 starts for 40 wakeups in ten minutes, on each of the three. The metrics reference defines it as the number of times the instance has started, so starts and wakeups should not be compared one to one.
5. **Every start logs three console lines at level ERR.** A stateless boot logs three virtio lines (`libvirtio_bus`, `libvirtio_mmio`) and a stateful resume logs three `libukp` "startdata" lines. All probes succeeded, so three per start is the baseline, and the SLO dashboard tracks ERR lines per start to make any change visible.
6. **The two metrics documents disagree about instance names.** The metrics reference lists an `instance` label with the instance name, while the Prometheus guide says the exposition carries no name. The live endpoint matches the guide: series carry only `instance_uuid`, although all three instances have names. The bridge in this repository exports the inventory as `ukc_instance_info`, so the dashboards and alerts show names anyway.
7. **API tokens are not read-only**, as the Prometheus guide points out. The token a scraper holds can also create, stop and delete instances, so a read-only scope for metrics would make it safer to run a collector like this one outside a workstation.

## Architecture

```mermaid
flowchart LR
  subgraph UKC["Unikraft Cloud: dal, fra, sfo, sin, was"]
    MAPI["metrics API<br>/v1/instances/metrics"]
    IAPI["instances API<br>/v1/instances, /log"]
    EP["3 nginx instances<br>scale-to-zero"]
  end
  subgraph LOCAL["Docker on this machine, ports on 127.0.0.1"]
    ALLOY["Grafana Alloy<br>scrape, blackbox, log pipeline"]
    BRIDGE["ukc-bridge<br>inventory, console logs, webhook sink"]
    MIMIR["Grafana Mimir<br>metrics, ruler, Alertmanager"]
    LOKI["Grafana Loki<br>logs"]
    GRAFANA["Grafana<br>dashboards as code"]
  end
  MAPI -- "Prometheus text, every 15 s" --> ALLOY
  ALLOY -- "HTTPS probes, every 15 s" --> EP
  IAPI -- "polled every 15 s" --> BRIDGE
  BRIDGE -- "ukc_instance_info" --> ALLOY
  BRIDGE -- "console lines and alert notifications" --> ALLOY
  ALLOY -- "remote_write" --> MIMIR
  ALLOY -- "push" --> LOKI
  MIMIR -- "webhooks: page, ticket" --> BRIDGE
  MIMIR --> GRAFANA
  LOKI --> GRAFANA
```

| Service | Image | Role |
|---|---|---|
| alloy | `grafana/alloy:v1.22.0` | Scrapes the metrics API of the five metros and the three blackbox probes every 15 s, scrapes the stack itself every 30 s and writes everything to Mimir. Receives log pushes from the bridge and parses console lines before they reach Loki. |
| mimir | `grafana/mimir:3.2.7` | Monolithic mode on local storage: the metrics, the ruler with the recording and alerting rules, and the built-in Alertmanager. |
| loki | `grafana/loki:3.7.11` | Single binary on local storage. |
| grafana | `grafana/grafana:13.3.2` | Data sources and dashboards provisioned read-only. |
| bridge | `python:3.12-alpine` | `bridge/ukc_bridge.py`, standard library only: exports the instance inventory as metrics, tails console logs with saved read positions, and receives Alertmanager webhooks. |

### Labels and joins

Platform series carry only `instance_uuid`. Alloy adds `metro` to each target, and Prometheus-style scraping adds `instance`, which holds the API host and is the same for every series of a metro. The bridge exports `ukc_instance_info{metro, instance_uuid, instance_name, image, s2z_policy, s2z_stateful, memory_mb}`, and queries attach names with `* on (instance_uuid) group_left (instance_name) ukc_instance_info`. The scrape job keeps the name `instances`, because the official Unikraft Grafana dashboard filters on `job="instances"`.

Console lines arrive in Loki as `{source="unikraft-console", metro, instance_name, level}`. The instance UUID and the logging component go into structured metadata, so they do not create streams. Alert notifications arrive as `{source="alertmanager", route, status}`, which puts every page and ticket on a dashboard.

## Wakeup SLO

**SLI.** The share of scale-to-zero wakeups that finish within the objective of the instance's metro, taken from the platform histogram `instance_wakeup_latency_seconds`. Its buckets are powers of two from 1 ms to 4.096 s, and every objective sits on a bucket edge, so good events are counted exactly from the bucket at the objective instead of being interpolated.

**Objective.** 99 % over 30 days, so the error budget is 1 %.

| Metro | Objective | Baseline it rests on |
|---|---|---|
| fra | 32 ms | every wakeup of both instances finished within 32 ms |
| was | 64 ms | nearly every wakeup took between 32 and 64 ms |

The objectives live in one recording rule, `metro:instance_wakeup_slo_objective:seconds`, with one line per metro. The SLI rules join each instance's histogram to the bucket of its metro's objective:

```promql
sum by (metro, instance_uuid) (
  rate(instance_wakeup_latency_seconds_bucket{job="instances"}[1h])
  and on (metro, le) metro:instance_wakeup_slo_objective:seconds
)
/
sum by (metro, instance_uuid) (rate(instance_wakeup_latency_seconds_count{job="instances"}[1h]))
```

Alerts and dashboards therefore stay generic, and changing an objective is a one-line change. A metro that has wakeups but no objective gets no SLI, and `UnikraftWakeupObjectiveMissing` asks for a baseline instead of measuring the metro against a guess.

**Why per metro.** The first version used 32 ms for every metro and paged for was within the first hour. Nothing was wrong there, because the same image simply wakes up more slowly in was. An alert that fires on a healthy system teaches people to ignore it, so each objective follows its metro's measured baseline, and a regression against that baseline still spends budget. The baselines come from the first hours of data and should be reviewed once a few weeks have accumulated.

**Burn-rate alerts** follow the multi-window, multi-burn-rate method of the Google SRE workbook:

| Alert | Fires when the error rate is above | Severity |
|---|---|---|
| UnikraftWakeupSLOFastBurn | 14.4 × the budget over both 1 h and 5 m, for 2 minutes | page |
| UnikraftWakeupSLOSlowBurn | 6 × the budget over both 6 h and 30 m, for 15 minutes | ticket |

A burn rate of 14.4 spends 2 % of a 30-day budget in an hour, and a burn rate of 6 spends 5 % in six hours. The path was tested end to end: when the objectives changed at 22:32 UTC, the fast-burn page for was resolved, and the resolved notification reached Loki through the Alertmanager webhook.

## Alerts

| Alert | Severity | Meaning |
|---|---|---|
| UnikraftMetricsScrapeFailing | critical | The metrics API of a metro has failed to scrape for 5 minutes. |
| UnikraftWakeupSLOFastBurn | critical | The wakeup error budget burns at 14.4 × over 1 h and 5 m. |
| UnikraftWakeupSLOSlowBurn | warning | The wakeup error budget burns at 6 × over 6 h and 30 m. |
| UnikraftWakeupObjectiveMissing | warning | A metro has had wakeups for 30 minutes without an objective. |
| UnikraftEndpointProbeFailing | critical | Under 80 % of the probes to an endpoint succeeded over 5 minutes. |
| UnikraftEndpointSlow | warning | Probes to an endpoint averaged more than 1.5 s over 10 minutes. |
| UnikraftRequestsQueued | warning | More than 5 requests waited in the platform queue for 10 minutes. |
| UnikraftInstanceCrashRestart | warning | The platform restarted an instance in the last 30 minutes. |
| UkcBridgeStale | warning | The bridge has not finished an inventory poll for 2 minutes. |
| AlloyRemoteWriteFailing | warning | Samples fail to reach Mimir. |
| Watchdog | none | Always fires, to prove that rule evaluation and notifications work. |

Critical alerts go to the `page` receiver, warnings to `ticket` and the Watchdog to a heartbeat route (`mimir/alertmanager/anonymous.yaml`). All receivers are webhooks on the bridge, which prints one logfmt line per notification and ships it to Loki. While a metro cannot be scraped, its burn-rate alerts are inhibited, because they carry no information. Every alert links to its section in [docs/runbooks.md](docs/runbooks.md).

## Dashboards

The dashboards are code: `dashboards/build_dashboards.py` writes `grafana/dashboards/*.json`, and Grafana provisions them read-only into the folder "Unikraft Cloud". Run `make dashboards` after a change.

- **Unikraft Cloud · Wakeup SLO** (home dashboard): the SLI, the burn rate, the objective of each metro, wakeups per minute and probe success at the top; latency quantiles with the objectives drawn as reference lines, the latency heatmap, burn rate by window and ERR lines per start below; then probe duration with its phases, the inventory and the console log.
- **Unikraft Cloud · Fleet**: instances by state and a state timeline, memory, CPU and network, connections and requests, boot and network setup time, starts per hour, and memory-time per hour as a cost proxy.
- **Observability stack · Health**: scrape targets, ingestion into Mimir and Loki, Alloy remote write, the bridge's API calls and shipped lines, the age of the last inventory poll, firing alerts and the notifications the bridge received.

## Quick start

You need Docker with Compose v2, Python 3 to regenerate the dashboards, and a Unikraft Cloud account.

1. Create an API token in the console (Settings → API Keys) and save it outside the repository, for example with `pbpaste` on macOS:

   ```bash
   mkdir -p ~/.config/unikraft && chmod 700 ~/.config/unikraft
   pbpaste > ~/.config/unikraft/token && chmod 600 ~/.config/unikraft/token
   ```

2. Create `.env` from the example and set `UKC_TOKEN_FILE` to the absolute path of the token file and `GF_ADMIN_PASSWORD` to a generated password:

   ```bash
   cp .env.example .env && chmod 600 .env
   ```

3. Deploy the demo instances (optional, see below), point the three probe targets in `alloy/config.alloy` at their URLs, and start the stack:

   ```bash
   make up
   make check
   ```

4. Open http://localhost:3000 and sign in as `admin` with the password from `.env`.

### Demo instances

The payloads in `demo/instances/` create the three nginx instances with scale-to-zero and a 1 s cooldown, so every probe meets a cold instance. The header file keeps the token out of the process list:

```bash
printf 'Authorization: Bearer %s\n' "$(cat ~/.config/unikraft/token)" > ~/.config/unikraft/auth.header
chmod 600 ~/.config/unikraft/auth.header
curl -sS -X POST -H @"$HOME/.config/unikraft/auth.header" -H 'Content-Type: application/json' \
  --data @demo/instances/demo-nginx.json https://api.fra.unikraft.cloud/v1/instances
```

Use `api.was.unikraft.cloud` for `demo-nginx-was.json`. The response holds the instance UUID and its public FQDN.

## Security

- The token reaches the containers only as the Docker secret `ukc_token` at `/run/secrets/ukc_token`. It is not in the environment, in a config file or in the repository. The bridge reads it for every request and logs only the endpoint and the HTTP status of a failed call.
- Every published port binds to 127.0.0.1.
- The bridge runs with a read-only root filesystem, every Linux capability dropped and `no-new-privileges`.
- Grafana allows no sign-up and no anonymous access. Usage reporting, update checks, the news feed, Gravatar and external snapshots are turned off.
- Because a token has full rights (finding 7), the stack is meant for a workstation. On shared infrastructure it should get a token of its own that is rotated regularly.

## Repository layout

```
alloy/config.alloy                   collection pipeline
bridge/ukc_bridge.py                 inventory, console logs, webhook sink (stdlib only)
dashboards/build_dashboards.py       dashboards as code, writes grafana/dashboards/*.json
demo/instances/                      payloads for the three demo instances
docs/runbooks.md                     one section per alert
grafana/provisioning/                data sources and the dashboard provider
loki/loki.yaml
mimir/mimir.yaml
mimir/rules/anonymous/unikraft.yaml  recording and alerting rules
mimir/alertmanager/anonymous.yaml    routes, receivers and inhibition
scripts/check.sh                     readiness and data checks (make check)
```

## Clean up

```bash
make down                  # stop the stack and keep the data
docker compose down -v     # stop the stack and delete all stored data
curl -sS -X DELETE -H @"$HOME/.config/unikraft/auth.header" \
  https://api.fra.unikraft.cloud/v1/instances/<uuid>
```
