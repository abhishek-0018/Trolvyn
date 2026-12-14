#!/usr/bin/env bash
set -euo pipefail

dnf install -y nginx python3.13 python3.13-pip amazon-cloudwatch-agent
id trolvyn >/dev/null 2>&1 || useradd --system --no-create-home trolvyn
python3.13 -m venv /opt/trolvyn/venv
/opt/trolvyn/venv/bin/pip install --disable-pip-version-check -r /opt/trolvyn/backend/requirements.txt -r /opt/trolvyn/ml/requirements.lock.txt
install -d -m 0755 /var/log/trolvyn
install -m 0644 /opt/trolvyn/infra/trolvyn.service /etc/systemd/system/trolvyn.service
# The runtime fetches its bearer token independently.
source /etc/trolvyn/settings
export AWS_DEFAULT_REGION
origin_secret=$(aws secretsmanager get-secret-value --secret-id "$TROLVYN_ORIGIN_SECRET_ARN" --query SecretString --output text)
[[ "$origin_secret" =~ ^[a-zA-Z0-9]{48}$ ]]
install -m 0600 /dev/null /etc/nginx/trolvyn-origin-secret.conf
# The anchored pattern keeps the long secret out of Nginx's static map hash.
printf 'map $http_x_trolvyn_origin $trolvyn_origin_allowed { default 0; "~^%s$" 1; }\n' \
    "$origin_secret" > /etc/nginx/trolvyn-origin-secret.conf
install -m 0644 /opt/trolvyn/infra/nginx.conf /etc/nginx/nginx.conf
cat > /opt/aws/amazon-cloudwatch-agent/etc/trolvyn.json <<AGENT
{
  "agent": { "region": "$AWS_DEFAULT_REGION" },
  "logs": { "logs_collected": { "files": { "collect_list": [
    { "file_path": "/var/log/trolvyn/backend.log", "log_group_name": "$TROLVYN_LOG_GROUP", "log_stream_name": "{instance_id}/backend" },
    { "file_path": "/var/log/nginx/trolvyn-access.log", "log_group_name": "$TROLVYN_LOG_GROUP", "log_stream_name": "{instance_id}/nginx" }
  ] } } }
}
AGENT
systemctl daemon-reload
nginx -t -e stderr
if ! systemctl enable --now trolvyn nginx; then
    journalctl --boot --unit trolvyn --unit nginx --lines 60 --no-pager
    exit 1
fi
printf 'header = "X-Trolvyn-Origin: %s"\n' "$origin_secret" | \
    curl --config - --fail --retry 12 --retry-connrefused --retry-delay 2 http://127.0.0.1:8080/health
/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl \
  -a fetch-config -m ec2 -s -c file:/opt/aws/amazon-cloudwatch-agent/etc/trolvyn.json
