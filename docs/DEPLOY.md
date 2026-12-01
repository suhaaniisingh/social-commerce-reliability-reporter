# Deploying the Reliability Reporter

How the server is set up, and how to rebuild it from nothing. Decisions and their reasons are in `docs/DECISIONS.md` (2026-11-26, Phase 3).

## The server

| What | Value |
|---|---|
| Google Cloud project | `social-commerce-reliability` |
| VM | `reporter-vm`, zone `us-central1-a`, machine type **e2-micro** (2 shared vCPUs, 1 GB RAM; Always Free) |
| OS | Ubuntu 24.04 LTS |
| Disk | 30 GB **standard** persistent disk (`pd-standard`, the only type the free tier covers; the console's default "balanced" disk is billed) |
| Public IP | static address `reporter-ip` = **34.68.212.170** (about $3.65/month: the one paid item) |
| Firewall | `default-allow-ssh` (22), `allow-web` (80, 443, for VMs tagged `web`), `default-allow-icmp` (ping), `default-allow-internal`. The default RDP rule (3389) was deleted. |
| Cloud permissions | **only adding backup files**: the VM runs as `reporter-backup`, which can create files in the backup bucket and do nothing else (see Database backups) |
| SSH keys | per-VM only (`block-project-ssh-keys=TRUE`): keys added to the project don't open this VM |

## Rebuilding it from nothing

1. **Create the address, the firewall rule and the VM** (from your Mac, logged in with `gcloud`):

   ```bash
   gcloud compute addresses create reporter-ip --region us-central1
   gcloud compute firewall-rules create allow-web --network default --direction INGRESS \
     --allow tcp:80,tcp:443 --source-ranges 0.0.0.0/0 --target-tags web
   gcloud compute firewall-rules delete default-allow-rdp   # Windows remote desktop: never needed

   # The backup bucket, and an account that may only add files to it
   gcloud storage buckets create gs://social-commerce-reliability-backups --location us-central1 \
     --uniform-bucket-level-access --public-access-prevention
   echo '{"rule":[{"action":{"type":"Delete"},"condition":{"age":14}}]}' > lifecycle.json
   gcloud storage buckets update gs://social-commerce-reliability-backups --lifecycle-file lifecycle.json
   gcloud iam service-accounts create reporter-backup
   gcloud storage buckets add-iam-policy-binding gs://social-commerce-reliability-backups \
     --member serviceAccount:reporter-backup@social-commerce-reliability.iam.gserviceaccount.com \
     --role roles/storage.objectCreator

   gcloud compute instances create reporter-vm \
     --zone us-central1-a \
     --machine-type e2-micro \
     --image-family ubuntu-2404-lts-amd64 --image-project ubuntu-os-cloud \
     --boot-disk-size 30GB --boot-disk-type pd-standard \
     --address reporter-ip \
     --tags web \
     --service-account reporter-backup@social-commerce-reliability.iam.gserviceaccount.com \
     --scopes https://www.googleapis.com/auth/devstorage.read_write \
     --metadata block-project-ssh-keys=TRUE \
     --shielded-secure-boot --shielded-vtpm --shielded-integrity-monitoring
   ```

2. **Run the setup script** (SSH hardening, automatic security updates, 2 GB swap, Docker, the `deploy` user, `/opt/reporter`, the nightly backup timer):

   ```bash
   gcloud compute scp deploy/server-setup.sh reporter-vm:~ --zone us-central1-a
   gcloud compute ssh reporter-vm --zone us-central1-a --command "sudo bash ~/server-setup.sh"
   ```

   The script is safe to run again; each step checks whether it's already done.

## Logging in

```bash
gcloud compute ssh reporter-vm --zone us-central1-a
```

`gcloud` creates an SSH key on your Mac the first time (`~/.ssh/google_compute_engine`) and adds its public half to this VM's metadata; Google's guest agent then installs it on the VM.

## What the setup script does, and why

| Step | Why |
|---|---|
| `PermitRootLogin no`, passwords off | Only key-based logins as a normal user; attackers constantly try passwords and `root` on every public server |
| Automatic security updates (`unattended-upgrades`, daily) | Security patches are installed without anyone remembering to |
| 2 GB swap, `vm.swappiness=10` | 1 GB of RAM is tight. Swap is an emergency overflow so a memory spike slows things down instead of the kernel killing a process; low swappiness keeps normal work in RAM |
| Docker from Docker's own apt repository | Ubuntu's own package lags behind; this is Docker's documented install method |
| Container logs: `local` driver, 10 MB × 3 files | Without rotation, logs grow until the disk is full |
| User `deploy` in the `docker` group, app folder `/opt/reporter` | CI logs in as `deploy` to run `docker compose`. **Being in the docker group is effectively root on this machine**, so the deploy user's SSH key must be guarded like a root password |

## Things to know

- **Docker and the firewall:** Docker's published ports bypass Ubuntu's `ufw` firewall. What protects the server is Google's cloud firewall (only 22/80/443 open) plus never publishing database ports in `compose.yaml`.
- **Costs:** the e2-micro, 30 GB standard disk and 1 GB/month of outbound traffic are free; the static IP is not. Stopping the VM does **not** stop the IP charge; releasing the address does (`gcloud compute addresses delete reporter-ip --region us-central1`).

## The live site

- **https://reliability-reporter.duckdns.org**: the DuckDNS name points at the static IP (set once by hand in DuckDNS; it never needs updating, because the IP is static).
- **Caddy** (`deploy/Caddyfile`) is the only container with open ports (80/443). It gets and renews the Let's Encrypt certificate itself, redirects HTTP to HTTPS, and forwards requests to the `api` container. Certificates are kept in the `caddy_data` volume.
- **`compose.yaml`** runs five containers on the server:
  - `postgres`;
  - `migrate`, which brings the schema up to date with Alembic and exits;
  - `api`, which starts only after `migrate` succeeds;
  - `worker`, which also waits for `migrate`;
  - `caddy` (added by `compose.prod.yaml`), which starts once the `api` is healthy.

  `api`, `worker` and `migrate` are the same image with different commands.
- **`compose.prod.yaml`** is layered on top of `compose.yaml`:
  - those three services run the CI-built image instead of building;
  - the `api` publishes no port and trusts one proxy hop (Caddy);
  - long-running services restart after a crash or reboot.
- **Only the `worker` receives the API keys** (`backend/.env`): it's the only one that calls Claude or Safe Browsing.

## What's on the server (`/opt/reporter`, owned by `deploy`)

| File | What | How it got there |
|---|---|---|
| `compose.yaml`, `compose.prod.yaml`, `deploy/Caddyfile` | how to run everything | copied by CI on every deploy |
| `.env` | `POSTGRES_PASSWORD` for production: random, generated on the server, different from the local one | created once by hand |
| `backend/.env` | the API keys (`ANTHROPIC_API_KEY`, `GOOGLE_SAFE_BROWSING_API_KEY`), given only to the worker | copied once by hand; mode 600 |

## How a deploy happens (`.github/workflows/ci.yml`)

1. A push to `main` runs the checks (lint, tests, web build).
2. Only if all pass, the **image** job builds the Docker image and publishes it to GitHub Container Registry as `ghcr.io/suhaaniisingh/social-commerce-reliability-reporter`, tagged with the commit ID and `latest`.
3. The **deploy** job SSHes into the server as `deploy`, copies the compose files and Caddy config, pulls the image for that commit, and restarts with `docker compose up -d --wait`: database migrations run first (`migrate`), and `--wait` only returns once the api reports healthy. Only one deploy runs at a time.
4. A **smoke test** checks that the live site answers over HTTPS and that `/api/health` reports the database reachable; if not, the run fails and shows red.

**GitHub secrets used** (repo → Settings → Secrets and variables → Actions):
- `DEPLOY_SSH_KEY`: the private key for the `deploy` user. It exists only in GitHub; its public half is in `/home/deploy/.ssh/authorized_keys`. Anyone with it can run Docker on the server (effectively root), so if it might have leaked: remove that line from `authorized_keys` and make a new key.
- `DEPLOY_KNOWN_HOSTS`: the server's SSH host key, read from the server itself through `gcloud`. CI refuses to connect if the server's identity doesn't match, so it can't be tricked into deploying to an impostor.

## Rolling back

Re-run an older successful run's **deploy** job in the Actions tab, or by hand:

```bash
gcloud compute ssh reporter-vm --zone us-central1-a
sudo -iu deploy
cd /opt/reporter
IMAGE_TAG=<older commit ID> docker compose -f compose.yaml -f compose.prod.yaml up -d
```

## Useful commands on the server (as `deploy`)

```bash
cd /opt/reporter
docker compose -f compose.yaml -f compose.prod.yaml ps          # what's running
docker compose -f compose.yaml -f compose.prod.yaml logs -f api worker   # the app's logs
docker compose -f compose.yaml -f compose.prod.yaml exec postgres psql -U reporter -d reporter   # a database shell
docker stats --no-stream                                        # memory per container
```

## Database backups

- **What:** every night at about 03:30 UTC, the systemd timer `reporter-backup.timer` runs `deploy/backup.sh`.
  1. It dumps the database with `pg_dump -Fc` (Postgres's compressed format).
  2. It checks the dump is readable.
  3. It uploads it to **`gs://social-commerce-reliability-backups/reporter-<time>.dump`**.
- **Retention:** the bucket deletes backups after **14 days** (lifecycle rule).
- **Missed runs:** if the server was off at backup time, the backup runs when it's back (`Persistent=true`).
- **The server can only add backups.** Its service account `reporter-backup` has *Storage Object Creator* on that one bucket and nothing else. The upload uses "create only" (`ifGenerationMatch=0`). Tested: from the server, reading, listing, deleting or overwriting a backup is refused (403 / 412). So someone who took over the server still couldn't destroy them.
- **Check it ran:** on the server, `systemctl list-timers reporter-backup.timer` and `sudo journalctl -u reporter-backup.service -n 20`. From your Mac: `gcloud storage ls -l gs://social-commerce-reliability-backups/`.
- **Back up now:** `sudo systemctl start reporter-backup.service`.

### Restoring

You need your own Google account for this, because the server can't read backups.

1. **Download the backup to your Mac:**
   ```bash
   gcloud storage ls gs://social-commerce-reliability-backups/
   gcloud storage cp gs://social-commerce-reliability-backups/reporter-<time>.dump .
   ```
2. **Copy it to the server:**
   ```bash
   gcloud compute scp reporter-<time>.dump reporter-vm:~ --zone us-central1-a
   ```
3. **Restore it into a scratch database first, and check the counts:**
   ```bash
   cd /opt/reporter && C="sudo docker compose -f compose.yaml -f compose.prod.yaml"
   $C exec -T postgres psql -U reporter -d postgres -c "CREATE DATABASE restore_test"
   $C exec -T postgres pg_restore -U reporter -d restore_test --no-owner < ~/reporter-<time>.dump
   $C exec -T postgres psql -U reporter -d restore_test -c "SELECT count(*) FROM checks"
   ```
4. **To replace the live data:**
   1. Stop the app: `$C stop api worker`.
   2. Restore with `pg_restore --clean --if-exists -d reporter` instead of into `restore_test`.
   3. Start the app again: `$C start api worker`.

The backup → restore round trip was tested on 2026-12-01: the restored copy had the same row counts in all four tables and the same migration version as the original.
