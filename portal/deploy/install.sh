#!/usr/bin/env bash
# Installs / updates the KVM portal service on this node (the controller).
# Expects the portal files in ~/kvm-portal/{backend,frontend,node}. Needs sudo.
set -euo pipefail

APP="$HOME/kvm-portal"
PORT="${PORTAL_PORT:-8080}"

sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
    python3-libvirt python3-fastapi python3-uvicorn python3-websockets novnc spice-html5 sshpass >/dev/null

# Key the portal uses to reach additional nodes over SSH.
if [ ! -f "$HOME/.ssh/id_ed25519" ]; then
    mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh"
    ssh-keygen -q -t ed25519 -N "" -C kvm-portal -f "$HOME/.ssh/id_ed25519"
fi

find "$APP" -name '*.sh' -exec sed -i 's/\r$//' {} +

sudo tee /etc/systemd/system/kvm-portal.service >/dev/null <<EOF
[Unit]
Description=KVM Portal
After=network-online.target libvirtd.service
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$APP/backend
ExecStart=/usr/bin/python3 -m uvicorn app:app --host 0.0.0.0 --port $PORT
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable -q kvm-portal
sudo systemctl restart kvm-portal

for _ in $(seq 1 15); do
    if curl -fsS "http://127.0.0.1:$PORT/api/auth/status" >/dev/null 2>&1; then
        echo "Portal is running on port $PORT."
        exit 0
    fi
    sleep 1
done
echo "Portal did not start. Last log lines:" >&2
sudo journalctl -u kvm-portal -n 30 --no-pager >&2
exit 1
