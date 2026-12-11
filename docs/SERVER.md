# Server mode

Server mode lets you manage **many devices from one web page**: your PCs, a home lab, VMs or a whole fleet. If you only want to set up the PC in front of you, you don't need any of this: run `openite` (see [CLI.md](CLI.md)).

```
   You (browser)                                  Each device
        │                                      ┌───────────────┐
        ▼                                      │ openite agent │── winget / brew / apt
  ┌────────────┐   devices ask "any work?"     └──────▲────────┘
  │  Openite   │◄──────────────────────────────────────┘   (outbound HTTPS/HTTP only,
  │  server    │   jobs, results, inventory                  nothing to open on devices)
  └────────────┘
   SQLite file
```
- The **server** stores accounts, devices, tags, profiles, scripts, schedules, jobs and the audit log in one SQLite file.
- The **agent** is the same `openite` binary you use on the command line, run as `openite run`. It keeps a request open to the server, so jobs start the moment you press the button (it falls back to polling every 15 s where long requests aren't allowed). It streams live output and per-step status while a job runs, and reports what's installed.
- The **web page** gets changes pushed to it (server-sent events), so installs, device status and logs update live without refreshing.
- Devices **pull** work. You never need inbound ports or remote-access tools on managed machines.

## 1. Start a server

Pick one. You need Python 3.9+ or Docker; nothing else.

**Docker (recommended for home labs)**
```bash
git clone https://github.com/kstasielowicz/openite && cd openite
docker compose up -d                    # data lives in the "openite-data" volume
```
**Plain Python**
```bash
python server/server.py --host 0.0.0.0 --port 8080 --db /var/lib/openite/openite.db
```
**systemd service:** copy the repo to `/opt/openite` and use [deploy/openite-server.service](../deploy/openite-server.service).

Open `http://<server>:8080`, **Create account**, and you're in. Then stop strangers from registering:
```bash
# docker-compose.yml: uncomment  OPENITE_NO_REGISTRATION: "1"   then  docker compose up -d
# plain Python:               add --no-registration
```

### Put HTTPS in front (do this before leaving your LAN)
The server speaks plain HTTP. Anything beyond a trusted LAN needs a reverse proxy with TLS. Agents refuse plain `http://` to public addresses on their own.

Caddy (automatic certificates), `Caddyfile`:
```
openite.example.com {
    reverse_proxy 127.0.0.1:8080
}
```
Then enroll agents with `--server https://openite.example.com`.

Live updates and instant job start use long-lived HTTP requests, so a reverse proxy must **not buffer or time out** them. Caddy works as-is. For nginx:
```nginx
location / {
    proxy_pass http://127.0.0.1:8080;
    proxy_http_version 1.1;
    proxy_buffering off;          # server-sent events must not be buffered
    proxy_read_timeout 70s;       # longer than the 25 s agent long-poll and the 15 s event keep-alive
}
```
If a proxy blocks long requests, nothing breaks: agents fall back to polling and the page to a 5 s refresh.

## 2. Add devices

In the UI: **Devices → Get enrollment command**. On the device (Windows: open PowerShell; Linux: a shell):
```powershell
openite enroll --server http://192.168.1.10:8080 --code 1A2B3C4D     # code is single-use, valid 15 min
openite install-service                                               # start automatically from now on
```
- **Windows:** `install-service` creates a Scheduled Task that runs at logon with elevated rights. Run it from an *Administrator* terminal. `--system` runs it as SYSTEM at boot, but winget is unreliable as SYSTEM, so test first.
- **Linux:** run with `sudo` (creates a systemd unit). **macOS:** creates a LaunchAgent.
- Check it worked: the device appears in the UI with a green dot within seconds. To run in the foreground instead: `openite run`.

### Many machines at once (golden images, cloud-init, Ansible)
Turn on **Advanced → Devices → Create reusable key** (optionally with tags like `prod, dc:eu`). Every machine that enrolls with that key joins with those tags, no per-machine code:
```bash
openite enroll --server https://openite.example.com --code <REUSABLE_KEY> --name "$(hostname)"
```
A reusable key doesn't expire. Treat it like a password.

## 3. Organize and control

| Want to… | Use |
|---|---|
| Act on a group | **Tags** (`#kitchen`, `#prod`). Devices tab → Tags. "Select" chips pick all devices with a tag. |
| Install the same set everywhere | **Profiles**: a full-page builder with apps (pick a pack or search), **Windows setup** (tweaks, optional features, Windows Update) and scripts. Then *Apply to devices* or use it in Auto-sync. |
| Set Windows up the same way everywhere | **Windows setup** actions inside a profile: show file extensions, turn off ads, dark mode, power plan, Remote Desktop, WSL, Hyper-V, Sandbox, .NET 3.5, OpenSSH server, remove SMB1, a restore point first, and Windows Update (all, security only, or specific KB numbers). Only action ids travel to devices; the PowerShell is built into the agent. |
| Keep machines identical automatically | **Auto-sync** (Advanced): "devices tagged X should have profile Y". See [AUTO-UPDATES.md](AUTO-UPDATES.md). |
| Update everything on a schedule | **Scheduled updates** (Advanced → Auto-sync tab). |
| Run a setup script | **Scripts** (PowerShell / bash / cmd), attach to a profile or run on selected devices. |
| Pin an exact version | Give an app a version in a **Profile**, or add it to your selection from the app's ⓘ details. Devices install exactly that version. |
| Stop an app from updating | **Hold** in the app details or a device's **Software** tab. Held apps are skipped by "update everything" and scheduled updates. |
| Roll out safely | Automatic for 4+ devices: canary ~10% → ~40% → rest, **halts** if >20% of finished devices fail. |
| See what happened | **Activity** (each step with its own output; failed steps open by themselves), **Events** (devices joining, going offline, coming back, jobs failing) and **Audit log** (who changed what). |
| See what is reachable | **Monitoring**: online now, availability per hour/6 h/day for 24 h, 7 d or 30 d, uptime %. For graphs over time use Prometheus + Grafana (section 5b). |

> **Scripts are remote code execution** on every device they run on. Only add scripts you trust, keep the server private, and use tags + staged rollouts.

**Large fleets.** The Devices list has quick views (All, Online, Offline, Need updates), sortable columns, 50 devices per page, and *select all matching* for bulk actions. Monitoring lists problems first. *Needs attention* on the Overview groups devices by problem, and the **Sites** table shows each site's online count and pending updates. Press **Ctrl+K** anywhere to jump to a device (by name, IP, serial, owner or asset tag), an app, a profile or a page.

## 3b. Device pages and settings

Click any device for its own page:
- **Overview**: operating system and build, model, CPU, memory, system disk, GPU, IP addresses, time zone, uptime, agent version, whether the agent runs elevated, and whether it is a VM. Memory and disk bars turn amber or red on *free space*, not just percentage, so a 4 TB disk at 92% is not an alarm.
- **Software**: every catalog app on that device with its installed and available version, and per-app **Update / Hold / Uninstall**.
- **Activity**: that device's jobs.
- **Record** (like NetBox): status (active, planned, staged, maintenance, decommissioning, retired), role, site, location, owner, asset tag, purchase and warranty dates, description, and any **custom fields** you like. Next to it, what the agent detected: serial number, model, full Windows version with patch level (`10.0.26200.9457 (25H2)`), edition and the newest installed update. The Devices list filters by site and status, and search covers role, owner, asset tag and serial.
- **Windows Update** (on Overview, Windows devices): updates waiting on that machine (the agent checks every 6 hours), with *Install all*, *Security only*, per-update *Install*, and *Check now*.
- **Settings**: name, tags, notes (rack, owner, purpose), and a **maintenance window**.

**Maintenance window:** a daily time range (it may cross midnight, e.g. 22:00 to 05:00, in server time). Automatic work (scheduled updates and auto-sync) waits for the window; jobs you start by hand always run immediately.

**Overview page** summarises the fleet: devices online, pending updates by app, operating-system mix, jobs in the last 24 h, recent failures, and a **Needs attention** list (offline over a day, low free disk, out of sync).

The sidebar's **Settings** page holds server-wide options. Only the **first account** (the administrator) can change them:
| Setting | Meaning |
|---|---|
| Allow new accounts to register | Turn off once your team has accounts. |
| Check-in interval | Seconds between device polls (5-300, default 15). Agents adopt a change within one interval. |
| Keep job history | Days of finished jobs to keep (default 90). The audit log keeps 365 days. |

## 4. Running more than one server

Openite is built so **one server manages many devices**. A single small box comfortably handles a home lab or a few hundred machines (single process, SQLite). Use several servers when you want hard separation:

| Situation | Setup |
|---|---|
| **Separate environments or sites** (prod vs lab, office A vs B, customer 1 vs 2) | Run one server per environment. Each device enrolls with exactly one. They share nothing, so a mistake in lab can't touch prod. |
| **Separate people/teams, one server** | Each person creates their own **account** on the same server. Accounts are fully isolated (devices, scripts, jobs, audit). |
| **One machine managed by two servers** (e.g. a personal and a work server) | Run **two agents** with their own config and service name:<br>`openite enroll --server https://a --code X --config C:\openite\a.json`<br>`openite enroll --server https://b --code Y --config C:\openite\b.json`<br>`openite install-service --config C:\openite\a.json --name openite-a`<br>`openite install-service --config C:\openite\b.json --name openite-b`<br>Avoid rules from both servers touching the same apps; they would fight. |
| **Move a device to another server** | Remove it in the old UI, stop its service, `openite enroll` against the new server. |

There is no federation or cross-server dashboard yet. If you need one view over many sites, run a central server and enroll everything there, using tags (`site:berlin`, `env:prod`) to keep them apart.

## 5. Operating the server

- **Back up:** stop the server (or use `sqlite3 openite.db ".backup openite-backup.db"`) and copy the DB file. It holds everything.
- **Upgrade:** `git pull && docker compose up -d --build` (or restart the Python process). The database upgrades itself.
- **Update agents:** re-run the installer (`irm … | iex`, or replace `openite.exe`) and restart the service. Agents and server stay compatible across 0.3.x.
- **Time:** scheduled updates use the **server's local time**; set `TZ` (Docker) or the system clock accordingly.
- **Ports:** only the server port (default 8080, or 443 behind your proxy) needs to be reachable from devices.

## 5a. Known vulnerabilities (CVE)

The **Security** page lists every vulnerable app version in the fleet, worst first: actively exploited (CISA KEV) and critical ones on top, with the devices that have it and an **Update** button for the devices where an update is already waiting. Each device's Software tab and every app's details show the same per version, with links to the CVE entries.

How it works: the server downloads each installed app's CVE list from the US National Vulnerability Database (nvd.nist.gov) once a day and matches it against installed versions itself. Only product names such as `mozilla:firefox` are sent; nothing about your devices. NVD entries without a clear version range are ignored, so an empty list means "nothing known", not "proven safe". 78 catalog apps have a CVE mapping.

| Variable / setting | Effect |
|---|---|
| Settings → Vulnerability checks | Turn the checks on or off (administrator). |
| `OPENITE_NVD_API_KEY` | Free key from nvd.nist.gov: faster downloads (otherwise one request every 6.5 s, as NVD asks). |
| `OPENITE_NO_CVE=1` | Never contact NVD. Works for the server and the local app. |

**Windows settings.** Agents also report which *Windows setup* settings are already in place (file extensions, dark mode, SMB1, WSL…), read for the signed-in user. A device's Overview shows them, with one click to apply the recommended ones that are off.

## 5b. Logs and monitoring

**Console logs.** The server prints one line per event, readable in `docker logs openite` or `journalctl`:
```
2026-10-02 23:21:14 INFO    nas-01 is back online  kind=device.online account=1 device=2
2026-10-02 23:25:40 ERROR   Install Git failed on desk-01  kind=job.failed account=1 device=1
```
| Variable | Values |
|---|---|
| `OPENITE_LOG_LEVEL` | `info` (default), `debug` (every request), `warning` (problems only) |
| `OPENITE_LOG_FORMAT` | `text` (default) or `json`, one object per line for Loki, Elasticsearch or Graylog |

**Prometheus and Grafana.** In *Settings → Monitoring* create a metrics token (administrator only; shown once). Prometheus scrapes `GET /metrics` with `Authorization: Bearer <token>`. Series (labels `device`, `id`, `os`, `site`, `role`):
`openite_device_up`, `openite_device_last_seen_seconds`, `openite_device_package_updates`, `openite_device_packages_installed`, `openite_device_windows_updates_pending`, `openite_device_disk_free_gigabytes`, `openite_device_memory_used_ratio`, `openite_device_uptime_seconds`, `openite_device_info` (version, agent, status) and `openite_jobs{status}`.

A ready setup lives in [`deploy/monitoring`](../deploy/monitoring): put the token in `deploy/monitoring/openite-token`, then `docker compose up -d` there and open Grafana on port 3000. The **Openite fleet** dashboard (reachability timeline, offline count, updates waiting, free disk, memory, inventory table, filters by site and role) is installed automatically.

## 6. Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| Device never appears | Wrong `--server` URL or firewall; the code expired (15 min) or was already used. Generate a new one. |
| Device shows offline | Its agent isn't running. Start `openite run` or the service; check `openite install-service` ran elevated. |
| `refusing plain http://` on enroll | You pointed at a public address without TLS. Use `https://` (recommended) or `--allow-insecure`. |
| Page doesn't update live (header dot is grey) | A proxy is buffering or cutting long requests. See the nginx settings above. The page still refreshes every few seconds. |
| Job stays "waiting" | The device is off or its agent stopped; it runs when the agent returns. Cancel it in Activity if you no longer want it. |
| Rollout shows "not started" | The canary group failed and the rollout halted on purpose. Read the failed job log, fix, re-run. |
| Installs fail with access denied | The agent isn't elevated. On Windows install the service from an Administrator terminal. |
| A device shows few details | Older agents (before 0.5) don't report hardware. Update the agent (re-run the installer). |
| An app isn't detected as installed | Add a `"match"` alias in `catalog/catalog.json` (see [CONTRIBUTING.md](../CONTRIBUTING.md)). |
