#!/usr/bin/env bash
set -euo pipefail

# Регіон та ключові параметри розгортання
REGION="us-east-1"
KEY_NAME="lab6-key"
DB_PASS="Lab6Pass123!"
DB_ID="lab6-mysql-db"
REPO_URL="https://github.com/oleksandrakovtun-jpg/db-lab6-shop.git"

# Визначаємо поточний IP для обмеження SSH (порт 22)
MY_IP="$(curl -s https://checkip.amazonaws.com)/32"
ACCOUNT_ID="$(aws sts get-caller-identity --query 'Account' --output text)"
BUCKET_NAME="lab6-shop-${ACCOUNT_ID}-$(date +%s)"

# Отримуємо Default VPC та підмережі
VPC_ID="$(aws ec2 describe-vpcs --filters Name=is-default,Values=true --query 'Vpcs[0].VpcId' --output text --region "$REGION")"
SUBNETS_JSON="$(aws ec2 describe-subnets --filters Name=vpc-id,Values="$VPC_ID" --query 'Subnets[*].SubnetId' --output json --region "$REGION")"
SUBNET_1="$(echo "$SUBNETS_JSON" | python3 -c 'import sys, json; s=json.load(sys.stdin); print(s[0])')"

# Створюємо S3-бакет для чеків (receipts/) та резервних копій
aws s3 mb "s3://${BUCKET_NAME}" --region "$REGION"

# Створюємо Security Groups згідно з вимогами безпеки
SHOP_SG="$(aws ec2 create-security-group --group-name lab6-shop-sg --description "Shop public 8080 and SSH" --vpc-id "$VPC_ID" --query 'GroupId' --output text --region "$REGION")"
WORKERS_SG="$(aws ec2 create-security-group --group-name lab6-workers-sg --description "Warehouse 8081 and Bank 8082 from Shop SG" --vpc-id "$VPC_ID" --query 'GroupId' --output text --region "$REGION")"
RDS_SG="$(aws ec2 create-security-group --group-name lab6-rds-sg --description "MySQL 3306 from Shop and Workers SG" --vpc-id "$VPC_ID" --query 'GroupId' --output text --region "$REGION")"

aws ec2 authorize-security-group-ingress --group-id "$SHOP_SG" --protocol tcp --port 22 --cidr "$MY_IP" --region "$REGION"
aws ec2 authorize-security-group-ingress --group-id "$SHOP_SG" --protocol tcp --port 8080 --cidr 0.0.0.0/0 --region "$REGION"

aws ec2 authorize-security-group-ingress --group-id "$WORKERS_SG" --protocol tcp --port 22 --cidr "$MY_IP" --region "$REGION"
aws ec2 authorize-security-group-ingress --group-id "$WORKERS_SG" --protocol tcp --port 8081 --source-group "$SHOP_SG" --region "$REGION"
aws ec2 authorize-security-group-ingress --group-id "$WORKERS_SG" --protocol tcp --port 8082 --source-group "$SHOP_SG" --region "$REGION"

aws ec2 authorize-security-group-ingress --group-id "$RDS_SG" --protocol tcp --port 3306 --source-group "$SHOP_SG" --region "$REGION"
aws ec2 authorize-security-group-ingress --group-id "$RDS_SG" --protocol tcp --port 3306 --source-group "$WORKERS_SG" --region "$REGION"

# Створюємо екземпляр Amazon RDS MySQL (Single-AZ, db.t3.micro)
aws rds create-db-instance \
  --db-instance-identifier "$DB_ID" \
  --db-instance-class db.t3.micro \
  --engine mysql \
  --master-username admin \
  --master-user-password "$DB_PASS" \
  --db-name shop \
  --allocated-storage 20 \
  --no-multi-az \
  --publicly-accessible \
  --vpc-security-group-ids "$RDS_SG" \
  --region "$REGION" >/dev/null

echo "Очікуємо переходу RDS у статус available..."
aws rds wait db-instance-available --db-instance-identifier "$DB_ID" --region "$REGION"
DB_HOST="$(aws rds describe-db-instances --db-instance-identifier "$DB_ID" --query 'DBInstances[0].Endpoint.Address' --output text --region "$REGION")"

# Отримуємо актуальний AMI Amazon Linux 2023 (x86_64)
AMI_ID="$(aws ec2 describe-images --owners amazon --filters "Name=name,Values=al2023-ami-2023.*-x86_64" "Name=state,Values=available" --query 'sort_by(Images, &CreationDate)[-1].ImageId' --output text --region "$REGION")"

# User-data для Складу (порт 8081)
cat << EOF > /tmp/ud_warehouse.sh
#!/bin/bash
set -euxo pipefail
dnf update -y
dnf install -y git python3-pip
git clone "$REPO_URL" /opt/lab6
pip3 install -r /opt/lab6/warehouse/requirements.txt

cat << 'ENVEOF' > /etc/warehouse.env
DB_HOST=$DB_HOST
DB_USER=admin
DB_PASS=$DB_PASS
DB_NAME=warehouse
NAIVE_MODE=0
ENVEOF

cat << 'SVC' > /etc/systemd/system/warehouse.service
[Unit]
Description=Warehouse Service
After=network.target

[Service]
EnvironmentFile=/etc/warehouse.env
WorkingDirectory=/opt/lab6/warehouse
ExecStart=/usr/local/bin/uvicorn main:app --host 0.0.0.0 --port 8081
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
SVC

systemctl daemon-reload
systemctl enable --now warehouse
