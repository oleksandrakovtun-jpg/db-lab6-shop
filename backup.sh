#!/usr/bin/env bash
set -euo pipefail

source ~/.lab6_env
dnf install -y mariadb105 >/dev/null 2>&1 || true

DUMP_FILE="/tmp/lab6_backup_$(date +%Y%m%d_%H%M%S).sql"
mysqldump -h "$DB_HOST" -u admin -p"$DB_PASS" --databases shop warehouse bank > "$DUMP_FILE"
aws s3 cp "$DUMP_FILE" "s3://${BUCKET_NAME}/backups/$(basename "$DUMP_FILE")" --region "$REGION"
rm -f "$DUMP_FILE"
echo "Резервну копію завантажено в s3://${BUCKET_NAME}/backups/"
