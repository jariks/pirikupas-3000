#!/usr/bin/env bash
# Server setup for Flipboard. Re-runnable: run it again to deploy a new version.
# Run as root (sudo) from the repo root on the server; read it before running.
set -euo pipefail

if [[ ! -f pyproject.toml || ! -d src/flipboard ]]; then
  echo 'Run deploy/setup.sh from the repository root' >&2
  exit 1
fi

NANOBOT_USER="${NANOBOT_USER:-user}"       # the user nanobot runs as; blocked from the board port
CODEX_VERSION="${CODEX_VERSION:-0.160.1}"
UV="${UV:-$(command -v uv || echo "/home/${SUDO_USER:-user}/.local/bin/uv")}"
# The venv must use a Python the flipboard user can read (not one under /root).
export UV_PYTHON_PREFERENCE=only-system UV_PYTHON_INSTALL_DIR=/opt/flipboard-python

id flipboard >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin flipboard
install -d -o flipboard -g flipboard -m 700 /var/lib/flipboard /home/flipboard/.codex \
  /home/flipboard/.local/share/marketplace-publishing /home/flipboard/.cache
install -d -m 755 /etc/flipboard
[ -f /etc/flipboard/env ] || install -m 600 deploy/env.example /etc/flipboard/env

# Stop existing services before changing live code or dependencies. On failure, leave them stopped;
# automatically restarting a partially updated checkout could send with mixed code/dependencies.
for service in flipboard-worker flipboard-discord flipboard-web; do
  if systemctl cat "$service" >/dev/null 2>&1; then
    systemctl stop "$service"
  fi
done
trap 'status=$?; if (( status != 0 )); then echo "Deploy failed; Flipboard services remain stopped. Fix the error and rerun setup.sh." >&2; fi' EXIT

# Code + venv: root-owned and not writable by anyone else, so nanobot's user cannot change what the service runs.
rsync -a --delete --chown=root:root --chmod=go-w --exclude .venv --exclude .git --exclude __pycache__ \
  --exclude .agents --exclude .aws --exclude .codex --exclude .ruff_cache --exclude .pytest_cache --exclude tests ./ /opt/flipboard/
(cd /opt/flipboard && "$UV" sync --frozen --no-dev)
chown -R root:root /opt/flipboard && chmod -R go-w /opt/flipboard

# The Vinted MCP (the one nanobot uses) for Vinted search, item details and sending. A root-owned copy, so the
# flipboard user can run it and nanobot's user cannot change what the worker runs.
VINTED_MCP_SRC="${VINTED_MCP_SRC:-/home/${NANOBOT_USER}/apps/vinted-mcp}"
if [ -f "${VINTED_MCP_SRC}/source/dist/bundle.js" ]; then
  rsync -a --delete --chown=root:root --chmod=go-w "${VINTED_MCP_SRC}/" /opt/vinted-mcp/
  /opt/flipboard/.venv/bin/python integrations/vinted-mcp/install.py /opt/vinted-mcp/source
  (cd /opt/vinted-mcp/source && npm run bundle)
  chmod -R a+rX /opt/vinted-mcp
else
  echo "Vinted MCP not found at ${VINTED_MCP_SRC}: Vinted search and messaging stay off."
fi

# Key that encrypts the marketplace logins saved in Settings. Kept outside the database; readable only by flipboard.
if [ ! -f /etc/flipboard/secret.key ]; then
  /opt/flipboard/.venv/bin/python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())" \
    > /etc/flipboard/secret.key
fi
chown flipboard:flipboard /etc/flipboard/secret.key && chmod 600 /etc/flipboard/secret.key

# Codex CLI for model decisions, installed system-wide so the flipboard user can run it.
command -v codex >/dev/null 2>&1 || npm install -g "@openai/codex@${CODEX_VERSION}"

# Fence both direct loopback and local Tailscale Serve access; re-applied after tailscaled restarts.
printf 'NANOBOT_USER=%s\n' "$NANOBOT_USER" > /etc/flipboard/firewall.env
chmod 600 /etc/flipboard/firewall.env

install -m 644 deploy/flipboard-web.service deploy/flipboard-worker.service deploy/flipboard-discord.service \
  deploy/flipboard-firewall.service deploy/flipboard-backup.service deploy/flipboard-backup.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now flipboard-backup.timer
systemctl enable flipboard-firewall
systemctl restart flipboard-firewall
systemctl enable flipboard-web flipboard-worker flipboard-discord
systemctl restart flipboard-web flipboard-worker flipboard-discord
trap - EXIT

# Publish the board to your tailnet only (HTTPS, adds Tailscale-User-Login).
if command -v tailscale >/dev/null 2>&1 && tailscale status >/dev/null 2>&1; then
  tailscale serve --bg 8000
else
  echo "Tailscale is not running: install it, run 'tailscale up', then 'tailscale serve --bg 8000'."
fi

sudo -u flipboard env FLIPBOARD_AGENT_TOKEN_FILE=/var/lib/flipboard/agent.token /opt/flipboard/.venv/bin/flipboard token \
  >/dev/null
echo "Agent token for nanobot (flipboard agent-bridge, see README): /var/lib/flipboard/agent.token"
[ -f /home/flipboard/.codex/auth.json ] || echo "Next: sudo -u flipboard HOME=/home/flipboard codex login --device-auth"
