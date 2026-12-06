# Frozen copy on Unikraft Cloud

These files build the read-only copy of the measured night that runs on Unikraft Cloud. The main README explains why it exists and how the data got there.

| Path | Purpose |
|---|---|
| `export_tsdb.py` | Exports the series the dashboards use from Mimir as OpenMetrics text. |
| `build_dashboards.py` | Copies `grafana/dashboards/*.json` into `grafana/dashboards/` here, fixed to the measured night, with the Loki panels replaced by a note. |
| `prometheus/` | Prometheus with an empty scrape configuration and unlimited retention, so the imported blocks are kept. |
| `grafana/` | Grafana with the dashboards and a data source that points at `vitrine-prometheus.internal:9090`. The data source keeps the uid `mimir`, so the dashboards work unchanged. |

Grafana is started with these settings. The admin password is generated and kept outside the repository; visitors use anonymous Viewer access.

```bash
unikraft run --name vitrine-grafana -m 512M -p 443:3000/tls+http \
  --scale-to-zero policy=on,cooldown-time=60000,stateful=true \
  -e GF_SECURITY_ADMIN_USER=admin -e GF_SECURITY_ADMIN_PASSWORD=<generated> \
  -e GF_AUTH_ANONYMOUS_ENABLED=true -e GF_AUTH_ANONYMOUS_ORG_ROLE=Viewer -e GF_AUTH_ANONYMOUS_HIDE_VERSION=true \
  -e GF_USERS_ALLOW_SIGN_UP=false -e GF_USERS_ALLOW_ORG_CREATE=false \
  -e GF_ANALYTICS_REPORTING_ENABLED=false -e GF_ANALYTICS_CHECK_FOR_UPDATES=false \
  -e GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES=false -e GF_ANALYTICS_FEEDBACK_LINKS_ENABLED=false \
  -e GF_NEWS_NEWS_FEED_ENABLED=false -e GF_SECURITY_DISABLE_GRAVATAR=true \
  -e GF_SNAPSHOTS_EXTERNAL_ENABLED=false -e GF_PLUGINS_PREINSTALL_DISABLED=true \
  -e GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH=/etc/grafana/dashboards/ukc-wakeup-slo.json -e GF_LOG_LEVEL=warn \
  --image <org>/vitrine-grafana:latest
```

To take the copy down:

```bash
unikraft instances delete vitrine-grafana vitrine-prometheus
unikraft volumes delete vitrine-prometheus-data
```
