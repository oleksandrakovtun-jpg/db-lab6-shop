#!/usr/bin/env bash
set -euo pipefail

[ -f ~/.lab6_env ] || { echo "Файл ~/.lab6_env не знайдено"; exit 1; }
source ~/.lab6_env

aws ec2 terminate-instances --instance-ids "$SHOP_ID" "$WH_ID" "$BK_ID" --region "$REGION" >/dev/null || true
aws ec2 wait instance-terminated --instance-ids "$SHOP_ID" "$WH_ID" "$BK_ID" --region "$REGION" 2>/dev/null || true

aws rds delete-db-instance --db-instance-identifier "$DB_ID" --skip-final-snapshot --region "$REGION" >/dev/null || true
aws rds wait db-instance-deleted --db-instance-identifier "$DB_ID" --region "$REGION" 2>/dev/null || true

aws s3 rb "s3://${BUCKET_NAME}" --force --region "$REGION" 2>/dev/null || true

aws ec2 delete-security-group --group-id "$SHOP_SG" --region "$REGION" 2>/dev/null || true
aws ec2 delete-security-group --group-id "$WORKERS_SG" --region "$REGION" 2>/dev/null || true
aws ec2 delete-security-group --group-id "$RDS_SG" --region "$REGION" 2>/dev/null || true

rm -f ~/.lab6_env
echo "Усі ресурси видалено."
