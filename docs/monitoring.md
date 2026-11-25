# Monitoring

## Alert list

| Alert | Signal | Notes |
| --- | --- | --- |
| Site down | `/health` ≠ 200 from outside | Probe a school host and `admin.<domain>` |
| 5xx rate | Reverse-proxy or app status ≥ 500 | Burn alert after a short window |
| Disk &gt; 80% | Host filesystem | Include Docker volume mount |
| Memory &gt; 85% | Host memory | 2 GB droplet — leave headroom |
| No registers by 10:00 IST | Product metric on working days | Wire later; until then morning runbook check |
| Burst of failed logins | axes / Cloudflare | Real client IP must be CF-Connecting-IP (see proxy tests) |
| Backup missing | Heartbeat URL silent | `BACKUP_HEARTBEAT_URL` |
| Deploy failed | GitHub Actions | Notify on workflow failure |

## Uptime monitor

Point any HTTP(S) monitor (Better Stack, UptimeRobot, Pingdom, …) at:

- `https://<any-school>.<domain>/health` — expect **200** and **empty body**
- `https://admin.<domain>/health` — same

Check every 1–5 minutes. Alert on non-200 or timeout. Do not scrape HTML login pages for uptime (they change).

## Grafana Alloy example (disabled until you add keys)

Save as `/etc/alloy/config.alloy` on the droplet when you are ready. Leave Grafana Cloud tokens out of the repo.

```alloy
// DISABLED until GRAFANA_CLOUD_* secrets exist on the host.
// Install Alloy from Grafana docs, then enable this file.

prometheus.exporter.unix "host" {
  include_exporter_metrics = true
}

prometheus.scrape "host" {
  targets = prometheus.exporter.unix.host.targets
  forward_to = [prometheus.remote_write.grafanacloud.receiver]
}

loki.source.docker "containers" {
  host = "unix:///var/run/docker.sock"
  forward_to = [loki.write.grafanacloud.receiver]
}

prometheus.remote_write "grafanacloud" {
  endpoint {
    url = sys.env("GRAFANA_CLOUD_PROM_URL")
    basic_auth {
      username = sys.env("GRAFANA_CLOUD_PROM_USER")
      password = sys.env("GRAFANA_CLOUD_API_TOKEN")
    }
  }
}

loki.write "grafanacloud" {
  endpoint {
    url = sys.env("GRAFANA_CLOUD_LOKI_URL")
    basic_auth {
      username = sys.env("GRAFANA_CLOUD_LOKI_USER")
      password = sys.env("GRAFANA_CLOUD_API_TOKEN")
    }
  }
}
```

Until keys exist, rely on Cloudflare analytics, GitHub Actions emails, the backup heartbeat, and an external uptime check.

## Sentry

Set `SENTRY_DSN` in the server env file. The app uses `send_default_pii=False` and scrubs sensitive keys before send. Leave the DSN empty to disable.
