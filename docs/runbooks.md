# Runbooks

One section per alert in `mimir/rules/anonymous/unikraft.yaml`. Each alert's `runbook_url` points here. Queries run in Grafana Explore against the `Mimir` or `Loki` data source, and the shell commands run from the repository root.

Two facts help with almost every alert. Platform series carry only `instance_uuid`, so add `* on (instance_uuid) group_left (instance_name) ukc_instance_info` to see names. The bridge reads the token from `/run/secrets/ukc_token` and logs only endpoints and status codes, so its logs are safe to share.

## UnikraftMetricsScrapeFailing

**Meaning.** Alloy has failed to scrape `https://api.<metro>.unikraft.cloud/v1/instances/metrics` for 5 minutes.

**Impact.** Platform metrics and the wakeup SLO of that metro are blind until the scrape recovers. The burn-rate alerts of the metro are inhibited meanwhile, so a real burn would go unseen.

**Check.**
- The last scrape error, on the Alloy UI at http://localhost:12345 (component `prometheus.scrape.instances`), or in `docker compose logs alloy --since 15m`.
- Whether other metros fail too: `up{job="instances"}`. All metros down at once points to the token or the local network, a single metro to that metro's API.
- The status codes the bridge sees for the same metro: `sum by (code) (increase(ukc_bridge_api_requests_total{metro="<metro>"}[15m]))`. A 401 means the token was revoked or rotated.
- Whether the API answers at all: `curl -sS -o /dev/null -w '%{http_code}\n' -H @"$HOME/.config/unikraft/auth.header" https://api.<metro>.unikraft.cloud/v1/instances/metrics`.

**Fix.** After a token rotation, write the new token to the file that `UKC_TOKEN_FILE` names and run `docker compose up -d --force-recreate alloy bridge`, because a Docker secret is mounted when a container is created. For a platform-side outage, check the Unikraft status channels and wait; the alert resolves by itself.

## UnikraftWakeupSLOFastBurn

**Meaning.** Over both the last hour and the last 5 minutes, more than 14.4% of an instance's wakeups took longer than its metro's objective. At this rate 2% of a 30-day error budget goes every hour.

**Impact.** Requests that hit a scaled-to-zero instance wait longer before the instance runs. Users far from the metro may not notice, because the network costs more than the wakeup (see the findings in the README), but nearby users and chained services will.

**Check.**
- Which instances and metros burn: the "Burn rate by window" panel of the Wakeup SLO dashboard, or `(1 - metro_instance_uuid:instance_wakeup_sli:ratio_rate5m) / 0.01`.
- Where the wakeups land: the latency heatmap, or `sum by (le) (increase(instance_wakeup_latency_seconds_bucket{instance_uuid="<uuid>"}[30m]))`. A whole distribution that moved points to the host or the metro; a new tail points to contention.
- Whether all instances of the metro move together. If they do, the cause is platform-side; if only one moves, compare its image, memory size and scale-to-zero mode with the others in the inventory table.
- Errors around the same time: `{source="unikraft-console", instance_name="<name>", level="ERR"}` and the "ERR lines per start (5m)" panel, where a steady 3 is normal.
- Restarts: `increase(instance_restart_count{instance_uuid="<uuid>"}[1h])`.

**Fix.** A change of your own (image, memory, mode) gets rolled back. A platform-side regression gets reported to Unikraft with the time range and the heatmap. If the metro has really become slower for good, change its line in `metro:instance_wakeup_slo_objective:seconds` on purpose, with the new baseline in the commit message, never just to silence the page.

## UnikraftWakeupSLOSlowBurn

**Meaning.** Over both the last 6 hours and the last 30 minutes, more than 6% of an instance's wakeups missed the objective. At this rate 5% of a 30-day budget goes every 6 hours.

**Impact.** No emergency, but the monthly budget will run out if the trend holds. This is a ticket for working hours.

**Check.** The same queries as for the fast burn, over 6 to 24 hours instead of one. Look for a slow drift on the "Wakeup latency p50 / p95 / p99" panel and for a daily pattern, which would point to load on shared hosts.

**Fix.** As for the fast burn. If the drift is real and stable, agree on a new objective and change it in the objectives rule.

## UnikraftWakeupObjectiveMissing

**Meaning.** Instances in a metro have woken up for 30 minutes, but the metro has no line in `metro:instance_wakeup_slo_objective:seconds`. No SLI is computed there, and no burn alert can fire.

**Impact.** The wakeup latency of that metro is collected but not judged.

**Check.** Let the instances run for a few hours, then read the baseline: `sum by (le) (increase(instance_wakeup_latency_seconds_bucket{metro="<metro>"}[6h]))`. Pick the lowest bucket edge that holds at least 99% of the wakeups, with some margin.

**Fix.** Add one line for the metro to the objectives rule in `mimir/rules/anonymous/unikraft.yaml`, with the bucket edge as the value and as the `le` label (spelled as Mimir stores it, for example `"0.032"`). The ruler picks up the file within 30 seconds.

## UnikraftEndpointProbeFailing

**Meaning.** Fewer than 80% of the blackbox probes to an endpoint succeeded over 5 minutes.

**Impact.** Users of that endpoint get errors or time-outs. Probes run from this machine, so a local network problem looks the same at first.

**Check.**
- Whether all targets fail together: `probe_success{job="blackbox"}`. All of them at once points to the local network or DNS, a single one to that instance.
- Which phase fails, on the "Probe phases" panel, and the HTTP status: `probe_http_status_code{instance_name="<name>"}`.
- The instance state in the inventory and on the Fleet dashboard. A stopped instance has no series at all, because the metrics endpoint reports only instances that a live virtual machine backs.
- The console: `{source="unikraft-console", instance_name="<name>"}` for a crash or a boot that never finished.

**Fix.** Start a stopped instance through the API or the console. Roll back a bad image. If the platform restarts the instance in a loop, see UnikraftInstanceCrashRestart.

## UnikraftEndpointSlow

**Meaning.** Probes to an endpoint averaged more than 1.5 s over 10 minutes.

**Impact.** The cold path is slow for clients near the probe location. Over the night of 5 to 6 December 2026 the 95th percentile from Baku was 0.39 s and 0.43 s for the fra instances and 0.66 s for the `was` instance, so 1.5 s is more than twice the slowest normal value.

**Check.** Split the time on the "Probe phases" panel. Slow `resolve` points to DNS, slow `connect` and `tls` to the network path, and slow `processing` to the wakeup or the application, so compare it with the wakeup latency of the same instance. A rise in `instance_nqueued` means requests wait at the platform.

**Fix.** Nothing to fix for a network detour except to confirm it from a second location. A slow wakeup is handled as in UnikraftWakeupSLOFastBurn.

## UnikraftRequestsQueued

**Meaning.** More than 5 requests waited in the platform queue at some point in every 5-minute window for 10 minutes.

**Impact.** Requests arrive faster than the instance accepts them, so latency grows and clients may time out.

**Check.** Compare `instance_nqueued`, `instance_nreqs` and `rate(instance_ntotal[5m])` on the Fleet dashboard, together with CPU and memory of the instance. Look for a burst of traffic or an instance that stopped accepting connections.

**Fix.** Give the instance more memory or vCPUs, add instances behind the service group, or set up autoscaling. A stuck application needs a restart and a look at its console log.

## UnikraftInstanceCrashRestart

**Meaning.** `instance_restart_count` grew during the last 30 minutes. The platform restarts an instance after a crash, according to its restart policy.

**Impact.** Requests in flight during the crash fail, and the instance goes through a cold start.

**Check.** Read the console just before the restart: `{source="unikraft-console", instance_name="<name>"}`, and the instance history with `curl -sS -H @"$HOME/.config/unikraft/auth.header" https://api.<metro>.unikraft.cloud/v1/instances/<uuid>/history`. Check whether memory RSS grew towards the instance's memory size on the Fleet dashboard, which points to running out of memory.

**Fix.** Raise `memory_mb` for an out-of-memory crash and roll back a change that started the crashes. The counter only grows, so the alert resolves 30 minutes after the last restart.

## UkcBridgeStale

**Meaning.** The last full inventory poll of all metros is more than 2 minutes old and has stayed so for 2 more minutes, or the bridge is not exporting its metrics at all.

**Impact.** Dashboards and alerts lose instance names, new instances get no console logs, and Loki stops receiving console output. Platform metrics and the SLO keep working.

**Check.** `docker compose ps bridge` and `docker compose logs bridge --since 15m`. The per-metro poll age shows which metro blocks the cycle: `time() - ukc_bridge_metro_last_success_timestamp_seconds`. API status codes are in `ukc_bridge_api_requests_total`.

**Fix.** Restart it with `docker compose restart bridge`. Read positions are kept in the `bridge-state` volume, so a restart neither loses nor repeats console lines. A metro that keeps failing usually means a token or API problem, as in UnikraftMetricsScrapeFailing.

## AlloyRemoteWriteFailing

**Meaning.** Alloy fails to write some samples to Mimir.

**Impact.** Gaps in every metric, including the SLO. A total failure stops this metric as well, and then the Watchdog heartbeat is the signal.

**Check.** Readiness with `curl -s http://127.0.0.1:9009/ready`, the Mimir logs with `docker compose logs mimir --since 15m` (look for limit or out-of-order errors), and the "Alloy remote write" panel on the stack dashboard. Disk space for the Docker volumes is worth a look too.

**Fix.** Restart Mimir if it is not ready. Raise the limit in `mimir/mimir.yaml` if samples are rejected by a per-tenant limit. Alloy keeps a write-ahead log, so short outages are replayed after Mimir recovers.

## Watchdog

**Meaning.** This alert always fires. It reaches the bridge through Alertmanager as a heartbeat on the `heartbeat` route, every five to six minutes, because Alertmanager checks the five-minute repeat interval once a minute.

**Impact.** None while it fires. If the heartbeats stop, rule evaluation, Alertmanager or the bridge is broken, and no other alert can be trusted.

**Check.** The latest heartbeat in Loki: `{source="alertmanager"} |= "alertname=Watchdog"`. Heartbeats carry `route="heartbeat"` since 13:07 UTC on 6 December 2026; before that they were logged under `route="ticket"`, so count tickets with `!= "Watchdog"`. If it is missing, check `docker compose ps`, the Mimir ruler with `curl -s http://127.0.0.1:9009/prometheus/api/v1/rules` and the bridge logs.

**Fix.** Restore whichever part is down. In a real deployment the heartbeat goes to an external dead man's switch, which pages when it stops arriving.
