# Deployment and operations

`deploy/setup.sh` targets Ubuntu with systemd. It creates the `flipboard` user, installs the code to `/opt/flipboard`,
the units, the firewall rule and the backup timer. Export a commit and run it from there, so uncommitted edits never ship:

```bash
rm -rf /tmp/flipboard-export && mkdir /tmp/flipboard-export
git archive HEAD | tar -x -C /tmp/flipboard-export && chmod 755 /tmp/flipboard-export
(cd /tmp/flipboard-export && sudo bash deploy/setup.sh)
```

Configuration goes in `/etc/flipboard/env` (see [env.example](../deploy/env.example)). The board listens on loopback only;
publish it to your own devices with `tailscale serve`.

## Backups and restore

`setup.sh` installs a persistent daily backup timer (03:30 plus up to 10 minutes jitter). To run it immediately:
`sudo systemctl start flipboard-backup`. Inspect `journalctl -u flipboard-backup` and
`systemctl list-timers flipboard-backup.timer` after deployment. `flipboard backup` uses SQLite's online backup API
and checks each copy with `integrity_check`, then creates a gzip tar archive containing the main DB, both publishing
registries (including `/home/flipboard/.local/share/marketplace-publishing/drafts.sqlite3` when present), media,
`agent.token`, `/etc/flipboard/env` and `secret.key`. Missing optional registries are logged; a missing main DB or
failed integrity check fails the backup and preserves prior archives. The databases are individually consistent;
there is no shared transaction across databases or the live media tree.

Archives are private (0600 in a 0700 directory) under `/var/lib/flipboard/backups`, with 14 daily and 8 weekly
snapshots. `BACKUP_DIR`, `BACKUP_DAILY_COUNT` and `BACKUP_WEEKLY_COUNT` override these defaults. For a backup directory
outside `/var/lib/flipboard`, add that directory to the backup unit's `ReadWritePaths` drop-in. An optional
`BACKUP_RSYNC_TARGET` copies retained archives with rsync after a successful backup (disabled by default; configure
root's SSH key and known_hosts first). Off-site storage must protect these archives: they contain credentials.
A local backup does not survive loss of the VPS disk. Check the backup journal for off-site copy failures.

Restore on the same paths with this one-line command (replace ARCHIVE; all three services must stay stopped if any
part fails):

```bash
sudo systemctl stop flipboard-web flipboard-worker flipboard-discord && sudo mkdir -p /home/flipboard/.local/share/marketplace-publishing && sudo find /var/lib/flipboard /home/flipboard/.local/share/marketplace-publishing -maxdepth 1 -type f \( -name '*-wal' -o -name '*-shm' \) -delete && sudo tar -xzf ARCHIVE -C / && sudo chown -R flipboard:flipboard /var/lib/flipboard /home/flipboard/.local/share/marketplace-publishing && sudo systemctl start flipboard-web flipboard-worker flipboard-discord
```

The archive stores paths relative to `/`; custom DB/media paths are preserved. Remove stale WAL/SHM sidecars for
custom paths too before extracting. On a fresh host, run setup first to create the service user.
Test recovery into a scratch directory with `tar -xzf ARCHIVE -C SCRATCH` and Python's
`sqlite3.connect(path).execute("PRAGMA integrity_check").fetchall()` before relying on backups. Codex authentication
is not archived; log in again after host recovery. Restore does not send or publish anything until services restart.

## Firewall

The firewall rejects only nanobot's Unix uid (`user`, normally 1000): loopback TCP/8000 and TCP/443 to this
node's own IPv4/IPv6 Tailscale addresses. It is idempotent and runs after tailscaled starts or restarts. It does
not block the flipboard uid, root, tailscaled, or access from other tailnet devices. Deployment fails closed if
Tailscale cannot report both addresses. To verify after a deployment, request `https://<host>.<tailnet>.ts.net/api/health` as nanobot's user over IPv4 and
IPv6: both must fail to connect, while the same request from your own device returns `200`.

**The fence assumes nanobot's user cannot elevate privileges.** Give it no sudo rights and no `docker` group
membership, otherwise a shell tool could bypass the rule.

## Monitoring

Create a **healthchecks.io** check with a 10 minute period and 2 hour grace, enable its email/push integration,
and put its ping URL in `HEALTHCHECK_URL` in `/etc/flipboard/env`. Restart `flipboard-worker` after editing the env.
Every completed tick pings it (at most every 10 minutes), so missed pings mean the worker or VPS is dead or hung.
A failing step (Chrome, Vinted, Codex…) still lets the tick complete; those failures are reported by the board's
status bar and its Discord alert instead. The external monitor must be configured by the owner; leaving the variable empty disables these alerts.

The worker also notifies systemd after each completed tick, before the external ping. `WatchdogSec=3h` restarts a
hung worker; it does not restart for failing steps, which a restart would not fix. This deliberately allows long model work: five serial evaluations can each take 600 seconds,
plus a model fallback (up to another 600 seconds per call with custom model settings), drafting and chat. Draft
and chat loops depend on backlog and have no finite tick maximum; if those workloads grow, reduce the work per
tick or adjust the watchdog via a unit drop-in. A 30 minute watchdog would interrupt legitimate evaluation ticks.
`worker --once` continues to run one tick without requiring systemd.

## Service hardening and shutdown

Worker and Discord units use `ProtectSystem=strict`, `NoNewPrivileges` and private `/tmp`. Discord writes only
the database directory. Worker also writes Codex's home, the legacy publishing registry, and the service user's
cache directory; setup creates these before starting services. Media and the normal publishing registry are
inside `/var/lib/flipboard`. If overriding paths, add the new directories to the relevant unit's `ReadWritePaths`.
`PrivateTmp` supplies writable scratch space for Codex and Playwright. `ProtectHome`, `PrivateDevices`, namespace
restrictions, syscall filters and `MemoryDenyWriteExecute` are deliberately omitted: the worker runs Codex/Node
and Playwright subprocesses and reads their installed resources. Those need runtime validation before tighter
restrictions. After deployment, check the journal for permission errors and verify a normal tick.

On SIGTERM/SIGINT the continuous worker finishes its current step, skips subsequent steps (including new send
steps), and wakes immediately if idle. `KillMode=mixed` lets the active Codex/Node subprocess finish instead of
terminating it at the same time as the parent. `TimeoutStopSec=20min` bounds shutdown; a longer or wedged step is
then killed with its whole control group. Interrupted sends/publications retain the existing uncertain-state
handling and are not automatically retried. Shutdown does not add cancellation inside the marketplace send code.

`setup.sh` checks its working directory, excludes developer credentials/config/cache directories and tests from
rsync, and stops existing worker/Discord/web services before modifying live code or the venv. If a build or sync
fails, services stay stopped and setup prints a recovery instruction: fix the error and rerun setup from the repo
root. This trades deployment downtime for avoiding a running process loading a partially updated release.
It does not provide atomic release rollback; keep the previous revision available when deploying.
