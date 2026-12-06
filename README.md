# Unikraft Cloud observability

A local observability stack for a Unikraft Cloud account, built on the Grafana stack: Alloy collects, Mimir stores the metrics and evaluates the rules, Loki keeps the logs and Grafana shows both. It scrapes the platform metrics of all five metros, probes three scale-to-zero endpoints from outside, ships the unikernel console logs, and defines a service level objective (SLO) for wakeup latency with multi-window burn-rate alerts and a runbook for every alert.

Everything runs in Docker on one machine and listens on 127.0.0.1 only. The workloads are three nginx instances on Unikraft Cloud with scale-to-zero turned on. There is no Tempo, because the platform exposes metrics and logs but no traces. A frozen, read-only copy of the measured night runs on Unikraft Cloud itself and can be opened in a browser; see [Live copy on Unikraft Cloud](#live-copy-on-unikraft-cloud).

## What it found

Measured from 22:13 UTC on 5 December to 13:00 UTC on 6 December 2026, almost 15 hours. A probe reached each instance every 15 seconds and the cooldown is 1 second, so nearly every probe met a cold instance: about 3,540 wakeups per instance. Every number below comes from the queries and dashboards in this repository.

| Instance | Metro | Scale-to-zero | Wakeups | Wakeup latency | Average wakeup | Cold request from Baku, median / p95 |
|---|---|---|---|---|---|---|
| demo-nginx-stateful | fra | stateful | 3,542 | 99.66% in 8–16 ms | 10.0 ms | 0.32 s / 0.43 s |
| demo-nginx | fra | stateless | 3,542 | 99.44% in 16–32 ms, the rest in 32–64 ms | 20.6 ms | 0.33 s / 0.39 s |
| demo-nginx-was | was | stateless | 3,543 | 91.81% in 32–64 ms, 8.10% in 16–32 ms | 34.7 ms | 0.56 s / 0.66 s |

1. **Wakeup latency depends on the metro and on the mode.** The stateful instance resumed in 8–16 ms, the stateless one in fra in 16–32 ms, and the same image in the `was` metro mostly took 32–64 ms. The histogram has power-of-two buckets, so the ranges are bucket ranges; the averages come from the histogram's sum and count.
2. **One objective for all metros was wrong.** The first version of the SLO asked for 99% of wakeups within 32 ms everywhere, and it paged for the `was` metro within the first hour although nothing was broken there. The objectives are now data, one line per metro, and a metro without an objective raises an alert that asks for one. The rule changed at about 22:31 UTC, the page resolved at 22:32 and a slow-burn ticket raised at 22:30 resolved at 22:35. No page or ticket fired for the rest of the night. The reasoning is in [Wakeup SLO](#wakeup-slo).
3. **The fra objective is tight for a stateless instance.** 99.44% of its wakeups finished within 32 ms, against an objective of 99%. The 20 slower wakeups were spread over the night, one at a time, so no burn-rate alert fired, but at this rate the instance would spend more than half of a 30-day error budget. The stateful instance met the same objective with 99.94%, and the `was` instance met its 64 ms objective with 99.92%.
4. **For a distant client the network dominates, not the wakeup.** A cold request from Baku took a median of 0.32–0.33 s to fra and 0.56 s to was, while the wakeup was 10–35 ms of it on average. The TCP connect, the TLS handshake and the wait for the first byte took 0.10–0.12 s each on fra and 0.18–0.20 s each on was. An earlier spot check with curl found warm requests no faster than cold ones from the same place.
5. **`instance_start_count` grows by two for every wakeup**, on the stateful and the stateless instances alike: 7,084 starts for 3,542 wakeups on demo-nginx, and the same ratio on the other two. The metrics reference defines it as the number of times the instance has started, so starts and wakeups should not be compared one to one.
6. **Every start logs three console lines at level ERR.** A stateless boot logs three virtio lines (`libvirtio_bus`, `libvirtio_mmio`) and a stateful resume logs three `libukp` "startdata" lines. Over the night that was 21,273–21,309 ERR lines for 7,084–7,086 starts per instance, so three per start is the baseline, and the SLO dashboard tracks ERR lines per start to make any change visible.
7. **One outage was local, and the data shows it.** At 11:45 UTC the scrapes of all five metros and the probes of all three endpoints failed together for about a minute. Every target failing at once points to this machine's network, as the runbooks say, and no alert fired, because each one needs a failure to last for several minutes. Apart from that minute, one probe failed on demo-nginx-stateful, three on demo-nginx and one on demo-nginx-was, out of about 3,540 per endpoint, each on its own.
8. **The two metrics documents disagree about instance names.** The metrics reference lists an `instance` label with the instance name, while the Prometheus guide says the exposition carries no name. The live endpoint matches the guide: series carry only `instance_uuid`, although all three instances have names. The bridge in this repository exports the inventory as `ukc_instance_info`, so the dashboards and alerts show names anyway.
9. **API tokens are not read-only**, as the Prometheus guide points out. The token a scraper holds can also create, stop and delete instances, so a read-only scope for metrics would make it safer to run a collector like this one outside a workstation.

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

**Objective.** 99% over 30 days, so the error budget is 1%.

| Metro | Objective | Baseline it rests on |
|---|---|---|
| fra | 32 ms | 99.94% of the stateful and 99.44% of the stateless wakeups finished within 32 ms |
| was | 64 ms | 99.92% finished within 64 ms, most of them between 32 and 64 ms |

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

**Why per metro.** The first version used 32 ms for every metro and paged for the `was` metro within the first hour. Nothing was wrong there, because the same image simply wakes up more slowly in `was`. An alert that fires on a healthy system teaches people to ignore it, so each objective follows its metro's measured baseline, and a regression against that baseline still spends budget. The baselines come from the first hours of data and should be reviewed once a few weeks have accumulated.

**Burn-rate alerts** follow the multi-window, multi-burn-rate method of the Google SRE workbook:

| Alert | Fires when the error rate is above | Severity |
|---|---|---|
| UnikraftWakeupSLOFastBurn | 14.4× the budget over both 1 h and 5 m, for 2 minutes | page |
| UnikraftWakeupSLOSlowBurn | 6× the budget over both 6 h and 30 m, for 15 minutes | ticket |

A burn rate of 14.4 spends 2% of a 30-day budget in an hour, and a burn rate of 6 spends 5% in six hours. The path was tested end to end: after the objectives changed at about 22:31 UTC, the fast-burn page for `was` resolved at 22:32, and the resolved notification reached Loki through the Alertmanager webhook.

## Alerts

| Alert | Severity | Meaning |
|---|---|---|
| UnikraftMetricsScrapeFailing | critical | The metrics API of a metro has failed to scrape for 5 minutes. |
| UnikraftWakeupSLOFastBurn | critical | The wakeup error budget burns at 14.4× over 1 h and 5 m. |
| UnikraftWakeupSLOSlowBurn | warning | The wakeup error budget burns at 6× over 6 h and 30 m. |
| UnikraftWakeupObjectiveMissing | warning | A metro has had wakeups for 30 minutes without an objective. |
| UnikraftEndpointProbeFailing | critical | Under 80% of the probes to an endpoint succeeded over 5 minutes. |
| UnikraftEndpointSlow | warning | Probes to an endpoint averaged more than 1.5 s over 10 minutes. |
| UnikraftRequestsQueued | warning | More than 5 requests waited in the platform queue at some point in every 5-minute window for 10 minutes. |
| UnikraftInstanceCrashRestart | warning | The platform restarted an instance in the last 30 minutes. |
| UkcBridgeStale | warning | The last full inventory poll is more than 2 minutes old, and has stayed so for 2 more minutes. |
| AlloyRemoteWriteFailing | warning | Samples have failed to reach Mimir for 10 minutes. |
| Watchdog | none | Always fires, to prove that rule evaluation and notifications work. |

Critical alerts go to the `page` receiver, warnings to `ticket` and the Watchdog to a heartbeat route (`mimir/alertmanager/anonymous.yaml`). All receivers are webhooks on the bridge, which prints one logfmt line per notification and ships it to Loki. While a metro cannot be scraped, its burn-rate alerts are inhibited, because they carry no information. Every alert links to its section in [docs/runbooks.md](docs/runbooks.md).

## Dashboards

The dashboards are code: `dashboards/build_dashboards.py` writes `grafana/dashboards/*.json`, and Grafana provisions them read-only into the folder "Unikraft Cloud". Run `make dashboards` after a change.

![The Wakeup SLO dashboard over the measured night, times in Baku (UTC+4)](docs/img/wakeup-slo.png)

The stat panels at the top show the last hour before the end of the range, 12:00–13:00 UTC on 6 December. The stateless fra instance had three slow wakeups in that hour, so its SLI stood at 98.74% and its one-hour burn rate at 1.26, below both alert thresholds.

- **Unikraft Cloud · Wakeup SLO** (home dashboard): the SLI, the burn rate, the objective of each metro, wakeups per minute and probe success at the top; latency quantiles with the objectives drawn as reference lines, the latency heatmap, burn rate by window and ERR lines per start below; then probe duration with its phases, the inventory and the console log.
- **Unikraft Cloud · Fleet**: instances by state and a state timeline, memory, CPU and network, connections and requests, boot and network setup time, starts per hour, and memory-time per hour as a cost proxy.
- **Observability stack · Health**: scrape targets, ingestion into Mimir and Loki, Alloy remote write, the bridge's API calls and shipped lines, the age of the last inventory poll, firing alerts and the notifications the bridge received.

![The Fleet dashboard over one hour on 6 December, times in Baku (UTC+4)](docs/img/fleet.png)

## Live copy on Unikraft Cloud

The measured night also runs on Unikraft Cloud itself, so it can be opened without running anything: **https://winter-shape-g6a7ldab.dal.unikraft.app**. Grafana allows anonymous read-only access there, and the dashboards open on the measured night.

The copy is frozen. It scrapes nothing and holds no API token, because it only serves the data that the full stack collected. Two instances run in the `dal` metro, which has no demo instances:

| Instance | Image | Size | Scale-to-zero |
|---|---|---|---|
| vitrine-prometheus | `prom/prometheus:v3.1.0` with an empty scrape configuration | 512 MiB, 1 vCPU, a 128 MiB volume with the TSDB | stateful, 10 s cooldown, reachable only on the private network as `vitrine-prometheus.internal` |
| vitrine-grafana | `grafana/grafana:13.3.2` with the dashboards and the data source baked in | 512 MiB, 1 vCPU | stateful, 60 s cooldown, public on port 443 |

When nobody looks, both instances sit in standby and use no CPU. On 6 December, with both asleep, the dashboard page answered from Baku in 1.1 s, and the first query through it woke Prometheus over the private network and returned in 0.8 s. So traffic on the private network wakes a scaled-to-zero instance just as public traffic does, and the backend needs no public port.

The data went from Mimir to the volume in three steps. `unikraft/export_tsdb.py` exports the series that the dashboards use as OpenMetrics text, 433 series and about 1.07 million samples. `promtool tsdb create-blocks-from openmetrics` turns them into nine blocks of up to two hours, 4 MiB in all, and `unikraft volume import` copies the blocks onto the volume. A wakeup counter read through the copy gives the same 3,542 wakeups as Mimir. `unikraft/build_dashboards.py` fixes the dashboards to the measured night and replaces the Loki panels with a note, because the copy has no logs.

```bash
export UNIKRAFT_PROFILE_ENV=true UKC_METRO=dal UKC_TOKEN="$(cat ~/.config/unikraft/token)"
unikraft build unikraft/prometheus --output <org>/vitrine-prometheus:latest
unikraft build unikraft/grafana --output <org>/vitrine-grafana:latest
unikraft volumes create --name vitrine-prometheus-data --size 128M
unikraft volumes import vitrine-prometheus-data --source ./blocks
unikraft run --name vitrine-prometheus -m 512M --volume vitrine-prometheus-data:/prometheus \
  --scale-to-zero policy=on,cooldown-time=10000,stateful=true --image <org>/vitrine-prometheus:latest
unikraft run --name vitrine-grafana -m 512M -p 443:3000/tls+http \
  --scale-to-zero policy=on,cooldown-time=60000,stateful=true \
  -e GF_AUTH_ANONYMOUS_ENABLED=true -e GF_AUTH_ANONYMOUS_ORG_ROLE=Viewer -e GF_SECURITY_ADMIN_PASSWORD=<generated> \
  --image <org>/vitrine-grafana:latest
```

The Grafana instance gets the same hardening settings as the local one (no sign-up, no usage reporting, no external snapshots); the full list of `-e` flags is in `unikraft/README.md`.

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
- Because a token has full rights (finding 9), the stack is meant for a workstation. On shared infrastructure it should get a token of its own that is rotated regularly.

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
unikraft/                            frozen copy on Unikraft Cloud: export, dashboards, images
```

## Clean up

```bash
make down                  # stop the stack and keep the data
docker compose down -v     # stop the stack and delete all stored data
curl -sS -X DELETE -H @"$HOME/.config/unikraft/auth.header" \
  https://api.fra.unikraft.cloud/v1/instances/<uuid>
```
