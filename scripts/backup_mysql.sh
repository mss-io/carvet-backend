#!/usr/bin/env bash
# Nightly dump of the carvet database. Run on the MySQL CT (or wherever backups run).
# Credentials come from ~/.my.cnf ([client] user, password), never from arguments.
# Usage: scripts/backup_mysql.sh [backup_dir]   (default: /var/backups/carvet)
set -euo pipefail

BACKUP_DIR="${1:-/var/backups/carvet}"
KEEP_DAYS=14

mkdir -p "$BACKUP_DIR"
umask 077
OUT="$BACKUP_DIR/carvet-$(date +%F).sql.gz"
TMP="$OUT.tmp"
trap 'rm -f "$TMP"' ERR

mysqldump --single-transaction --no-tablespaces carvet | gzip > "$TMP"
mv "$TMP" "$OUT"

find "$BACKUP_DIR" -maxdepth 1 -name 'carvet-*.sql.gz' -type f -mtime +"$KEEP_DAYS" -delete
echo "backup written: $OUT"
