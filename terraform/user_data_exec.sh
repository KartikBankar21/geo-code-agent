#!/bin/bash
set -euxo pipefail

apt-get update -y
apt-get install -y docker.io git python3-pip python3-venv

systemctl enable docker
systemctl start docker

cd /opt
git clone -b "${repo_branch}" "${repo_url}" geo-code-agent
cd /opt/geo-code-agent

mkdir -p data/raw data/sandbox_projects

# Build the isolated GeoPandas/Shapely/Rasterio sandbox image
docker build -t geo-agent-sandbox:dev -f packages/execution/Dockerfile.sandbox .

# Lightweight venv for the Tier 3 pool manager API (pinned OTel + requests instrumentation)
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install \
  fastapi \
  "uvicorn[standard]" \
  python-multipart \
  boto3 \
  pydantic \
  "opentelemetry-api>=1.28.0,<1.46.0" \
  "opentelemetry-sdk>=1.28.0,<1.46.0" \
  "opentelemetry-exporter-otlp-proto-http>=1.28.0,<1.46.0" \
  "opentelemetry-instrumentation-fastapi>=0.49b0,<0.67b0" \
  "opentelemetry-instrumentation-requests>=0.49b0,<0.67b0" \
  "opentelemetry-instrumentation-logging>=0.49b0,<0.67b0"

cat <<EOF > /opt/geo-code-agent/.env
DEPLOYMENT_ENV=production
EXECUTOR_SHARED_SECRET=${executor_secret}
S3_ARTIFACTS_BUCKET=${s3_bucket}
AWS_REGION=${aws_region}
SANDBOX_POOL_SIZE=2
SANDBOX_MEMORY_LIMIT=1g
SANDBOX_IDLE_TTL_SECONDS=900
OTEL_EXPORTER_OTLP_ENDPOINT=${otel_endpoint}
OTEL_EXPORTER_OTLP_HEADERS=${otel_headers}
EOF
chmod 600 /opt/geo-code-agent/.env

cat <<EOF > /etc/systemd/system/geo-executor.service
[Unit]
Description=Geo Agent Tier 3 Sandbox Pool Executor
After=network.target docker.service
Requires=docker.service

[Service]
Type=simple
WorkingDirectory=/opt/geo-code-agent
EnvironmentFile=/opt/geo-code-agent/.env
ExecStart=/opt/geo-code-agent/.venv/bin/uvicorn apps.executor_service.main:app --host 0.0.0.0 --port 8001
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable geo-executor
systemctl start geo-executor
