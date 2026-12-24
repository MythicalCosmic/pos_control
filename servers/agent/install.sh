#!/usr/bin/env bash
# Alpha POS server agent installer, served by the control center:
#   curl -fsSL @@CONTROL_URL@@/api/agent/install.sh | sudo bash -s -- <one-time token>
# Installs one systemd service (alpha-pos-agent) that polls the control center
# over HTTPS and runs only the jobs in alpha_pos_agent.py. Safe to run again:
# it replaces the agent and its credentials.
set -euo pipefail

TOKEN="${1:-}"
CONTROL_URL="@@CONTROL_URL@@"
AGENT_SHA256="@@AGENT_SHA256@@"
DIR=/opt/alpha-pos-agent

if [ -z "$TOKEN" ]; then
    echo "Usage: curl -fsSL $CONTROL_URL/api/agent/install.sh | sudo bash -s -- <token>" >&2
    exit 2
fi
if [ "$(id -u)" != "0" ]; then
    echo "Please run as root (put sudo in front of bash)." >&2
    exit 1
fi
if ! command -v python3 >/dev/null 2>&1; then
    echo "python3 is needed first: apt-get install -y python3" >&2
    exit 1
fi
if ! command -v docker >/dev/null 2>&1; then
    echo "Note: Docker is not installed yet. Cloud stacks need Docker with the compose plugin." >&2
fi

install -d -m 700 "$DIR" /etc/alpha-pos-agent
curl -fsSL "$CONTROL_URL/api/agent/agent.py" -o "$DIR/alpha_pos_agent.py.new"
echo "$AGENT_SHA256  $DIR/alpha_pos_agent.py.new" | sha256sum -c --quiet -
mv "$DIR/alpha_pos_agent.py.new" "$DIR/alpha_pos_agent.py"
chmod 700 "$DIR/alpha_pos_agent.py"

python3 "$DIR/alpha_pos_agent.py" enroll --control-url "$CONTROL_URL" --token "$TOKEN"

cat > /etc/systemd/system/alpha-pos-agent.service <<UNIT
[Unit]
Description=Alpha POS server agent (control center jobs)
After=network-online.target docker.service
Wants=network-online.target

[Service]
ExecStart=/usr/bin/env python3 $DIR/alpha_pos_agent.py run
Restart=always
RestartSec=10
User=root

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable alpha-pos-agent >/dev/null
systemctl restart alpha-pos-agent
echo "The Alpha POS agent is running. The server shows as Online in the control center within a minute."
