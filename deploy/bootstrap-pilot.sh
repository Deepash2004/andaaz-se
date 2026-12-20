#!/usr/bin/env bash
set -euo pipefail

origin=${1:?Require the HTTPS origin from the stack}
issuer=${2:?Require the Cognito issuer from the stack}
pool=${3:?Require the Cognito pool ID}
client=${4:?Require the Cognito app client ID}
host=${origin#https://}
if [[ ! $host =~ ^[a-zA-Z0-9.-]+$ || $origin != "https://$host" ]]; then
    echo 'Expected a single HTTPS hostname or IPv4 address' >&2
    exit 2
fi

cd /opt/andaaz-se
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq ca-certificates cmake curl ffmpeg g++ git nginx python3.12-venv
for account in andaaz andaaz-auth; do
    id "$account" >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin "$account"
done

temp_dir=$(mktemp -d)
trap 'rm -rf "$temp_dir"' EXIT
python3.12 -m venv /opt/andaaz-runtime
/opt/andaaz-runtime/bin/python -m pip install -q uv==0.11.32 certbot==5.4.0
/opt/andaaz-runtime/bin/uv sync --locked --python /usr/bin/python3.12

git clone --quiet --depth 1 --branch v1.9.4 https://github.com/ggml-org/whisper.cpp.git "$temp_dir/whisper.cpp"
cmake -S "$temp_dir/whisper.cpp" -B "$temp_dir/whisper-build" -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF
cmake --build "$temp_dir/whisper-build" --target whisper-cli --parallel 2
install -m 0755 "$temp_dir/whisper-build/bin/whisper-cli" /usr/local/bin/whisper-cli
install -d -m 0755 /opt/andaaz-se-models
curl -fsSL --retry 2 -o /opt/andaaz-se-models/ggml-base.bin \
    https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.bin

(
    cd "$temp_dir"
    node_archive=node-v22.19.0-linux-x64.tar.xz
    curl -fsSLO "https://nodejs.org/dist/v22.19.0/$node_archive"
    curl -fsSL https://nodejs.org/dist/v22.19.0/SHASUMS256.txt | grep -F "  $node_archive" | sha256sum -c -
    tar -xf "$node_archive"
    oauth_archive=oauth2-proxy-v7.15.6.linux-amd64.tar.gz
    oauth_release=https://github.com/oauth2-proxy/oauth2-proxy/releases/download/v7.15.6
    curl -fsSLO "$oauth_release/$oauth_archive"
    curl -fsSL "$oauth_release/$oauth_archive-sha256sum.txt" | sha256sum -c -
    tar -xf "$oauth_archive"
    install -m 0755 oauth2-proxy-v7.15.6.linux-amd64/oauth2-proxy /usr/local/bin/oauth2-proxy
)
export PATH="$temp_dir/node-v22.19.0-linux-x64/bin:$PATH"
npm --prefix frontend ci --no-audit --no-fund
npm --prefix frontend run build

systemctl stop nginx
certbot_args=(certonly --standalone --non-interactive --agree-tos --register-unsafely-without-email)
if [[ $host =~ ^[0-9.]+$ ]]; then
    certbot_args+=(--preferred-profile shortlived --ip-address "$host")
else
    certbot_args+=(-d "$host")
fi
/opt/andaaz-runtime/bin/certbot "${certbot_args[@]}"

install -d -m 0750 /etc/andaaz-se
install -d -m 0750 -o root -g andaaz-auth /etc/andaaz-se/oauth2
.venv/bin/python - "$origin" "$issuer" "$pool" "$client" <<'PY'
import os
from pathlib import Path
import secrets
import sys

import boto3

origin, issuer, pool, client_id = sys.argv[1:]
os.umask(0o077)
settings = Path("/etc/andaaz-se")
oidc = settings / "oauth2"
client = boto3.client("cognito-idp", region_name="ap-south-1").describe_user_pool_client(
    UserPoolId=pool, ClientId=client_id,
)["UserPoolClient"]
(oidc / "client-secret").write_text(client["ClientSecret"])
(oidc / "cookie-secret").write_bytes(secrets.token_bytes(32))
(oidc / "proxy.cfg").write_text(f'''provider = "oidc"
oidc_issuer_url = "{issuer}"
redirect_url = "{origin}/oauth2/callback"
client_id = "{client_id}"
client_secret_file = "{oidc}/client-secret"
cookie_secret_file = "{oidc}/cookie-secret"
scope = "openid email profile"
email_domains = ["*"]
http_address = "127.0.0.1:4180"
upstreams = ["static://200"]
reverse_proxy = true
set_xauthrequest = true
code_challenge_method = "S256"
insecure_oidc_skip_nonce = false
cookie_secure = true
cookie_httponly = true
cookie_samesite = "lax"
cookie_expire = "1h"
request_logging = false
''')
proxy_token = secrets.token_urlsafe(32)
(settings / "worker.env").write_text(f"ANDAAZ_PUBLIC_ORIGIN={origin}\nANDAAZ_PROXY_TOKEN={proxy_token}\n")
Path("/etc/nginx/andaaz-proxy-token.conf").write_text(f'proxy_set_header X-Andaaz-Proxy-Token "{proxy_token}";\n')
PY
chgrp andaaz-auth /etc/andaaz-se /etc/andaaz-se/oauth2/*
chmod 0640 /etc/andaaz-se/oauth2/*
sed "s/HOSTNAME/$host/g" deploy/nginx-pilot.conf.example > /etc/nginx/sites-available/andaaz-se
rm -f /etc/nginx/sites-enabled/default
ln -sfn /etc/nginx/sites-available/andaaz-se /etc/nginx/sites-enabled/andaaz-se

install -m 0644 deploy/andaaz-worker.service /etc/systemd/system/andaaz-worker.service
cat > /etc/systemd/system/andaaz-auth.service <<'EOF'
[Unit]
Description=Invite-only authentication for Andaaz Se
After=network-online.target
Wants=network-online.target

[Service]
User=andaaz-auth
Group=andaaz-auth
ExecStart=/usr/local/bin/oauth2-proxy --trusted-proxy-ip=127.0.0.1/32 --config=/etc/andaaz-se/oauth2/proxy.cfg
PrivateTmp=true
ProtectHome=true
ProtectSystem=strict
NoNewPrivileges=true
Restart=on-failure

[Install]
WantedBy=multi-user.target
EOF
nginx -t
systemctl daemon-reload
systemctl enable --now andaaz-worker andaaz-auth nginx
systemctl is-active andaaz-worker andaaz-auth nginx
