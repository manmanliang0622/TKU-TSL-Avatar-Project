#!/bin/bash
# 在 Amazon Linux 2023 上安裝譯手通（網頁＋API＋Knee42 辨識），裝好後做成 AMI 給 Auto Scaling 用。
# 用法：setup_ec2.sh <CLIP_BUCKET> <DB_HOST> <DB_SECRET_ARN>
set -euxo pipefail
BRANCH=feat/aws-learner-lab
dnf install -y git python3.12 python3.12-pip mesa-libGL openssl
id signbridge || useradd --system --create-home --home-dir /opt/signbridge signbridge
chmod 755 /opt/signbridge
cd /opt/signbridge
git clone --depth 1 -b $BRANCH https://github.com/manmanliang0622/TKU-TSL-Avatar-Project.git site
git clone --depth 1 https://github.com/Mikullee/Sign-Language-Recognition-Gemma.git knee42
cp site/aws/auto_trigger.json knee42/configs/auto_trigger_aws.json

python3.12 -m venv api-venv
api-venv/bin/pip install --no-cache-dir -r site/aws/requirements.txt
python3.12 -m venv knee42-venv
knee42-venv/bin/pip install --no-cache-dir torch==2.13.0 --index-url https://download.pytorch.org/whl/cpu
knee42-venv/bin/pip install --no-cache-dir -r knee42/requirements-transformer.txt
python3.12 site/aws/build_lexicon.py

# 只放位址與 ARN；資料庫密碼由程式執行時向 Secrets Manager 取得，不落地
cat > /etc/signbridge.env <<ENV
CLIP_BUCKET=$1
DB_HOST=$2
DB_SECRET_ARN=$3
DEPLOY_KIND=EC2 Auto Scaling
ENV
cat > /etc/systemd/system/signbridge-api.service <<'UNIT'
[Unit]
Description=SignBridge web and API
After=network-online.target
Wants=network-online.target
[Service]
User=signbridge
EnvironmentFile=/etc/signbridge.env
WorkingDirectory=/opt/signbridge/site/aws
ExecStart=/opt/signbridge/api-venv/bin/uvicorn app:app --host 0.0.0.0 --port 8080 --proxy-headers
Restart=always
[Install]
WantedBy=multi-user.target
UNIT
cat > /etc/systemd/system/signbridge-knee42.service <<'UNIT'
[Unit]
Description=Knee42 sign recognition (loopback only)
[Service]
User=signbridge
WorkingDirectory=/opt/signbridge/knee42
ExecStart=/opt/signbridge/knee42-venv/bin/python -m webservice.server --host 127.0.0.1 --port 8642 --trigger-config configs/auto_trigger_aws.json
Restart=always
[Install]
WantedBy=multi-user.target
UNIT
chown -R signbridge:signbridge /opt/signbridge
set -a; . <(sed 's/=\(.*\)/="\1"/' /etc/signbridge.env); set +a
runuser -u signbridge --preserve-environment -- /opt/signbridge/api-venv/bin/python site/aws/app.py
systemctl daemon-reload
systemctl enable --now signbridge-api signbridge-knee42
echo SETUP-COMPLETE
