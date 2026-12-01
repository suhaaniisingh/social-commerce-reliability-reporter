#!/usr/bin/env bash
# Nightly database backup (DECISIONS 2026-12-01, D9). Run by the systemd timer
# `reporter-backup.timer` on the server; see docs/DEPLOY.md for restoring.
#
#   pg_dump (custom format, compressed) ──► gs://social-commerce-reliability-backups/reporter-<time>.dump
#
# The VM's service account may only ADD files to that bucket: it can't read, replace
# or delete backups, so even someone who took over the server couldn't destroy them.
# The bucket deletes backups after 14 days.
set -euo pipefail

BUCKET="${BACKUP_BUCKET:-social-commerce-reliability-backups}"
cd /opt/reporter
compose() { docker compose -f compose.yaml -f compose.prod.yaml "$@"; }

stamp=$(date -u +%Y%m%d-%H%M%SZ)
file=$(mktemp "/tmp/reporter-$stamp-XXXX.dump")
trap 'rm -f "$file"' EXIT

# -Fc: Postgres's own compressed format; restore with pg_restore (it can restore single tables too).
compose exec -T postgres pg_dump -U reporter -d reporter -Fc > "$file"
# A dump that pg_restore can't list is broken: fail now instead of uploading it.
compose exec -T postgres pg_restore --list < "$file" > /dev/null

# Upload with Cloud Storage's JSON API directly. (`gcloud storage cp` first *reads* the
# destination to see if it exists, which this write-only account isn't allowed to do.)
# ifGenerationMatch=0 means "create only": it can never overwrite an existing backup.
token=$(curl -fsS -H "Metadata-Flavor: Google" \
  http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])')
name="reporter-$stamp.dump"
curl -fsS -o /dev/null -X POST \
  -H "Authorization: Bearer $token" -H "Content-Type: application/octet-stream" \
  --data-binary @"$file" \
  "https://storage.googleapis.com/upload/storage/v1/b/$BUCKET/o?uploadType=media&name=$name&ifGenerationMatch=0"
echo "backup ok: $name ($(stat -c %s "$file") bytes)"
