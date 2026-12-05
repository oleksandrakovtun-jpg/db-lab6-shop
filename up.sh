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

# Отримуємо Default VPC та підмережу
VPC_ID="$(aws ec2 describe-vpcs --filters Name=is-default,Values=true --query 'Vpcs[0].VpcId' --output text --region "$REGION")"
SUBNET_1="$(aws ec2 describe-subnets --filters Name=vpc-id,Values="$VPC_ID" --query 'Subnets[0].SubnetId' --output text --region "$REGION")"

# Створюємо S3-бакет для чеків (receipts/) та резервних копій
aws s3 mb "s3://${BUCKET_NAME}" --region "$REGION"

# Створюємо або отримуємо Security Groups згідно з вимогами безпеки
SHOP_SG="$(aws ec2 create-security-group --group-name lab6-shop-sg --description "Shop public 8080 and SSH" --vpc-id "$VPC_ID" --query 'GroupId' --output text --region "$REGION" 2>/dev/null || aws ec2 describe-security-groups --group-names lab6-shop-sg --query 'SecurityGroups[0].GroupId' --output text --region "$REGION")"
WORKERS_SG="$(aws ec2 create-security-group --group-name lab6-workers-sg --description "Warehouse 8081 and Bank 8082 from Shop SG" --vpc-id "$VPC_ID" --query 'GroupId' --output text --region "$REGION" 2>/dev/null || aws ec2 describe-security-groups --group-names lab6-workers-sg --query 'SecurityGroups[0].GroupId' --output text --region "$REGION")"
RDS_SG="$(aws ec2 create-security-group --group-name lab6-rds-sg --description "MySQL 3306 from Shop and Workers SG" --vpc-id "$VPC_ID" --query 'GroupId' --output text --region "$REGION" 2>/dev/null || aws ec2 describe-security-groups --group-names lab6-rds-sg --query 'SecurityGroups[0].GroupId' --output text --region "$REGION")"

aws ec2 authorize-security-group-ingress --group-id "$SHOP_SG" --protocol tcp --port 22 --cidr "$MY_IP" --region "$REGION" 2>/dev/null || true
aws ec2 authorize-security-group-ingress --group-id "$SHOP_SG" --protocol tcp --port 8080 --cidr 0.0.0.0/0 --region "$REGION" 2>/dev/null || true

aws ec2 authorize-security-group-ingress --group-id "$WORKERS_SG" --protocol tcp --port 22 --cidr "$MY_IP" --region "$REGION" 2>/dev/null || true
aws ec2 authorize-security-group-ingress --group-id "$WORKERS_SG" --protocol tcp --port 8081 --source-group "$SHOP_SG" --region "$REGION" 2>/dev/null || true
aws ec2 authorize-security-group-ingress --group-id "$WORKERS_SG" --protocol tcp --port 8082 --source-group "$SHOP_SG" --region "$REGION" 2>/dev/null || true

aws ec2 authorize-security-group-ingress --group-id "$RDS_SG" --protocol tcp --port 3306 --source-group "$SHOP_SG" --region "$REGION" 2>/dev/null || true
aws ec2 authorize-security-group-ingress --group-id "$RDS_SG" --protocol tcp --port 3306 --source-group "$WORKERS_SG" --region "$REGION" 2>/dev/null || true

# Створюємо RDS MySQL (Single-AZ, db.t3.micro), якщо ще не створений
if ! aws rds describe-db-instances --db-instance-identifier "$DB_ID" --region "$REGION" >/dev/null 2>&1; then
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
fi

echo "Очікуємо переходу RDS у статус available..."
aws rds wait db-instance-available --db-instance-identifier "$DB_ID" --region "$REGION"
DB_HOST="$(aws rds describe-db-instances --db-instance-identifier "$DB_ID" --query 'DBInstances[0].Endpoint.Address' --output text --region "$REGION")"

# Отримуємо актуальний AMI Amazon Linux 2023 (x86_64)
AMI_ID="$(aws ec2 describe-images --owners amazon --filters "Name=name,Values=al2023-ami-2023.*-x86_64" "Name=state,Values=available" --query 'sort_by(Images, &CreationDate)[-1].ImageId' --output text --region "$REGION")"

# User-data для Складу (порт 8081)
cat << WH_EOF > /tmp/ud_warehouse.sh
#!/bin/bash
set -euxo pipefail
dnf update -y
dnf install -y git python3-pip
git clone "$REPO_URL" /opt/lab6
pip3 install -r /opt/lab6/warehouse/requirements.txt

cat << ENV_WH > /etc/warehouse.env
DB_HOST=$DB_HOST
DB_USER=admin
DB_PASS=$DB_PASS
DB_NAME=warehouse
NAIVE_MODE=0
ENV_WH

cat << SVC_WH > /etc/systemd/system/warehouse.service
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
SVC_WH

systemctl daemon-reload
systemctl enable --now warehouse
WH_EOF

# User-data для Банку (порт 8082)
cat << BK_EOF > /tmp/ud_bank.sh
#!/bin/bash
set -euxo pipefail
dnf update -y
dnf install -y git python3-pip
git clone "$REPO_URL" /opt/lab6
pip3 install -r /opt/lab6/bank/requirements.txt

cat << ENV_BK > /etc/bank.env
DB_HOST=$DB_HOST
DB_USER=admin
DB_PASS=$DB_PASS
DB_NAME=bank
ENV_BK

cat << SVC_BK > /etc/systemd/system/bank.service
[Unit]
Description=Bank Service
After=network.target

[Service]
EnvironmentFile=/etc/bank.env
WorkingDirectory=/opt/lab6/bank
ExecStart=/usr/local/bin/uvicorn main:app --host 0.0.0.0 --port 8082
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
SVC_BK

systemctl daemon-reload
systemctl enable --now bank
BK_EOF

# Запускаємо EC2 для Складу та Банку
WH_ID="$(aws ec2 run-instances --image-id "$AMI_ID" --instance-type t3.micro --key-name "$KEY_NAME" --security-group-ids "$WORKERS_SG" --subnet-id "$SUBNET_1" --iam-instance-profile Name=LabInstanceProfile --user-data file:///tmp/ud_warehouse.sh --tag-specifications 'ResourceType=instance,Tags=[{Key=Name,Value=lab6-warehouse}]' --query 'Instances[0].InstanceId' --output text --region "$REGION")"
BK_ID="$(aws ec2 run-instances --image-id "$AMI_ID" --instance-type t3.micro --key-name "$KEY_NAME" --security-group-ids "$WORKERS_SG" --subnet-id "$SUBNET_1" --iam-instance-profile Name=LabInstanceProfile --user-data file:///tmp/ud_bank.sh --tag-specifications 'ResourceType=instance,Tags=[{Key=Name,Value=lab6-bank}]' --query 'Instances[0].InstanceId' --output text --region "$REGION")"

aws ec2 wait instance-running --instance-ids "$WH_ID" "$BK_ID" --region "$REGION"
WH_IP="$(aws ec2 describe-instances --instance-ids "$WH_ID" --query 'Reservations[0].Instances[0].PrivateIpAddress' --output text --region "$REGION")"
BK_IP="$(aws ec2 describe-instances --instance-ids "$BK_ID" --query 'Reservations[0].Instances[0].PrivateIpAddress' --output text --region "$REGION")"

# User-data для Магазину (порт 8080, координатор 2PC та чеки в S3)
cat << SHOP_EOF > /tmp/ud_shop.sh
#!/bin/bash
set -euxo pipefail
dnf update -y
dnf install -y git python3-pip
git clone "$REPO_URL" /opt/lab6
pip3 install -r /opt/lab6/shop/requirements.txt

cat << ENV_SHOP > /etc/shop.env
DB_HOST=$DB_HOST
DB_USER=admin
DB_PASS=$DB_PASS
DB_NAME=shop
WAREHOUSE_URL=http://${WH_IP}:8081
BANK_URL=http://${BK_IP}:8082
S3_BUCKET=$BUCKET_NAME
AWS_REGION=$REGION
USE_2PC=1
DECISION_DELAY=0
ENV_SHOP

cat << SVC_SHOP > /etc/systemd/system/shop.service
[Unit]
Description=Shop Service
After=network.target

[Service]
EnvironmentFile=/etc/shop.env
WorkingDirectory=/opt/lab6/shop
ExecStart=/usr/local/bin/uvicorn main:app --host 0.0.0.0 --port 8080
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
SVC_SHOP

systemctl daemon-reload
systemctl enable --now shop
SHOP_EOF

SHOP_ID="$(aws ec2 run-instances --image-id "$AMI_ID" --instance-type t3.micro --key-name "$KEY_NAME" --security-group-ids "$SHOP_SG" --subnet-id "$SUBNET_1" --iam-instance-profile Name=LabInstanceProfile --user-data file:///tmp/ud_shop.sh --tag-specifications 'ResourceType=instance,Tags=[{Key=Name,Value=lab6-shop}]' --query 'Instances[0].InstanceId' --output text --region "$REGION")"
aws ec2 wait instance-running --instance-ids "$SHOP_ID" --region "$REGION"
SHOP_PUBLIC_IP="$(aws ec2 describe-instances --instance-ids "$SHOP_ID" --query 'Reservations[0].Instances[0].PublicIpAddress' --output text --region "$REGION")"

cat << ENV_OUT > ~/.lab6_env
REGION=$REGION
DB_ID=$DB_ID
DB_HOST=$DB_HOST
DB_PASS=$DB_PASS
BUCKET_NAME=$BUCKET_NAME
SHOP_SG=$SHOP_SG
WORKERS_SG=$WORKERS_SG
RDS_SG=$RDS_SG
SHOP_ID=$SHOP_ID
WH_ID=$WH_ID
BK_ID=$BK_ID
SHOP_PUBLIC_IP=$SHOP_PUBLIC_IP
WH_IP=$WH_IP
BK_IP=$BK_IP
ENV_OUT

echo "=========================================="
echo "Розгортання завершено!"
echo "SHOP URL: http://${SHOP_PUBLIC_IP}:8080"
echo "S3 BUCKET: s3://${BUCKET_NAME}"
echo "RDS HOST: ${DB_HOST}"
echo "=========================================="
